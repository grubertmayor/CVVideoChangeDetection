"""Tracker-independent proof that a tracked blob really moves (S13 T2).

Both trackers ask the same question: do the observed boxes of this track show motion that swaying grass, flicker and a
shaking camera do not show? Everything is in seconds, so lost frames, a link pause or another frame rate do not change it.

Several windows are tried at once. A fast object is proven in a short one, a slow one in a long one: the longer the window,
the smaller the needed shift. The statistics are strict in every window (measured on real clips: a stricter 2 s window lost
slow people and removed no false alarm). In a window the centre must

* go at least ``shift`` body lengths from the first to the last observation;
* have a least-squares speed at least ``t`` times its standard error (noise never below ``sigma_floor_px`` at 320 px);
* go straight: way from first to last / way walked >= ``straight``;
* keep its direction in every third of the window (something that sways turns back in one of them);
* never jump faster than ``max_step_bodies`` body lengths per 1/25 s (a box that hops to another blob).

An object that comes towards the camera or goes away hardly moves its centre: it is proven by its size, the mean of
ln(width) and ln(height). It must grow, or shrink, by ``change`` as steadily as above, and width **and** height must both go
that way. (Each side alone is too noisy: a person 12 px wide swings the legs; a car that turns changes only one side.)

Somebody who comes out from behind something appears in parts, first the head, then the legs (S15 D5). The centre jumps with
every part, so the proof fails, but one edge goes steadily. When the height changed by ``GREW`` within a window, the same
proof is tried with the upper and with the lower edge, with the same limits. The shift has to be sideways: the edge of a
patch that grows or dissolves at one side walks as well. ``edge_proof`` switches this rule off (S16 R).

A track that was mostly a small blob far away (S16 S) is more often a scrap of leaves: ``small`` asks for more, see
``SMALL_SHIFT``, and neither the edges, nor the size, nor the rule for large objects count.

A large new object needs none of this (S14 H): a hand is in within four frames and then stands. A track not older than
``LARGE_MAX_AGE_S`` whose box covered at least ``large_min_pct`` of the picture in its last three sights, over at least
``LARGE_SPAN_S`` of real time, is confirmed at once. ``quiet_since``: earlier sights do not count (the processor moves it on
after a warm-up and after a jump of the brightness, when a large part of the picture may differ from the model). What
was born in ``jump``, a pair of times around such a jump, was made by it and is no new object at all.

A smaller one that comes in through the edge and stands, or hides again, moves its centre too shortly for any window and is
too small for the rule above (S16 E). A new track that touched an edge from its first sight is confirmed as ``entered`` when
its inner side went straight in by ``EDGE_WAY_PX`` (at 320 px), did not swing back and it keeps its size: ``_came_in``.
"""

import bisect
import math

import numpy as np

REFERENCE_FPS = 25.0
REFERENCE_WIDTH_PX = 320.0

WINDOWS_S = (0.4, 0.65, 1.0, 2.0)
GROWTH_WINDOWS_S = (1.0, 2.0)
# setting key -> default, one row per window
SHIFT_KEYS = ('tracker_shift_w040', 'tracker_shift_w065', 'tracker_shift_w100', 'tracker_shift_w200')
T_KEYS = ('tracker_t_w040', 'tracker_t_w065', 'tracker_t_w100', 'tracker_t_w200')
STRAIGHT_KEYS = ('tracker_straight_w040', 'tracker_straight_w065', 'tracker_straight_w100', 'tracker_straight_w200')
GROWTH_KEYS = ('tracker_growth_w100', 'tracker_growth_w200')
GROWTH_T_KEYS = ('tracker_growth_t_w100', 'tracker_growth_t_w200')
DEFAULTS = {
    'tracker_shift_w040': 0.5, 'tracker_t_w040': 15.0, 'tracker_straight_w040': 0.82,
    'tracker_shift_w065': 0.42, 'tracker_t_w065': 16.0, 'tracker_straight_w065': 0.88,
    'tracker_shift_w100': 0.28, 'tracker_t_w100': 14.0, 'tracker_straight_w100': 0.92,
    'tracker_shift_w200': 0.24, 'tracker_t_w200': 14.0, 'tracker_straight_w200': 0.88,
    'tracker_growth_w100': 0.23, 'tracker_growth_t_w100': 7.0,
    'tracker_growth_w200': 0.09, 'tracker_growth_t_w200': 6.0,
    'tracker_turn_share': 0.4,
    'tracker_growth_sides': 0.6,
}
DEFAULT_MIN_HITS = 3
DEFAULT_MAX_STEP_BODIES = 0.45
DEFAULT_SIGMA_FLOOR_PX = 0.4
GREW = 1.5                            # highest / lowest box in the window: a part of the object was hidden
SMALL_FROM_S, SMALL_SHIFT, SMALL_STRAIGHT = 0.65, 1.0, 0.8     # windows, body lengths and way of a small one, at least
SMALL_SIGHTS = 12                     # a track is small when most of its last sights were
MIN_POINTS = 4                        # observations in a window; the size test needs 6
MIN_GROWTH_POINTS = 6
DEFAULT_LARGE_MIN_PCT = 4.0
LARGE_MAX_AGE_S = 1.5
LARGE_SIGHTS = 3
LARGE_SPAN_S = 0.12                   # three sights at 16 fps; at 30 fps 0.1 s of a damaged picture must not alert
EDGE_AGE_S, EDGE_SIGHTS = (0.4, 1.5), 5
EDGE_NEAR_PX, EDGE_WAY_PX, EDGE_DEPTH_PX, EDGE_BACK_PX = 2.5, 12.0, 14.0, 1.5     # at 320 px
EDGE_SPEED_PX_S = 300.0               # at 320 px: an arm that is in within 0.2 s goes 200, a reflection is there at once
EDGE_TOUCHES = 0.8                    # share of the sights at the edge
EDGE_STAYS, EDGE_SIZE = 0.6, 0.35     # share of the way that is kept; the side along the edge changes less than this
EDGE_MIN_SHARE = 0.005                # of the picture
INDEPENDENT_PER_S = 16.0             # boxes nearer in time repeat the same error: they add no certainty


def mostly_small(marks):
    """``marks`` of the last sights of a track: more than half of them were small blobs."""
    return 2 * sum(marks) > len(marks)


def center(box):
    return (float(box[0]) + float(box[2])) / 2.0, (float(box[1]) + float(box[3])) / 2.0


def body_size(box):
    return max(abs(float(box[2]) - float(box[0])), abs(float(box[3]) - float(box[1])))


def velocity(times, boxes, window_s=0.5):
    """Centre speed (x, y) in px/s: least squares over the last ``window_s``; (0, 0) with one observation."""
    points = [(t, center(b)) for t, b in zip(times, boxes) if b is not None and t >= times[-1] - window_s - 1e-6]
    if len(points) < 2:
        points = [(t, center(b)) for t, b in zip(times, boxes) if b is not None][-2:]
    if len(points) < 2:
        return 0.0, 0.0
    mean = sum(p[0] for p in points) / len(points)
    spread = sum((p[0] - mean) ** 2 for p in points)
    if spread <= 1e-9:
        return 0.0, 0.0
    return tuple(sum((t - mean) * c[axis] for t, c in points) / spread for axis in (0, 1))


def _slope(t, y):
    """(slope, sum of squared times, residuals) of a least-squares line; ``t`` is centred."""
    spread = float(t @ t)
    y = y - y.mean()
    b = float(t @ y) / spread
    return b, spread, y - b * t


def _weight(points, window):
    """The same motion gives the same t at 16, 25 and 60 frames per second."""
    return min(1.0, math.sqrt(INDEPENDENT_PER_S * window / points))


def _jumps(t, x, y, size):
    """Body lengths per 1/25 s between two sights."""
    steps = np.hypot(np.diff(x), np.diff(y))
    return steps / ((size[1:] + size[:-1]) / 2.0) / np.maximum(np.diff(t), 1e-3) / REFERENCE_FPS


def _way(xs, ys, first, stride):
    """The way walked in ~5 steps, as in ``_moves``, on plain lists: a few points are faster without numpy."""
    points = list(zip(xs[first::stride], ys[first::stride])) + [(xs[-1], ys[-1])]
    return sum(math.dist(p, q) for p, q in zip(points, points[1:]))


def _same_way(values, share):
    """The value keeps its direction from third to third, and no third stands (nearly) still."""
    k = len(values) // 3
    if k < 1:
        return False
    a, b, c = values[:k].mean(), values[k:2 * k].mean(), values[2 * k:].mean()
    first, second = b - a, c - b
    return bool(first * second > 0 and min(abs(first), abs(second)) > share * max(abs(first), abs(second)))


def minimum_confirmed_speed_bodies_per_second(settings, fps=None):
    """Slowest sideways motion the longest window can prove, in body lengths per second."""
    return min(float(settings.get(key, DEFAULTS[key])) / window for key, window in zip(SHIFT_KEYS, WINDOWS_S))


class MotionConfirmer:
    """``metrics(boxes, times)`` decides; ``times`` in seconds, ``None`` boxes are frames without the object."""

    def __init__(self, min_hits=DEFAULT_MIN_HITS, max_step_bodies=DEFAULT_MAX_STEP_BODIES,
                 sigma_floor_px=DEFAULT_SIGMA_FLOOR_PX, fps=REFERENCE_FPS, frame_size=None, thresholds=None,
                 large_min_pct=DEFAULT_LARGE_MIN_PCT, edge_proof=True, edge_entry=False):
        self.quiet_since = -math.inf
        self.jump = (math.inf, -math.inf)
        self.second_look = None                              # asks about the picture before a track is confirmed (S21)
        self.large_min_pct, self.edge_proof, self.edge_entry = DEFAULT_LARGE_MIN_PCT, True, False
        self.thresholds = dict(DEFAULTS)
        self.last_metrics = {}
        self.min_hits, self.max_step_bodies = DEFAULT_MIN_HITS, DEFAULT_MAX_STEP_BODIES
        self.sigma_floor_px, self.fps, self.frame_size = DEFAULT_SIGMA_FLOOR_PX, REFERENCE_FPS, None
        self.configure(min_hits=min_hits, max_step_bodies=max_step_bodies, sigma_floor_px=sigma_floor_px, fps=fps,
                       frame_size=frame_size, thresholds=thresholds, large_min_pct=large_min_pct, edge_proof=edge_proof,
                       edge_entry=edge_entry)

    def configure(self, min_hits=None, max_step_bodies=None, sigma_floor_px=None, fps=None, frame_size=None,
                  thresholds=None, large_min_pct=None, edge_proof=None, edge_entry=None):
        """Change single values; None keeps one."""
        if large_min_pct is not None:
            self.large_min_pct = max(0.0, float(large_min_pct))
        if edge_proof is not None:
            self.edge_proof = bool(edge_proof)
        if edge_entry is not None:
            self.edge_entry = bool(edge_entry)
        if min_hits is not None:
            self.min_hits = max(1, int(min_hits))
        if max_step_bodies is not None:
            self.max_step_bodies = max(0.01, float(max_step_bodies))
        if sigma_floor_px is not None:
            self.sigma_floor_px = max(0.0, float(sigma_floor_px))
        if fps is not None:
            self.fps = max(0.01, float(fps))
        if frame_size is not None:
            self.frame_size = tuple(frame_size)
        for key, value in (thresholds or {}).items():
            if key in DEFAULTS and value is not None:
                self.thresholds[key] = max(0.0, float(value))
        width = self.frame_size[0] if self.frame_size and self.frame_size[0] > 0 else REFERENCE_WIDTH_PX
        self.effective_sigma_floor = max(1e-6, self.sigma_floor_px * width / REFERENCE_WIDTH_PX)
        self._motion = tuple(zip(WINDOWS_S, *([self.thresholds[k] for k in keys]
                                              for keys in (SHIFT_KEYS, T_KEYS, STRAIGHT_KEYS))))
        self._motion_small = tuple((window, max(shift, SMALL_SHIFT), t_min, max(straight, SMALL_STRAIGHT))
                                   for window, shift, t_min, straight in self._motion if window >= SMALL_FROM_S)
        self._growth = tuple(zip(GROWTH_WINDOWS_S, *([self.thresholds[k] for k in keys]
                                                     for keys in (GROWTH_KEYS, GROWTH_T_KEYS))))
        return self

    @property
    def history_s(self):
        """How much of a track the decision needs."""
        return max(WINDOWS_S) + 0.1

    @property
    def required_observations(self):
        return max(MIN_POINTS, self.min_hits)

    @staticmethod
    def refuse(reason='insufficient_history'):
        return {'confirmed': False, 'reason': reason, 'points': 0, 'window': 0.0, 'speed': 0.0, 't_stat': 0.0,
                'net_body': 0.0, 'straightness': 0.0, 'max_step': 0.0, 'body': 0.0, 'growth': 0.0, 'conditions': {}}

    def is_confirmed(self, boxes, times=None):
        return bool(self.metrics(boxes, times)['confirmed'])

    def metrics(self, boxes, times=None, small=False, way=1.0):
        """The decision and the numbers of the window that proved it (else of the window nearest to a proof). ``way``: how many
        times the usual way, or change of the size, is asked for."""
        self.last_metrics = self._decide(boxes, times, small, way)
        return dict(self.last_metrics)

    def judge(self, boxes, times, born, small=False):
        """The decision about a track that is seen now: it moves, it is large and new, or it came in through the edge."""
        result = self._first_look(boxes, times, born, small)
        return self._ask(result, boxes, times, (born, id(times)), small, born)

    def prove_again(self, boxes, times, key):
        """The proof of motion for a track whose first proof is spent (``object_memory``); ``key`` names it."""
        return self._ask(self.metrics(boxes, times), boxes, times, key)

    def _ask(self, result, boxes, times, key, small=False, born=math.inf):
        if self.second_look is not None:
            result = self.last_metrics = self.second_look.judge(self, result, boxes, times, key, small, born)
        return result

    def _first_look(self, boxes, times, born, small):
        result = self.metrics(boxes, times, small) if len(times) >= self.required_observations else self.refuse()
        if small:
            return result
        if not result['confirmed'] and self._large_and_new(boxes, times, born):
            result.update(confirmed=True, reason='large', body=body_size(boxes[-1]))
            self.last_metrics = dict(result)
        if not result['confirmed'] and self.edge_entry and self._came_in(boxes, times, born):
            result.update(confirmed=True, reason='entered', body=body_size(boxes[-1]))
            self.last_metrics = dict(result)
        return result

    def _came_in(self, boxes, times, born):
        """A new object came in through the edge of the picture and is still there."""
        if self.frame_size is None or len(times) < EDGE_SIGHTS or times[0] > born + 0.05:
            return False
        if not EDGE_AGE_S[0] - 1e-6 <= times[-1] - born <= EDGE_AGE_S[1]:
            return False
        if times[0] <= self.quiet_since or self.jump[0] <= born <= self.jump[1]:
            return False
        (width, height), first = self.frame_size, boxes[0]
        scale = width / REFERENCE_WIDTH_PX
        near = EDGE_NEAR_PX * scale
        if min(first[0], width - 1 - first[2], first[1], height - 1 - first[3]) > near:
            return False                                     # most tracks end here
        x1, y1, x2, y2 = np.array([box[:4] for box in boxes], dtype=np.float64).T
        times = np.array(times, dtype=np.float64)
        if ((x2 - x1) * (y2 - y1))[-3:].min() < EDGE_MIN_SHARE * width * height:
            return False
        for outer, depth, along in ((x1, x2, y2 - y1), (width - 1 - x2, width - 1 - x1, y2 - y1),
                                    (y1, y2, x2 - x1), (height - 1 - y2, height - 1 - y1, x2 - x1)):
            if outer[0] <= near and np.mean(outer <= near) >= EDGE_TOUCHES and self._went_in(times, depth, along, scale):
                return True
        return False

    @staticmethod
    def _went_in(times, depth, along, scale):
        """The inner side went straight in and stayed; the side along the edge keeps its length from then on."""
        way = depth - depth[0]
        far = way.max()
        if far < EDGE_WAY_PX * scale or depth[-1] < EDGE_DEPTH_PX * scale:
            return False
        there = int(np.argmax(way >= 0.9 * far))
        rest, usual = way[there:], float(np.median(along[there:]))
        if (np.diff(way[:there + 1]) > EDGE_SPEED_PX_S * scale * np.diff(times[:there + 1])).any():
            return False                                     # it did not go in, it was suddenly there: a reflection
        return bool(len(rest) >= 2 and np.diff(way[:there + 1]).min() >= -EDGE_BACK_PX * scale and rest.min() >= EDGE_STAYS * far
                    and np.abs(along[there:] - usual).max() <= EDGE_SIZE * usual)

    def _large_and_new(self, boxes, times, born):
        now = times[-1]
        if self.large_min_pct <= 0 or self.frame_size is None or now - born > LARGE_MAX_AGE_S or len(times) < LARGE_SIGHTS:
            return False
        if self.jump[0] <= born <= self.jump[1]:
            return False
        smallest = self.large_min_pct / 100.0 * self.frame_size[0] * self.frame_size[1]
        sights = 0
        for t, box in zip(reversed(times), reversed(boxes)):
            if t <= self.quiet_since or (box[2] - box[0]) * (box[3] - box[1]) < smallest:
                return False
            sights += 1
            if sights >= LARGE_SIGHTS and now - t >= LARGE_SPAN_S - 1e-6:
                return True
        return False

    def _decide(self, boxes, times, small=False, way=1.0):
        if times is None:
            times = [index / self.fps for index in range(len(boxes))]
        seen = [(t, b) for t, b in zip(times, boxes) if b is not None]
        if len(seen) < self.required_observations:
            return self.refuse()
        since = seen[-1][0] - self.history_s
        seen = [item for item in seen if item[0] >= since]
        if len(seen) < self.required_observations:
            return self.refuse()
        t = np.array([item[0] for item in seen], dtype=np.float64)
        b = np.array([item[1][:4] for item in seen], dtype=np.float64)
        x, y = (b[:, 0] + b[:, 2]) / 2.0, (b[:, 1] + b[:, 3]) / 2.0
        w, h = np.maximum(b[:, 2] - b[:, 0], 1e-3), np.maximum(b[:, 3] - b[:, 1], 1e-3)
        size = np.maximum(w, h)
        jump = _jumps(t, x, y, size)
        best = None
        for window, shift, t_min, straight in self._motion_small if small else self._motion:
            result = self._moves(window, shift * way, t_min, straight, t, x, y, size, jump)
            if result is None:
                continue
            if result['confirmed']:
                return result
            if best is None or sum(result['conditions'].values()) > sum(best['conditions'].values()):
                best = result
        if small:
            return best if best is not None else self.refuse('window_too_short')
        result = self._steady_edge(t, x, b, h, size, way) if self.edge_proof else None
        if result is not None:
            return result
        for window, change, t_min in self._growth:
            result = self._grows(window, change * way, t_min, t, w, h, size)
            if result is not None:
                return result
        return best if best is not None else self.refuse('window_too_short')

    def _steady_edge(self, t, x, b, h, size, way=1.0):
        """The same proof with the upper or the lower edge in place of the centre, else None."""
        high = h.tolist()
        if max(high) < GREW * min(high):
            return None
        # a few numbers are faster without numpy, and most tracks end at one of these cheap tests
        times, xs, body, sides = t.tolist(), x.tolist(), size.tolist(), None
        for window, shift, t_min, straight in self._motion:
            shift *= way
            first = bisect.bisect_left(times, times[-1] - window - 1e-6)
            n = len(times) - first
            if n < MIN_POINTS or max(high[first:]) < GREW * min(high[first:]):
                continue
            if sides is None:
                sides = [(edge, edge.tolist()) for edge in (b[:, 1], b[:, 3])]
            if abs(xs[-1] - xs[first]) < shift * sum(body[first:]) / n:
                continue                                     # a patch that grows or dissolves at one side goes nowhere
            for edge, ys in sides:
                net = math.hypot(xs[-1] - xs[first], ys[-1] - ys[first])
                if net < straight * _way(xs, ys, first, max(1, n // 5)):
                    continue
                result = self._moves(window, shift, t_min, straight, t, x, edge, size, _jumps(t, x, edge, size))
                if result is not None and result['confirmed']:
                    return result
        return None

    def _moves(self, window, shift, t_min, straight, t, x, y, size, jump):
        first = int(np.searchsorted(t, t[-1] - window - 1e-6))
        n = len(t) - first
        span = t[-1] - t[first]
        if n < MIN_POINTS or span <= 0 or (window > 0.4 and span < 0.6 * window):
            return None
        x, y, body = x[first:], y[first:], float(size[first:].mean())
        net = math.hypot(x[-1] - x[0], y[-1] - y[0])
        result = dict(self.refuse('none'), points=n, window=window, net_body=net / body, body=body,
                      max_step=float(jump[first:].max()))
        conditions = result['conditions'] = {'net_body': result['net_body'] >= shift,
                                             'max_step': result['max_step'] <= self.max_step_bodies}
        if not all(conditions.values()):
            return result                                    # the cheap tests first: most swaying ends here
        centred = t[first:] - t[first:].mean()
        bx, spread, rx = _slope(centred, x)
        by, _, ry = _slope(centred, y)
        sigma = max(math.sqrt(float(rx @ rx + ry @ ry) / n), self.effective_sigma_floor)
        speed = math.hypot(bx, by)
        stride = max(1, n // 5)                              # the way walked in ~5 steps: box noise is no detour
        px, py = np.append(x[::stride], x[-1]), np.append(y[::stride], y[-1])
        way = float(np.hypot(np.diff(px), np.diff(py)).sum()) + 1e-6
        result.update(speed=speed, t_stat=speed * math.sqrt(spread) / sigma * _weight(n, window), straightness=net / way)
        conditions['t_stat'] = result['t_stat'] >= t_min
        conditions['straightness'] = result['straightness'] >= straight
        conditions['same_way'] = _same_way((x * bx + y * by) / (speed + 1e-9), self.thresholds['tracker_turn_share'])
        if all(conditions.values()):
            result.update(confirmed=True, reason='motion')
        return result

    def _grows(self, window, change, t_min, t, w, h, size):
        first = int(np.searchsorted(t, t[-1] - window - 1e-6))
        n = len(t) - first
        if n < MIN_GROWTH_POINTS or t[-1] - t[first] < 0.8 * window:
            return None
        body = float(size[first:].mean())
        centred = t[first:] - t[first:].mean()
        span = float(t[-1] - t[first])
        floor = self.effective_sigma_floor / body
        wide, high = np.log(w[first:]), np.log(h[first:])
        z = (wide + high) / 2.0
        slope, spread, rest = _slope(centred, z)
        if abs(slope) * span < change:
            return None
        strength = abs(slope) * math.sqrt(spread) / max(math.sqrt(float(rest @ rest) / n), floor) * _weight(n, window)
        if strength < t_min or not _same_way(z, self.thresholds['tracker_turn_share']):
            return None
        for side in (wide, high):
            if float(centred @ (side - side.mean())) / spread * slope < self.thresholds['tracker_growth_sides'] * slope * slope:
                return None
        return dict(self.refuse('growth' if slope > 0 else 'shrink'), confirmed=True, points=n, window=window, body=body,
                    t_stat=strength, growth=slope * span, conditions={'growth': True})
