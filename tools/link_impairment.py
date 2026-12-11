"""Link impairment for one direction of a link: delay, jitter and loss, without netem.

Used by tools/fake_robot.py (both directions, per MAVLink message) and tools/sim/lossy_relay.py
(per UDP datagram). Works on Windows; seeded, so a test sees the same drops every run.

Each item submitted is either dropped (probability `loss`) or released after
delay_ms + uniform(-jitter_ms, +jitter_ms) (never below 0). As with netem, jitter can reorder.

Outages (S5.4, a link cut): everything is dropped inside a window `outages` [(start_s, duration_s)]
counted from the impairment's creation, or while `blackout` is True (switched at run time). An item
in flight while a window was open is dropped too, as a cut cable loses it (checked against its own
submit / release times, so a short window between two polls still counts); a blackout drops what is
queued at the first poll during it.
"""
import argparse
import heapq
import math
import itertools
import random
import time


class LinkImpairment:
    def __init__(self, delay_ms=0.0, jitter_ms=0.0, loss=0.0, seed=None, clock=time.perf_counter, outages=()):
        if delay_ms < 0 or jitter_ms < 0:
            raise ValueError('delay_ms and jitter_ms must be >= 0')
        if not 0.0 <= loss <= 1.0:
            raise ValueError('loss must be in 0..1, got {}'.format(loss))
        self.delay_s = delay_ms / 1000.0
        self.jitter_s = jitter_ms / 1000.0
        self.loss = loss
        self._rng = random.Random(seed)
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
        self._t0 = clock()

    @property
    def active(self):
        return self.delay_s > 0 or self.jitter_s > 0 or self.loss > 0 or bool(self.outages) or self.blackout

    def cut(self, now):
        """True while the link is cut (a blackout, or inside an outage window)."""
        if self.blackout:
            return True
        since = now - self._t0
        return any(start <= since < start + duration for start, duration in self.outages)

    def submit(self, item, now=None):
        """Queue `item`; return False when it is dropped."""
        self.submitted += 1
        now = self._clock() if now is None else now
        if self.cut(now):
            self.dropped += 1
            self.outage_dropped += 1
            return False
        if self.loss > 0 and self._rng.random() < self.loss:
            self.dropped += 1
            return False
        delay = self.delay_s
        if self.jitter_s > 0:
            delay += self._rng.uniform(-self.jitter_s, self.jitter_s)
        heapq.heappush(self._queue, (now + max(0.0, delay), next(self._order), now, item))
        return True

    def _cut_between(self, t_from, t_to):
        """True when an outage window overlaps [t_from, t_to] (both clock times)."""
        a, b = t_from - self._t0, t_to - self._t0
        return any(start <= b and a < start + duration for start, duration in self.outages)

    def pop_due(self, now=None):
        """Items whose release time has come, in release order."""
        now = self._clock() if now is None else now
        if self._queue and self.cut(now):
            self.outage_dropped += len(self._queue)
            self.dropped += len(self._queue)
            self._queue.clear()
            return []
        due = []
        while self._queue and self._queue[0][0] <= now:
            release, _n, submitted, item = heapq.heappop(self._queue)
            if self._cut_between(submitted, release):        # in flight while a window was open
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


def add_impairment_arguments(parser):
    """The --delay-ms/--jitter-ms/--loss/--seed options shared by fake_robot and lossy_relay."""
    parser.add_argument('--delay-ms', type=float, default=0.0,
                        help='one-way delay added in each direction, ms (default 0)')
    parser.add_argument('--jitter-ms', type=float, default=0.0,
                        help='uniform jitter +-ms around the delay, each direction (default 0)')
    parser.add_argument('--loss', type=float, default=0.0,
                        help='drop probability 0..1, each direction (default 0)')
    parser.add_argument('--seed', type=int, default=1,
                        help='random seed for loss, jitter and sensor noise (default 1)')
    parser.add_argument('--outage', type=outage_arg, action='append', default=[], metavar='START:DUR',
                        help='cut the link (both directions, 100%% loss) DUR seconds from START seconds after '
                             'the start; repeatable (S5.4), e.g. --outage 10:2')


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
    """(uplink, downlink) impairments from parsed arguments, with distinct derived seeds."""
    outages = getattr(args, 'outage', None) or ()
    up = LinkImpairment(args.delay_ms, args.jitter_ms, args.loss, seed=args.seed * 2 + 1, outages=outages)
    down = LinkImpairment(args.delay_ms, args.jitter_ms, args.loss, seed=args.seed * 2 + 2, outages=outages)
    return up, down
