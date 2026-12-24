"""S12 N4: TCP over a modelled link, with congestion control, a limited send buffer and the connect.

The older TCP model (tools/link_impairment.py `reliable`) resends every lost packet but has no congestion window: at
10 % loss and 130 ms RTT it carried 20 Mbit/s, where a real TCP carries about 330 kbit/s (Mathis: 1.22 x MSS / (RTT x
sqrt(loss))). TcpFlow is used for the S12 Starlink profiles (`tcp_cc`); the older profiles keep the older model.

One direction of one connection. `fwd` and `rev` are datagram LinkImpairment objects of the two directions: they
decide per packet whether it is cut or lost, and its delay (trace, jitter, spikes, a rate cap). Data segments go over
`fwd`, ACKs over `rev`. Event driven in model time: every call first runs the events up to `now`.

What it does (Reno with SACK-style loss recovery, as Windows and Linux do with SACK and RACK):
- items are cut into segments of at most MSS bytes; a segment is sent while the segments in flight are fewer than
  cwnd; cwnd starts at 10 segments, grows by one per ACKed segment in slow start and by 1 / cwnd above ssthresh;
- the receiver delivers in order and ACKs every segment (cumulative + the segment it got, as a SACK block);
- a segment is lost when a segment sent after it was ACKed (the link delivers in order: RACK with no reordering
  window); the first loss in a window halves cwnd once (fast recovery until everything sent before it is ACKed);
- the retransmission timer: RTO = srtt + 4 x rttvar, at least 300 ms (Windows' minimum), 1 s before the first sample,
  doubled after each timeout (at most 60 s); on a timeout cwnd = 1 and everything in flight is sent again;
- the send buffer (SNDBUF bytes: unsent + unACKed) is limited: room() tells the caller how much it may submit; a camera
  whose buffer is full drops or waits, as a real one does (the proxy stops reading it).

Simplified: Reno instead of CUBIC (Windows and Linux use CUBIC; at a window of a few dozen segments and 130 ms CUBIC
stays in its Reno-friendly region); no delayed ACKs, no receive window (the viewer reads at once), no PRR, no tail loss
probe, a connection is never given up after many timeouts, ACKs are as small as nothing on the reverse link.

connect_delay(): the three-way handshake over the same link: a SYN sent in a cut or lost is repeated after 1, 3, 7 and
15 s (Windows here: initial RTO 1 s, 4 SYN retransmissions), then the connect fails at 31 s.
"""
import bisect
import heapq
import itertools
import math

MSS = 1240                       # [ПРИПУЩЕННЯ] payload per segment: a 1280-byte tunnel MTU (WireGuard / Tailscale)
SNDBUF = 64 * 1024               # [ПРИПУЩЕННЯ] the sender's socket buffer, bytes
INIT_CWND = 10                   # segments (RFC 6928; Windows and Linux)
MIN_RTO_S = 0.3                  # Windows
INIT_RTO_S = 1.0
MAX_RTO_S = 60.0
DUPTHRESH = 1                    # a segment is lost when this many segments sent after it arrived (RACK)
DELACK_S = 0.2                   # Windows: the receiver ACKs every second segment, or after 200 ms
MAX_CWND = 4096                  # segments: no receive window in the model, this only stops runaway growth
SYN_TRIES_S = (0.0, 1.0, 3.0, 7.0, 15.0)
CONNECT_GIVE_UP_S = 31.0

_OUT, _SACKED, _LOST, _ACKED = 0, 1, 2, 3


def _one_way(link, t):
    """(arrival time or None when the packet is cut or lost) for a packet sent at `t` over a datagram impairment."""
    if link.cut(t) or link._lost(t):
        return None
    return t + max(0.0, link._delay(t) + link._jitter(t)) + link.spike_extra_s(t)


def connect_delay(up, down, t0, tries_s=SYN_TRIES_S):
    """Seconds from connect() at `t0` until the SYN-ACK is back (the connection is up), or None when every SYN try
    failed (the connect fails at CONNECT_GIVE_UP_S). `up` carries the SYN, `down` the SYN-ACK."""
    for offset in tries_s:
        t = t0 + offset
        syn = _one_way(up, t)
        if syn is None:
            continue
        syn_ack = _one_way(down, syn)
        if syn_ack is not None:
            return syn_ack - t0
    return None


class TcpFlow:
    """One direction of a TCP connection over a modelled link (see the module doc). Interface as LinkImpairment:
    submit(item, now, size), pop_due(now), next_due(); plus room()."""

    reliable = True

    def __init__(self, fwd, rev, clock=None, mss=MSS, sndbuf=SNDBUF, min_rto_s=MIN_RTO_S, init_cwnd=INIT_CWND,
                 dupthresh=DUPTHRESH, delack_s=DELACK_S):
        self.fwd, self.rev = fwd, rev
        self.dupthresh, self.delack_s = int(dupthresh), float(delack_s)
        self._delivered_t = []               # sorted send times of recent segments known to have arrived
        self._delack_n = 0                   # in-order segments not ACKed yet
        self._delack_gen = 0
        self._last_seq = None
        self._tlp_sent = False               # one tail loss probe per timer run
        self.probes = 0
        self._clock = clock if clock is not None else fwd._clock
        self.mss, self.sndbuf, self.min_rto_s = int(mss), int(sndbuf), float(min_rto_s)
        self._events = []                    # (time, order, kind, a, b)
        self._order = itertools.count()
        self._out = []                       # (deliver time, order, item) at the receiver, in order
        # segments from self._base on: size, the item it ends (or None), state, last send time, sends
        self._base = 0
        self._size, self._ends, self._state, self._sent_t, self._sends = [], [], [], [], []
        self._snd_una = self._snd_nxt = 0
        self._pipe = 0                       # segments in flight (sent, not SACKed, not deemed lost)
        self._lost = []                      # heap of seqs to send again
        self._buffered = 0                   # bytes unsent + unACKed
        self.cwnd, self.ssthresh = float(init_cwnd), math.inf
        self._recovery, self._recover = False, -1
        self._srtt = self._rttvar = None
        self._rto_s = INIT_RTO_S
        self._backoff = 0
        self._rto_gen = 0
        self._rto_at = None
        self._last_arrival = -math.inf       # the link delivers in order
        self._rcv_nxt = 0
        self._rcv = {}                       # seq -> True, received above rcv_nxt
        self.submitted = 0
        self.dropped = 0                     # never: TCP loses nothing (a full buffer is the caller's to handle)
        self.outage_dropped = 0              # the LinkImpairment counters callers read: always 0 here
        self.reordered = 0
        self.retransmitted = 0
        self.timeouts = 0
        self.recoveries = 0
        self.segments_sent = 0
        self.max_resend_delay_s = 0.0

    # -- the interface ----------------------------------------------------------------------------------------------
    def room(self, now=None):
        """Bytes the sender's buffer still takes."""
        self._run(self._now(now))
        return max(0, self.sndbuf - self._buffered)

    def submit(self, item, now=None, size=None):
        now = self._now(now)
        self._run(now)
        nbytes = max(1, len(item) if size is None else int(size))
        self.submitted += 1
        self._buffered += nbytes
        left = nbytes
        while left > 0:
            chunk = min(left, self.mss)
            left -= chunk
            self._size.append(chunk)
            self._ends.append(item if left == 0 else None)
            self._state.append(None)         # not sent yet
            self._sent_t.append(None)
            self._sends.append(0)
        self._send(now)
        return True

    def pop_due(self, now=None):
        now = self._now(now)
        self._run(now)
        due = []
        while self._out and self._out[0][0] <= now:
            due.append(heapq.heappop(self._out)[2])
        return due

    def next_due(self):
        times = [q[0][0] for q in (self._events, self._out) if q]
        return min(times) if times else None

    @property
    def measured_loss(self):
        return 0.0

    @property
    def in_flight(self):
        return self._snd_nxt - self._snd_una

    # -- the model --------------------------------------------------------------------------------------------------
    def _now(self, now):
        return self._clock() if now is None else now

    def _push(self, t, kind, a=None, b=None):
        heapq.heappush(self._events, (t, next(self._order), kind, a, b))

    def _run(self, now):
        while self._events and self._events[0][0] <= now:
            t, _n, kind, a, b = heapq.heappop(self._events)
            if kind == 'arrive':
                self._arrive(t, a)
            elif kind == 'ack':
                self._ack(t, a, b)
            elif kind == 'rto':
                self._timeout(t, a)
            elif kind == 'tlp':
                self._probe(t, a)
            elif kind == 'delack':
                if a == self._delack_gen and self._delack_n:
                    self._send_ack(t)

    def _i(self, seq):
        return seq - self._base

    def _transmit(self, seq, t):
        i = self._i(seq)
        if self._sends[i]:
            self.retransmitted += 1
        self._sends[i] += 1
        self._state[i] = _OUT
        self._sent_t[i] = t
        self._pipe += 1
        self.segments_sent += 1
        arrival = None
        if not self.fwd.cut(t):
            depart = t
            if self.fwd.rate_kbps > 0:
                self.fwd._competing_until(t)
                depart = self.fwd._enqueue_bytes(self._size[i] + 40, t)
            if depart is not None and not self.fwd._lost(t):
                arrival = depart + max(0.0, self.fwd._delay(t) + self.fwd._jitter(t)) + self.fwd.spike_extra_s(t)
        if arrival is not None:
            arrival = max(arrival, self._last_arrival)
            self._last_arrival = arrival
            self._push(arrival, 'arrive', seq)
        if self._rto_at is None:
            self._arm(t)

    def _send(self, t):
        while self._pipe < min(self.cwnd, MAX_CWND):
            seq = None
            while self._lost:
                candidate = heapq.heappop(self._lost)
                if candidate >= self._snd_una and self._state[self._i(candidate)] == _LOST:
                    seq = candidate
                    break
            if seq is None:
                if self._snd_nxt - self._base >= len(self._size):
                    return
                seq = self._snd_nxt
                self._snd_nxt += 1
            self._transmit(seq, t)

    def _arm(self, t):
        self._rto_gen += 1
        self._rto_at = t + min(MAX_RTO_S, self._rto_s * (2 ** self._backoff))
        self._push(self._rto_at, 'rto', self._rto_gen)
        if self._srtt is not None and not self._tlp_sent and self._backoff == 0:
            pto = 2.0 * self._srtt + (self.delack_s if self.in_flight == 1 else 0.0)
            if t + pto < self._rto_at:
                self._push(t + pto, 'tlp', self._rto_gen)

    def _probe(self, t, gen):
        """Tail loss probe (RFC 8985): no ACK for 2 x srtt: send the last segment again, so that an ACK (and the
        loss detection) comes without waiting for the timeout. cwnd is not changed."""
        if gen != self._rto_gen or self._tlp_sent or self._snd_nxt <= self._snd_una:
            return
        self._tlp_sent = True
        self.probes += 1
        seq = self._snd_nxt - 1
        i = self._i(seq)
        if self._state[i] in (_SACKED, _ACKED):
            return
        if self._state[i] == _OUT:
            self._pipe -= 1
        self._transmit(seq, t)

    def _arrive(self, t, seq):
        in_order = seq == self._rcv_nxt and not self._rcv
        if seq >= self._rcv_nxt and seq not in self._rcv:
            self._rcv[seq] = True
            while self._rcv.pop(self._rcv_nxt, None):
                i = self._i(self._rcv_nxt)
                item = self._ends[i] if 0 <= i < len(self._ends) else None
                if item is not None:
                    heapq.heappush(self._out, (t, next(self._order), item))
                self._rcv_nxt += 1
        self._last_seq = seq
        self._delack_n += 1
        if not in_order or self._delack_n >= 2 or self.delack_s <= 0:
            self._send_ack(t)                                # out of order, a hole filled, or the second one
        elif self._delack_n == 1:
            self._delack_gen += 1
            self._push(t + self.delack_s, 'delack', self._delack_gen)

    def _send_ack(self, t):
        self._delack_n = 0
        self._delack_gen += 1
        ack = _one_way(self.rev, t)
        if ack is not None:
            self._push(ack, 'ack', self._rcv_nxt, self._last_seq)

    def _ack(self, t, cum, sack):
        si = self._i(sack)
        if sack >= self._snd_una and 0 <= si < len(self._state):
            state = self._state[si]
            if state == _OUT:
                self._pipe -= 1
            if state in (_OUT, _LOST):
                self._state[si] = _SACKED
            if self._sends[si] == 1 and self._sent_t[si] is not None:
                self._rtt_sample(t - self._sent_t[si])       # Karn: only a segment sent once
            if self._sent_t[si] is not None and state != _ACKED:
                self._delivered(self._sent_t[si])
        if cum > self._snd_una:
            acked = cum - self._snd_una
            for seq in range(self._snd_una, cum):
                i = self._i(seq)
                if self._state[i] == _OUT:
                    self._pipe -= 1
                if self._state[i] in (_OUT, _LOST):
                    self._delivered(self._sent_t[i])
                self._state[i] = _ACKED
                self._buffered -= self._size[i]
                if self._sends[i] > 1:
                    self.max_resend_delay_s = max(self.max_resend_delay_s, t - self._first_sent(i))
            self._snd_una = cum
            if self._recovery and cum > self._recover:
                self._recovery = False
            if not self._recovery:
                if self.cwnd < self.ssthresh:
                    self.cwnd += min(acked, 2)                # RFC 3465, L = 2
                else:
                    self.cwnd += acked / self.cwnd             # per ACKed segment, as Linux counts
            self._backoff = 0
            self._tlp_sent = False
            self._rto_at = None
            if self._snd_nxt > self._snd_una:
                self._arm(t)
            self._trim()
        self._detect_loss()
        self._send(t)

    def _first_sent(self, i):
        return self._sent_t[i]                                # the last send; good enough for the counter

    def _rtt_sample(self, rtt):
        if self._srtt is None:
            self._srtt, self._rttvar = rtt, rtt / 2.0
        else:
            self._rttvar = 0.75 * self._rttvar + 0.25 * abs(self._srtt - rtt)
            self._srtt = 0.875 * self._srtt + 0.125 * rtt
        self._rto_s = max(self.min_rto_s, self._srtt + 4.0 * self._rttvar)

    def _delivered(self, sent_t):
        bisect.insort(self._delivered_t, sent_t)
        if len(self._delivered_t) > 512:
            del self._delivered_t[:256]

    def _detect_loss(self):
        """A segment still out is lost when `dupthresh` segments sent after it arrived (SACK, RFC 6675; with the
        send times it also finds a lost resend, as RACK does)."""
        newly = False
        times = self._delivered_t
        for seq in range(self._snd_una, self._snd_nxt):
            i = self._i(seq)
            if self._state[i] == _OUT and len(times) - bisect.bisect_right(times, self._sent_t[i]) >= self.dupthresh:
                self._state[i] = _LOST
                self._pipe -= 1
                heapq.heappush(self._lost, seq)
                newly = True
        if newly and not self._recovery:
            self._recovery, self._recover = True, self._snd_nxt - 1
            self.recoveries += 1
            self.ssthresh = max(self.cwnd / 2.0, 2.0)
            self.cwnd = self.ssthresh

    def _timeout(self, t, gen):
        if gen != self._rto_gen or self._snd_nxt <= self._snd_una:
            return
        self._rto_at = None
        self.timeouts += 1
        self.ssthresh = max((self._snd_nxt - self._snd_una) / 2.0, 2.0)
        self.cwnd = 1.0
        self._recovery = False
        self._backoff += 1
        for seq in range(self._snd_una, self._snd_nxt):
            i = self._i(seq)
            if self._state[i] in (_OUT, _LOST):
                if self._state[i] == _OUT:
                    self._pipe -= 1
                self._state[i] = _LOST
                heapq.heappush(self._lost, seq)
        self._delivered_t = []
        self._arm(t)
        self._send(t)

    def _trim(self):
        drop = self._snd_una - self._base
        if drop < 1024:
            return
        for name in ('_size', '_ends', '_state', '_sent_t', '_sends'):
            del getattr(self, name)[:drop]
        self._base = self._snd_una


__all__ = ['CONNECT_GIVE_UP_S', 'INIT_CWND', 'MSS', 'SNDBUF', 'SYN_TRIES_S', 'TcpFlow', 'connect_delay']
