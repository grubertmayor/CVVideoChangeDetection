"""Link impairment for one direction of a link, without netem: what a weak mobile link does.

Used by tools/fake_robot.py (both directions, per MAVLink message) and tools/sim/lossy_relay.py
(per MAVLink packet). Works on Windows; seeded, so a test sees the same drops every run.

An item submitted goes through, in this order:
1. **outages** (S5.4): everything is dropped inside a window `outages` [(start_s, duration_s)] counted from
   the impairment's creation, or while `blackout` is True (switched at run time). An item in flight while
   a window was open is dropped too, as a cut cable loses it (checked against its own submit / release
   times, so a short window between two polls still counts); a blackout drops what is queued at the first
   poll during it. `random_outages()` makes a seeded schedule (S6.1: mean interval, 1-5 s each);
   impairment_pair() gives both directions the same one.
2. **bandwidth cap with a queue** (S6.1, `rate_kbps`, `queue_ms`): one FIFO bottleneck; an item waits for
   the items before it to be serialised at rate_kbps (bufferbloat) and is dropped only when it would wait
   longer than queue_ms (tail drop). A **competing stream** (`competing_kbps` at `competing_fps` frames
   per second, 1200-byte packets, every `competing_gop`-th frame `competing_iframe` times larger at the
   same mean rate) fills the same bottleneck: dummy "video" that is never delivered.
3. **loss**: random with probability `loss`, or **bursty** (S6.1, Gilbert-Elliott, per packet): a good
   state with loss `loss` and a bad state with loss `burst_loss`, `burst_len` packets long on average,
   `burst_share` of the packets in it (p(bad -> good) = 1 / burst_len).
4. **delay**: delay_ms + jitter. `jitter_tau_s` 0: uniform(-jitter_ms, +jitter_ms) per item, which reorders
   as netem does; > 0 (S6.1): the jitter varies slowly (a seeded Ornstein-Uhlenbeck process with that time
   constant, standard deviation jitter_ms / 2, clipped to +-jitter_ms), as a mobile link's delay does.
   `in_order` (S6.1): no item is released before one submitted earlier (an LTE bearer delivers in order:
   one late item holds back the ones behind it, which then arrive in a burst).
5. **reordering** (S6.1): with probability `reorder_p` an item is held back `reorder_ms` more and later
   items overtake it (also with in_order).

`reliable=True` (S6.2) models TCP over that link instead of datagrams: nothing is dropped. A try that is
lost (loss, a full queue, or an outage, also while in flight) is sent again: the first resend of a random
loss after a fast retransmit (a round trip + 3 packets at 25 Hz of duplicate ACKs), further ones and every
try lost to an outage after the retransmission timeout RTO = max(min_rto_ms, 2 x delay + 4 x jitter),
doubled after each failed try (Windows min RTO 300 ms, Linux 200 ms); one timer per connection, so the
packets sent while the oldest one waits for its timeout go with it; delivery is in order, so everything
behind a resent packet waits for it and then arrives in a burst. A model, not kernel TCP: no congestion
window, no sender-buffer limit (at MAVLink rates a 64 kB buffer holds minutes), no connection reset.

S7 (video on a very bad link):
- `loss_phases` ((loss, min_s, max_s), ...): the random loss takes each value in turn for a seeded
  uniform(min_s, max_s) phase (a Starlink link alternating 5 % / 18 %); `phase_schedule()` lists them.
- delay **spikes**: in every `spike_every_s` window one `spike_len_s` stretch at a seeded time gets
  uniform(spike_ms) more delay.
- `interval_outages()`: outages at seeded uniform intervals (gaps between outages, not exponential).
- a small **path MTU** (`mtu_bytes`): `mtu_mode` 'drop' loses every datagram above it (DF set, a router
  drops it); 'fragment' sends it as ceil(size / mtu) fragments, each subject to the loss (one lost fragment
  loses the datagram). In the TCP model ('drop'), a segment above the MTU is a PMTU black hole: every try
  is lost until the sender, after `mtu_blackhole_timeouts` retransmission timeouts, sends smaller
  segments for the rest of the connection (Windows / Linux black-hole detection; with detection off a real
  connection stays stuck, which the model does not show).

S12 (N2): a **trace** (`trace`: segments (t_s, dur_s, rtt_ms, loss, episode), tools/sim/link_model.py) sets the
base delay (RTT / 2), the loss and the outages of this direction over time, looping; jitter, in_order and the
rest apply on top. `trace_start` (a wall clock time) puts every process and session that plays the same trace
on the same clock, so video and MAVLink see the same outages at the same time.

S12 (N4): `tcp_cc` (the Starlink profiles): impairment_pair() with `reliable` gives tools/sim/tcp_model.py TcpFlow
objects instead: TCP with a congestion window, a limited send buffer and back pressure. The older profiles keep the
older TCP model above.

Legacy settings (delay, uniform jitter, random loss, outages) use the random numbers exactly as before
S6.1, so the S0-S5 measurements repeat; the new features draw from their own seeded generators.
"""
import argparse
import heapq
import itertools
import math
import random
import time

# Link profiles: LinkImpairment keyword values per direction (impairment_pair applies the competing stream
# to the downlink only). good / mid / bad as the planned netem ones (S0.5). lte_weak and video_full (S6.1)
# are assumptions about a weak mobile link, not measurements: docs/robot_sim.md, "Weak link".
PROFILES = {
    'good': dict(delay_ms=0.0, jitter_ms=0.0, loss=0.0),
    'mid': dict(delay_ms=150.0, jitter_ms=50.0, loss=0.02),
    'bad': dict(delay_ms=400.0, jitter_ms=150.0, loss=0.10),
    # one-way 150..600 ms, slowly varying, in order; 1 % loss plus bursts (4 % of packets in bursts of ~8 with
    # 60 % loss: ~3.4 % in all); 1 % of packets held back 150 ms; a 1-5 s outage every ~60 s
    'lte_weak': dict(delay_ms=375.0, jitter_ms=225.0, jitter_tau_s=1.0, in_order=True, loss=0.01,
                     burst_loss=0.6, burst_len=8.0, burst_share=0.04, reorder_p=0.01, reorder_ms=150.0,
                     outage_every=60.0, outage_min=1.0, outage_max=5.0),
    # 2 Mbit/s each way with a 1 s queue, 1.8 Mbit/s of "video" downlink (25 fps, a 5x I-frame every second)
    'video_full': dict(delay_ms=60.0, jitter_ms=20.0, jitter_tau_s=1.0, in_order=True, loss=0.005,
                       rate_kbps=2000.0, queue_ms=1000.0, competing_kbps=1800.0, competing_fps=25.0,
                       competing_gop=25, competing_iframe=5.0),
}
# S7 N0 bench profiles (one-way values; docs/robot_sim.md, "Video on a very bad link"). field-starlink: the
# 2026-12-15 ride (RTT ~130 ms, jitter +-150 ms RTT, MAVLink loss 5 % <-> 15-18 %, 0.7-1.7 s silences every
# 1-2 min, a 100-300 ms delay spike every ~15 s); lte-bad: higher delay, bursty loss; relay-tcp-like: no
# loss but large delay spikes, what a TCP relay (Tailscale DERP) looks like. Assumptions fitted to the ride
# log, not a model of Starlink.
_S7_PROFILES = {
    'field-starlink': dict(delay_ms=65.0, jitter_ms=75.0, jitter_tau_s=1.0, in_order=True,
                           loss_phases=((0.05, 20.0, 40.0), (0.18, 20.0, 40.0)),
                           outage_every_min=60.0, outage_every_max=120.0, outage_min=0.7, outage_max=1.7,
                           spike_every_s=15.0, spike_ms=(100.0, 300.0), spike_len_s=0.5),
    'lte-bad': dict(delay_ms=110.0, jitter_ms=90.0, jitter_tau_s=1.0, in_order=True, loss=0.01,
                    burst_loss=0.5, burst_len=20.0, burst_share=0.08, outage_every=45.0, outage_min=0.5,
                    outage_max=3.0, spike_every_s=20.0, spike_ms=(200.0, 600.0), spike_len_s=1.0),
    'relay-tcp-like': dict(delay_ms=60.0, jitter_ms=20.0, jitter_tau_s=1.0, in_order=True, loss=0.0,
                           spike_every_s=8.0, spike_ms=(300.0, 1500.0), spike_len_s=1.0),
}
PROFILES.update(_S7_PROFILES)
# S12 N2 (tools/sim/link_model.py, docs/s12_progress.md): our Starlink link from the ride records. The trace gives the
# delay, loss and outages; jitter 10 ms around it [ПРИПУЩЕННЯ: RTT is sampled every 2 s, faster jitter is not seen]
_S12_PROFILES = {
    'starlink-replay': dict(trace='ride_2026-12-20b', jitter_ms=10.0, jitter_tau_s=1.0, in_order=True, tcp_cc=True),
    'starlink-fit': dict(trace='fit', jitter_ms=10.0, jitter_tau_s=1.0, in_order=True, tcp_cc=True),
    'starlink-stress': dict(trace='stress_120s', jitter_ms=10.0, jitter_tau_s=1.0, in_order=True, tcp_cc=True),
    # S12 N4: the user's «60 % and more» (bursts and a 20-s phase), and 5 outages of each length for recovery
    'starlink-heavy': dict(trace='heavy', jitter_ms=10.0, jitter_tau_s=1.0, in_order=True, tcp_cc=True),
    'starlink-recovery': dict(trace='recovery', jitter_ms=10.0, jitter_tau_s=1.0, in_order=True, tcp_cc=True),
}
PROFILES.update(_S12_PROFILES)
MTU_MODES = ('drop', 'fragment')
MTU_BLACKHOLE_TIMEOUTS = 4          # TCP model: timeouts before the sender sends segments under the path MTU

COMPETING_PACKET_BYTES = 1200
OUTAGE_HORIZON_S = 86400.0          # random outages are scheduled this far ahead (a day)


def item_size(item):
    """Bytes of a submitted item: bytes, or a parsed pymavlink message (its wire buffer)."""
    if isinstance(item, (bytes, bytearray)):
        return len(item)
    buf = getattr(item, 'get_msgbuf', None)
    return len(buf()) if buf is not None else 0


class LinkImpairment:
    def __init__(self, delay_ms=0.0, jitter_ms=0.0, loss=0.0, seed=None, clock=time.perf_counter, outages=(),
                 burst_loss=0.0, burst_len=1.0, burst_share=0.0, reorder_p=0.0, reorder_ms=0.0,
                 rate_kbps=0.0, queue_ms=1000.0, competing_kbps=0.0, competing_fps=25.0, competing_gop=1,
                 competing_iframe=1.0, jitter_tau_s=0.0, in_order=False, reliable=False, min_rto_ms=300.0,
                 loss_phases=(), spike_every_s=0.0, spike_ms=(0.0, 0.0), spike_len_s=0.5, mtu_bytes=0,
                 mtu_mode='drop', mtu_blackhole_timeouts=MTU_BLACKHOLE_TIMEOUTS, schedule_seed=None, start_time=None,
                 trace=None, trace_direction='down', loss_scale=1.0):
        if delay_ms < 0 or jitter_ms < 0:
            raise ValueError('delay_ms and jitter_ms must be >= 0')
        for name, value in (('loss', loss), ('burst_loss', burst_loss), ('reorder_p', reorder_p)):
            if not 0.0 <= value <= 1.0:
                raise ValueError('{} must be in 0..1, got {}'.format(name, value))
        if burst_len < 1 or not 0.0 <= burst_share < 1.0:
            raise ValueError('need burst_len >= 1 packet and burst_share in 0..1 (not 1), got {} / {}'.format(
                burst_len, burst_share))
        if min(reorder_ms, rate_kbps, competing_kbps, jitter_tau_s) < 0 or queue_ms <= 0:
            raise ValueError('reorder_ms, rate_kbps, competing_kbps, jitter_tau_s must be >= 0, queue_ms > 0')
        if competing_kbps > 0 and (competing_fps <= 0 or competing_gop < 1 or competing_iframe < 1):
            raise ValueError('competing stream: need fps > 0, gop >= 1, iframe >= 1')
        for phase in loss_phases:
            if len(phase) != 3 or not 0.0 <= phase[0] <= 1.0 or not 0 < phase[1] <= phase[2]:
                raise ValueError('loss phase must be (loss 0..1, min_s > 0, max_s >= min_s), got {}'.format(phase))
        if spike_every_s < 0 or spike_len_s <= 0 or not 0 <= spike_ms[0] <= spike_ms[1] \
                or (spike_every_s > 0 and spike_len_s >= spike_every_s):
            raise ValueError('spikes: need every_s >= 0, 0 < len_s < every_s, 0 <= ms min <= max')
        if mtu_bytes < 0 or mtu_mode not in MTU_MODES or mtu_blackhole_timeouts < 1:
            raise ValueError('mtu_bytes >= 0, mtu_mode in {}, mtu_blackhole_timeouts >= 1'.format(MTU_MODES))
        self.delay_s = delay_ms / 1000.0
        self.jitter_s = jitter_ms / 1000.0
        self.loss = loss
        self._rng = random.Random(seed)
        # S6.1 features: their own generators, so the legacy sequence above stays as it was
        self._rng_burst = random.Random(None if seed is None else ('burst', seed).__repr__())
        self._rng_reorder = random.Random(None if seed is None else ('reorder', seed).__repr__())
        self._rng_jitter = random.Random(None if seed is None else ('jitter', seed).__repr__())
        self._rng_aside = random.Random(None if seed is None else ('aside', seed).__repr__())
        self._clock = clock
        self._queue = []
        self._order = itertools.count()
        self.submitted = 0
        self.dropped = 0
        self.outages = [(float(start), float(duration)) for start, duration in outages]
        if not all(valid_outage(start, duration) for start, duration in self.outages):
            raise ValueError('outage start must be finite and >= 0, duration >= 0: {}'.format(self.outages))
        self.blackout = False
        self.outage_dropped = 0
        self._t0 = clock() if start_time is None else start_time
        # bursty loss (Gilbert-Elliott)
        self.burst_loss, self.burst_len, self.burst_share = burst_loss, float(burst_len), burst_share
        self._p_bad_good = 1.0 / self.burst_len
        self._p_good_bad = burst_share / (1.0 - burst_share) * self._p_bad_good
        self._bad = False
        self.burst_packets = 0               # packets submitted in the bad state
        # reordering
        self.reorder_p, self.reorder_s = reorder_p, reorder_ms / 1000.0
        self.reordered = 0
        # slowly varying jitter, in-order delivery
        self.jitter_tau_s, self.in_order = jitter_tau_s, in_order
        self._jit_x, self._jit_t = 0.0, None
        self._last_release = -math.inf
        # bandwidth cap and the competing stream
        self.rate_kbps, self.queue_s = float(rate_kbps), queue_ms / 1000.0
        self._busy_until = -math.inf
        self.queue_dropped = 0
        self.max_queue_wait_s = 0.0
        self.competing_kbps = float(competing_kbps)
        self.competing_fps, self.competing_gop, self.competing_iframe = competing_fps, competing_gop, competing_iframe
        self._frame_n = 0
        self._next_frame = self._t0
        self.competing_bytes = 0             # of the competing stream that got through the queue
        self.competing_dropped = 0           # its packets dropped at the queue
        # TCP model (S6.2)
        self.reliable = reliable
        self.rto_s = max(min_rto_ms / 1000.0, 2 * self.delay_s + 4 * self.jitter_s)
        self.fast_retransmit_s = 2 * self.delay_s + 3 * 0.04
        self.retransmitted = 0
        self.max_resend_delay_s = 0.0        # longest extra wait of one packet for its resends
        self._stall_until = None             # a timeout resend of the oldest packet gets through then
        if reliable:
            self.in_order = True
        # S7: loss phases, delay spikes, path MTU (own generators: the sequences above do not change)
        self.loss_phases = tuple((float(a), float(b), float(c)) for a, b, c in loss_phases)
        # the phase and spike schedules belong to the link, not to one direction: schedule_seed (impairment_pair
        # passes one for both directions) shares them; the per-packet draws stay per direction
        schedule = seed if schedule_seed is None else schedule_seed
        self._rng_phase = random.Random(None if schedule is None else ('phases', schedule).__repr__())
        self._rng_phase_loss = random.Random(None if seed is None else ('phase-loss', seed).__repr__())
        self._phases = []                    # [(start_s, end_s, loss)] from the creation, extended on demand
        self.spike_every_s, self.spike_len_s = float(spike_every_s), float(spike_len_s)
        self.spike_s = (spike_ms[0] / 1000.0, spike_ms[1] / 1000.0)
        self._spike_seed = None if schedule is None else ('spike', schedule).__repr__()
        self._spikes = {}                    # window number -> (start_s, extra_s)
        self.mtu_bytes, self.mtu_mode = int(mtu_bytes), mtu_mode
        self.mtu_blackhole_timeouts = int(mtu_blackhole_timeouts)
        self.mtu_dropped = 0
        self.mtu_learnt = False              # TCP model: the sender now sends segments under the MTU
        # S12: a trace (segments or a ready TraceSchedule) sets the base delay, the loss and the cuts over time
        self._trace = None
        if not 0.0 <= loss_scale:
            raise ValueError('loss_scale must be >= 0, got {}'.format(loss_scale))
        self.loss_scale = float(loss_scale)  # S12 N4: a trace's loss times this (the cuts stay)
        if trace is not None:
            from tools.sim.link_model import TraceSchedule
            self._trace = trace if isinstance(trace, TraceSchedule) else TraceSchedule(list(trace), trace_direction)
            self.rto_s = max(min_rto_ms / 1000.0, 2 * self._trace.median_delay_s + 4 * self.jitter_s)
            self.fast_retransmit_s = 2 * self._trace.median_delay_s + 3 * 0.04

    # -- S7: loss phases, spikes ------------------------------------------------------------------------------
    def phase_schedule(self, until_s):
        """[(start_s, end_s, loss)] of the loss phases from the creation up to `until_s` seconds."""
        if not self.loss_phases:
            return []
        while not self._phases or self._phases[-1][1] < until_s:
            n = len(self._phases)
            loss, low, high = self.loss_phases[n % len(self.loss_phases)]
            start = self._phases[-1][1] if self._phases else 0.0
            self._phases.append((start, start + self._rng_phase.uniform(low, high), loss))
        return [p for p in self._phases if p[0] < until_s]

    def _phase_loss(self, now):
        since = now - self._t0
        for start, end, loss in reversed(self.phase_schedule(since + 1e-9)):
            if start <= since:
                return loss
        return self.loss

    def spike_extra_s(self, now):
        """Extra delay of a spike at `now` (0 outside the spikes)."""
        if self.spike_every_s <= 0 or self.spike_s[1] <= 0:
            return 0.0
        since = now - self._t0
        window = int(since // self.spike_every_s)
        if window not in self._spikes:
            rng = random.Random('{}/{}'.format(self._spike_seed, window) if self._spike_seed else None)
            start = window * self.spike_every_s + rng.uniform(0.0, self.spike_every_s - self.spike_len_s)
            self._spikes[window] = (start, rng.uniform(*self.spike_s))
        start, extra = self._spikes[window]
        return extra if start <= since < start + self.spike_len_s else 0.0

    def _delay(self, now):
        """The base one-way delay at `now`: the trace's, else delay_ms."""
        return self._trace.delay_at(now - self._t0) if self._trace is not None else self.delay_s

    def _fragments(self, nbytes):
        if self.mtu_bytes <= 0 or nbytes <= self.mtu_bytes or self.mtu_mode != 'fragment':
            return 1
        return -(-nbytes // self.mtu_bytes)

    def _too_big(self, nbytes):
        return self.mtu_bytes > 0 and self.mtu_mode == 'drop' and nbytes > self.mtu_bytes

    @property
    def active(self):
        return (self.delay_s > 0 or self.jitter_s > 0 or self.loss > 0 or bool(self.outages) or self.blackout
                or self.burst_share > 0 or self.reorder_p > 0 or self.rate_kbps > 0 or bool(self.loss_phases)
                or self.spike_every_s > 0 or self.mtu_bytes > 0 or self._trace is not None)

    def cut(self, now):
        """True while the link is cut (a blackout, or inside an outage window)."""
        if self.blackout:
            return True
        since = now - self._t0
        if self._trace is not None and self._trace.cut_at(since):
            return True
        return any(start <= since < start + duration for start, duration in self.outages)

    def _cut_in_flight(self, now):
        """A blackout or an outage window drops what is in flight too; a trace's cut only what is sent in it (S12:
        the measured silences are short and close together, a cut that also took the packets in flight would merge
        them at a 200-ms delay)."""
        if self.blackout:
            return True
        since = now - self._t0
        return any(start <= since < start + duration for start, duration in self.outages)

    # -- the bottleneck -------------------------------------------------------------------------------
    def _enqueue_bytes(self, nbytes, now):
        """Serialise nbytes at the cap after what is queued; the departure time, or None (queue full)."""
        start = max(now, self._busy_until)
        if start - now > self.queue_s:
            return None
        self.max_queue_wait_s = max(self.max_queue_wait_s, start - now)
        self._busy_until = start + nbytes * 8.0 / (self.rate_kbps * 1000.0)
        return self._busy_until

    def _competing_until(self, now):
        """Feed the competing stream's frames due by `now` into the bottleneck (at their own times)."""
        if self.competing_kbps <= 0 or self.rate_kbps <= 0:
            return
        mean = self.competing_kbps * 1000.0 / 8.0 / self.competing_fps
        gop, iframe = self.competing_gop, self.competing_iframe
        p_size = mean * gop / (gop - 1 + iframe) if gop > 1 else mean
        while self._next_frame <= now:
            t = self._next_frame
            size = p_size * iframe if gop > 1 and self._frame_n % gop == 0 else p_size
            left = int(round(size))
            while left > 0:
                chunk = min(left, COMPETING_PACKET_BYTES)
                left -= chunk
                if self._enqueue_bytes(chunk, t) is None:
                    self.competing_dropped += 1
                else:
                    self.competing_bytes += chunk
            self._frame_n += 1
            self._next_frame = self._t0 + self._frame_n / self.competing_fps

    # -- items ------------------------------------------------------------------------------------------
    def _lost(self, now=None, fragments=1):
        """Random or bursty loss of one packet (sent as `fragments` pieces: any one lost loses it)."""
        if fragments > 1:
            return any([self._lost(now) for _ in range(fragments)])
        if self._trace is not None and self.burst_share <= 0:
            p = min(1.0, self._trace.loss_at((self._clock() if now is None else now) - self._t0) * self.loss_scale)
            return p > 0 and self._rng_phase_loss.random() < p
        if self.loss_phases and self.burst_share <= 0:
            p = self._phase_loss(self._clock() if now is None else now)
            return p > 0 and self._rng_phase_loss.random() < p
        if self.burst_share <= 0:
            return self.loss > 0 and self._rng.random() < self.loss
        if self._bad:
            self._bad = self._rng_burst.random() >= self._p_bad_good
        else:
            self._bad = self._rng_burst.random() < self._p_good_bad
        if self._bad:
            self.burst_packets += 1
        p = self.burst_loss if self._bad else self.loss
        return p > 0 and self._rng_burst.random() < p

    def _jitter(self, now):
        if self.jitter_s <= 0:
            return 0.0
        if self.jitter_tau_s <= 0:
            return self._rng.uniform(-self.jitter_s, self.jitter_s)
        sigma = self.jitter_s / 2.0
        if self._jit_t is None:
            self._jit_x = self._rng_jitter.gauss(0.0, sigma)
        else:
            a = math.exp(-max(0.0, now - self._jit_t) / self.jitter_tau_s)
            self._jit_x = self._jit_x * a + sigma * math.sqrt(1.0 - a * a) * self._rng_jitter.gauss(0.0, 1.0)
        self._jit_t = now
        self._jit_x = max(-self.jitter_s, min(self.jitter_s, self._jit_x))
        return self._jit_x

    def _reliable_release(self, now, nbytes):
        """TCP model: the time the item arrives, after as many tries as it takes (never dropped). One
        retransmission timer per connection: while the oldest packet waits for its timeout, the ones sent
        after it wait too and go with it when it gets through (cumulative ACK)."""
        black_hole = self._too_big(nbytes) and not self.mtu_learnt
        if self._stall_until is not None and now < self._stall_until and not black_hole:
            return self._stall_until + max(0.0, self._delay(now) + self._jitter(now)) + self.spike_extra_s(now)
        t, tries, timeouts = now, 0, 0
        while True:
            depart = t
            if self.rate_kbps > 0:
                self._competing_until(t)
                depart = self._enqueue_bytes(nbytes, t)
            arrive = None
            if self._too_big(nbytes) and not self.mtu_learnt:
                self.mtu_dropped += 1                    # PMTU black hole: no try gets through, no dup ACKs
                if timeouts + 1 >= self.mtu_blackhole_timeouts:
                    self.mtu_learnt = True
                depart = -1.0
            if depart is not None and depart >= 0 and not self.cut(t):
                arrive = depart + max(0.0, self._delay(t) + self._jitter(t)) + self.spike_extra_s(t)
                if self._cut_between(t, arrive):
                    arrive = None
                elif self._lost(t):
                    arrive = None
                    if tries == 0:
                        t, tries = t + self.fast_retransmit_s, 1
                        self.retransmitted += 1
                        continue
            elif depart is None and tries == 0:          # the queue was full: a loss like any other
                t, tries = t + self.fast_retransmit_s, 1
                self.retransmitted += 1
                continue
            if arrive is not None:
                self.max_resend_delay_s = max(self.max_resend_delay_s, t - now)
                if timeouts:
                    self._stall_until = t
                return arrive
            t += self.rto_s * (2 ** timeouts)            # retransmission timeout, doubled every time
            timeouts += 1
            tries += 1
            self.retransmitted += 1

    def submit(self, item, now=None, size=None, aside=False):
        """Queue `item` (`size` bytes; default its length); return False when it is dropped. aside (S17): drawn from a
        generator of its own, so the losses of everything else with this seed stay as they were."""
        if aside:
            self._rng, self._rng_aside = self._rng_aside, self._rng
            try:
                return self.submit(item, now, size)
            finally:
                self._rng, self._rng_aside = self._rng_aside, self._rng
        self.submitted += 1
        now = self._clock() if now is None else now
        if self.reliable:
            release = self._reliable_release(now, item_size(item) if size is None else size)
            release = max(release, self._last_release)
            self._last_release = release
            heapq.heappush(self._queue, (release, next(self._order), None, item))
            return True
        if self.cut(now):
            self.dropped += 1
            self.outage_dropped += 1
            return False
        nbytes = item_size(item) if size is None else size
        if self._too_big(nbytes):
            self.dropped += 1
            self.mtu_dropped += 1
            return False
        depart = now
        if self.rate_kbps > 0:
            self._competing_until(now)
            depart = self._enqueue_bytes(nbytes, now)
            if depart is None:
                self.dropped += 1
                self.queue_dropped += 1
                return False
        if self._lost(now, self._fragments(nbytes)):
            self.dropped += 1
            return False
        release = depart + max(0.0, self._delay(now) + self._jitter(now)) + self.spike_extra_s(now)
        held = self.reorder_p > 0 and self._rng_reorder.random() < self.reorder_p
        if held:
            self.reordered += 1
            release += self.reorder_s                 # later items overtake it
        elif self.in_order:
            release = max(release, self._last_release)
            self._last_release = release
        heapq.heappush(self._queue, (release, next(self._order), now, item))
        return True

    def _cut_between(self, t_from, t_to):
        """True when an outage window overlaps [t_from, t_to] (both clock times)."""
        a, b = t_from - self._t0, t_to - self._t0
        if self._trace is not None and self._trace.cut_at(a):       # a trace cuts at the send time only
            return True
        return any(start <= b and a < start + duration for start, duration in self.outages)

    def pop_due(self, now=None):
        """Items whose release time has come, in release order."""
        now = self._clock() if now is None else now
        self._competing_until(now)
        if self._queue and self._cut_in_flight(now) and not self.reliable:   # TCP model: the tries avoid cuts
            self.outage_dropped += len(self._queue)
            self.dropped += len(self._queue)
            self._queue.clear()
            return []
        due = []
        while self._queue and self._queue[0][0] <= now:
            release, _n, submitted, item = heapq.heappop(self._queue)
            if submitted is not None and self._cut_between(submitted, release):   # in flight in a window
                self.dropped += 1
                self.outage_dropped += 1
                continue
            due.append(item)
        return due

    def next_due(self):
        """Release time of the next queued item, or None."""
        return self._queue[0][0] if self._queue else None

    @property
    def measured_loss(self):
        return self.dropped / self.submitted if self.submitted else 0.0


def random_outages(seed, every_s, min_s=1.0, max_s=5.0, horizon_s=OUTAGE_HORIZON_S):
    """Seeded [(start_s, duration_s)]: gaps between outages exponential with mean every_s, each
    uniform(min_s, max_s) long, up to horizon_s."""
    if every_s <= 0 or not 0 <= min_s <= max_s:
        raise ValueError('need every_s > 0 and 0 <= min_s <= max_s, got {} / {} / {}'.format(every_s, min_s, max_s))
    rng = random.Random(('outages', seed).__repr__())
    out, t = [], 0.0
    while True:
        t += rng.expovariate(1.0 / every_s)
        if t >= horizon_s:
            return out
        duration = rng.uniform(min_s, max_s)
        out.append((round(t, 6), round(duration, 6)))
        t += duration


def interval_outages(seed, every_min_s, every_max_s, min_s=0.7, max_s=1.7, horizon_s=OUTAGE_HORIZON_S):
    """Seeded [(start_s, duration_s)]: the gap from one outage's end to the next start uniform(every_min_s,
    every_max_s), each outage uniform(min_s, max_s) long (S7: Starlink silences every 1-2 min)."""
    if not 0 < every_min_s <= every_max_s or not 0 <= min_s <= max_s:
        raise ValueError('need 0 < every_min_s <= every_max_s and 0 <= min_s <= max_s')
    rng = random.Random(('interval-outages', seed).__repr__())
    out, t = [], 0.0
    while True:
        t += rng.uniform(every_min_s, every_max_s)
        if t >= horizon_s:
            return out
        duration = rng.uniform(min_s, max_s)
        out.append((round(t, 6), round(duration, 6)))
        t += duration


IMPAIRMENT_DEFAULTS = dict(delay_ms=0.0, jitter_ms=0.0, loss=0.0, seed=1, outage=[], outage_every=0.0,
                           outage_min=1.0, outage_max=5.0, burst_loss=0.0, burst_len=8.0, burst_share=0.0,
                           reorder_p=0.0, reorder_ms=150.0, rate_kbps=0.0, queue_ms=1000.0, competing_kbps=0.0,
                           competing_fps=25.0, competing_gop=1, competing_iframe=1.0, jitter_tau_s=0.0,
                           in_order=False, profile=None, loss_phases=(), spike_every_s=0.0, spike_ms=(0.0, 0.0),
                           spike_len_s=0.5, outage_every_min=0.0, outage_every_max=0.0, mtu_bytes=0,
                           mtu_mode='drop', trace=None, trace_start=None, trace_seed=None, tcp_cc=False,
                           loss_scale=1.0)


def add_impairment_arguments(parser):
    """The impairment options shared by fake_robot and lossy_relay; parse with parse_impairment_args()
    so that --profile gives the defaults and explicit options override them."""
    d = IMPAIRMENT_DEFAULTS
    parser.add_argument('--profile', choices=sorted(PROFILES), default=None,
                        help='link profile: good / mid (150+-50 ms, 2%% loss) / bad (400+-150 ms, 10%% loss) / '
                             'lte_weak (150..600 ms, bursty loss, outages ~60 s) / video_full (2 Mbit/s cap, '
                             '1.8 Mbit/s video downlink); explicit options override its values')
    parser.add_argument('--delay-ms', type=float, default=d['delay_ms'],
                        help='one-way delay added in each direction, ms (default 0)')
    parser.add_argument('--jitter-ms', type=float, default=d['jitter_ms'],
                        help='jitter +-ms around the delay, each direction (default 0; uniform per packet unless '
                             '--jitter-tau-s)')
    parser.add_argument('--jitter-tau-s', type=float, default=d['jitter_tau_s'],
                        help='S6.1: > 0 = the jitter varies slowly with this time constant, s (default 0)')
    parser.add_argument('--in-order', action='store_true', default=d['in_order'],
                        help='S6.1: never release a packet before an earlier one (head-of-line blocking)')
    parser.add_argument('--loss', type=float, default=d['loss'],
                        help='drop probability 0..1, each direction (with bursts: in the good state) (default 0)')
    parser.add_argument('--burst-loss', type=float, default=d['burst_loss'],
                        help='S6.1 Gilbert-Elliott: drop probability in the bad state, 0..1 (default 0)')
    parser.add_argument('--burst-len', type=float, default=d['burst_len'],
                        help='S6.1: mean bad-state length, packets (default 8)')
    parser.add_argument('--burst-share', type=float, default=d['burst_share'],
                        help='S6.1: share of packets in the bad state, 0..1 (default 0 = no bursts)')
    parser.add_argument('--reorder-p', type=float, default=d['reorder_p'],
                        help='S6.1: probability that a packet is held back --reorder-ms (default 0)')
    parser.add_argument('--reorder-ms', type=float, default=d['reorder_ms'],
                        help='S6.1: how long a held-back packet waits extra, ms (default 150)')
    parser.add_argument('--rate-kbps', type=float, default=d['rate_kbps'],
                        help='S6.1: bandwidth cap per direction, kbit/s (default 0 = none)')
    parser.add_argument('--queue-ms', type=float, default=d['queue_ms'],
                        help='S6.1: the cap\'s queue: a packet that would wait longer is dropped, ms (default 1000)')
    parser.add_argument('--competing-kbps', type=float, default=d['competing_kbps'],
                        help='S6.1: dummy "video" in the downlink sharing the cap, kbit/s (default 0)')
    parser.add_argument('--competing-fps', type=float, default=d['competing_fps'],
                        help='S6.1: its frames per second (default 25)')
    parser.add_argument('--competing-gop', type=int, default=d['competing_gop'],
                        help='S6.1: an I-frame every this many frames (default 1 = all frames equal)')
    parser.add_argument('--competing-iframe', type=float, default=d['competing_iframe'],
                        help='S6.1: I-frame size / P-frame size at the same mean rate (default 1)')
    parser.add_argument('--mtu-bytes', type=int, default=d['mtu_bytes'],
                        help='S7: path MTU, bytes: larger packets are dropped or fragmented (default 0 = none)')
    parser.add_argument('--mtu-mode', choices=MTU_MODES, default=d['mtu_mode'],
                        help='S7: drop = a packet above the MTU is lost (TCP: a PMTU black hole until the '
                             'sender sends smaller segments); fragment = sent in pieces, each can be lost '
                             '(default drop)')
    parser.add_argument('--seed', type=int, default=d['seed'],
                        help='random seed for loss, jitter, outages and sensor noise (default 1)')
    parser.add_argument('--outage', type=outage_arg, action='append', default=[], metavar='START:DUR',
                        help='cut the link (both directions, 100%% loss) DUR seconds from START seconds after '
                             'the start; repeatable (S5.4), e.g. --outage 10:2')
    parser.add_argument('--outage-every', type=float, default=d['outage_every'],
                        help='S6.1: random outages, mean interval between them, s (default 0 = none)')
    parser.add_argument('--outage-min', type=float, default=d['outage_min'],
                        help='S6.1: random outage length from, s (default 1)')
    parser.add_argument('--outage-max', type=float, default=d['outage_max'],
                        help='S6.1: random outage length to, s (default 5)')
    parser.add_argument('--trace', default=d['trace'],
                        help='S12: play a link trace: a name in tools/sim/traces, a CSV path, fit (seeded) or '
                             'stress_120s; sets delay (RTT/2), loss and outages over time (default none)')
    parser.add_argument('--loss-scale', type=float, default=d['loss_scale'],
                        help='S12 N4: the trace\'s loss times this, e.g. 0.33 for video packets that may be lost '
                             'less often than MAVLink messages (outages stay) (default 1)')
    parser.add_argument('--trace-start', type=float, default=d['trace_start'],
                        help='S12: wall clock time (time.time()) where the trace starts; give the same one to '
                             'every proxy of one bench so that video and MAVLink see the same outages '
                             '(default: when this program starts)')


def _trace_clock(args):
    """S12: one clock and one seed for every session of this program that plays the trace."""
    if getattr(args, 'trace', None):
        if getattr(args, 'trace_start', None) is None:
            args.trace_start = time.time()
        if getattr(args, 'trace_seed', None) is None:
            args.trace_seed = args.seed
    return args


def parse_impairment_args(parser, argv=None):
    """parser.parse_args with --profile values as defaults (explicit options win)."""
    known, _rest = parser.parse_known_args(argv)
    if known.profile:
        parser.set_defaults(**PROFILES[known.profile])
    return _trace_clock(parser.parse_args(argv))


def impairment_namespace(profile=None, **overrides):
    """The parsed-arguments namespace (defaults, a profile's values, overrides) for impairment_pair()."""
    values = dict(IMPAIRMENT_DEFAULTS)
    values['outage'] = []
    if profile:
        values.update(PROFILES[profile])
        values['profile'] = profile
    values.update(overrides)
    return _trace_clock(argparse.Namespace(**values))


def valid_outage(start, duration):
    """Finite start >= 0, duration >= 0 (inf = to the end of the run; NaN never)."""
    return math.isfinite(start) and start >= 0 and not math.isnan(duration) and duration >= 0


def outage_arg(text):
    """'START:DUR' seconds -> (start, duration)."""
    try:
        start, duration = (float(v) for v in text.split(':'))
    except ValueError:
        raise argparse.ArgumentTypeError('expected START:DUR in seconds, got {!r}'.format(text)) from None
    if not valid_outage(start, duration):
        raise argparse.ArgumentTypeError('START must be finite and >= 0, DUR >= 0, got {!r}'.format(text))
    return start, duration


def impairment_pair(args):
    """(uplink, downlink) impairments from parsed arguments, with distinct derived seeds; both share the
    outages (fixed and random); the competing stream is in the downlink only."""
    def get(name):
        return getattr(args, name, IMPAIRMENT_DEFAULTS[name])

    outages = list(get('outage') or ())
    if get('outage_every') > 0:
        outages += random_outages(args.seed, get('outage_every'), get('outage_min'), get('outage_max'))
    if get('outage_every_max') > 0:
        outages += interval_outages(args.seed, get('outage_every_min'), get('outage_every_max'), get('outage_min'),
                                    get('outage_max'))
    start = time.perf_counter()
    trace = up_trace = None
    if get('trace'):
        from tools.sim.link_model import TraceSchedule, load_trace
        segments = load_trace(get('trace'), get('trace_seed') if get('trace_seed') is not None else args.seed)
        trace, up_trace = TraceSchedule(segments, 'down'), TraceSchedule(segments, 'up')
        if get('trace_start') is not None:                   # the trace's clock, shared by every process
            start = time.perf_counter() - (time.time() - get('trace_start'))
    clock = getattr(args, 'clock', time.perf_counter)
    if getattr(args, 'start_time', None) is not None:
        start = args.start_time
    common = dict(start_time=start, clock=clock,
                  loss_phases=get('loss_phases'), spike_every_s=get('spike_every_s'), spike_ms=get('spike_ms'),
                  spike_len_s=get('spike_len_s'), mtu_bytes=get('mtu_bytes'), mtu_mode=get('mtu_mode'),
                  reliable=getattr(args, 'reliable', False), burst_loss=get('burst_loss'), burst_len=get('burst_len'), burst_share=get('burst_share'),
                  reorder_p=get('reorder_p'), reorder_ms=get('reorder_ms'), rate_kbps=get('rate_kbps'),
                  queue_ms=get('queue_ms'), jitter_tau_s=get('jitter_tau_s'), in_order=get('in_order'),
                  outages=sorted(outages), schedule_seed=args.seed * 2 + 2,   # the downlink's: S7 N0 numbers hold
                  loss_scale=get('loss_scale'))
    tcp_cc = common['reliable'] and get('tcp_cc')
    if tcp_cc:
        common['reliable'] = False          # S12 N4: the datagram link under a TCP with congestion control
    up = LinkImpairment(args.delay_ms, args.jitter_ms, args.loss, seed=args.seed * 2 + 1, trace=up_trace, **common)
    down = LinkImpairment(args.delay_ms, args.jitter_ms, args.loss, seed=args.seed * 2 + 2, trace=trace,
                          competing_kbps=get('competing_kbps'), competing_fps=get('competing_fps'),
                          competing_gop=get('competing_gop'), competing_iframe=get('competing_iframe'), **common)
    if tcp_cc:
        from tools.sim.tcp_model import TcpFlow
        return TcpFlow(up, down, clock=clock), TcpFlow(down, up, clock=clock)
    return up, down
