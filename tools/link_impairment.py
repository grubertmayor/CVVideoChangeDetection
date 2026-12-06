"""Link impairment for one direction of a link: delay, jitter and loss, without netem.

Used by tools/fake_robot.py (both directions, per MAVLink message) and tools/sim/lossy_relay.py
(per UDP datagram). Works on Windows; seeded, so a test sees the same drops every run.

Each item submitted is either dropped (probability `loss`) or released after
delay_ms + uniform(-jitter_ms, +jitter_ms) (never below 0). As with netem, jitter can reorder.
"""
import heapq
import itertools
import random
import time


class LinkImpairment:
    def __init__(self, delay_ms=0.0, jitter_ms=0.0, loss=0.0, seed=None, clock=time.perf_counter):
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

    @property
    def active(self):
        return self.delay_s > 0 or self.jitter_s > 0 or self.loss > 0

    def submit(self, item, now=None):
        """Queue `item`; return False when it is dropped."""
        self.submitted += 1
        if self.loss > 0 and self._rng.random() < self.loss:
            self.dropped += 1
            return False
        now = self._clock() if now is None else now
        delay = self.delay_s
        if self.jitter_s > 0:
            delay += self._rng.uniform(-self.jitter_s, self.jitter_s)
        heapq.heappush(self._queue, (now + max(0.0, delay), next(self._order), item))
        return True

    def pop_due(self, now=None):
        """Items whose release time has come, in release order."""
        now = self._clock() if now is None else now
        due = []
        while self._queue and self._queue[0][0] <= now:
            due.append(heapq.heappop(self._queue)[2])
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


def impairment_pair(args):
    """(uplink, downlink) impairments from parsed arguments, with distinct derived seeds."""
    up = LinkImpairment(args.delay_ms, args.jitter_ms, args.loss, seed=args.seed * 2 + 1)
    down = LinkImpairment(args.delay_ms, args.jitter_ms, args.loss, seed=args.seed * 2 + 2)
    return up, down
