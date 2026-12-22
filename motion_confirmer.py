"""Tracker-independent statistical motion confirmation.

Both SimpleTracker and OC-SORT use the same decision rule.  Over the last
``L = min(history, Lmax)`` observations we fit ``x(t)`` and ``y(t)`` by ordinary
least squares and require all three of:

* the slope magnitude divided by its standard error is at least ``t_min``;
* the net centre displacement is at least ``d_min`` object bodies;
* the path is straight enough, ``net / path >= straight_min``.

A registered guard also rejects implausible per-frame jumps greater than
``tracker_max_step_bodies`` (default ``DEFAULT_MAX_STEP_BODIES``).  Raising it
lets faster movers confirm but makes detached-blob re-association more likely;
lowering it suppresses those merges at the cost of missed fast movers.  It is
included in the diagnostic conditions and in the trade-off report.

A separate, explicitly reported exception keeps the old "approaching object"
behaviour: monotonically growing boxes with an almost fixed centre may confirm
even though the centre does not translate.

All thresholds are expressed in processing-pixel coordinates.  The window
lengths and the noise floor scale linearly with the capture FPS relative to
25 FPS, and the noise floor scales linearly with the processing width relative
to 320 px.
"""

import math

REFERENCE_FPS = 25.0
REFERENCE_WIDTH_PX = 320.0

DEFAULT_MIN_HITS = 3
DEFAULT_T_MIN = 5.0
DEFAULT_MIN_DISPLACEMENT_BODIES = 0.25
DEFAULT_STRAIGHTNESS_MIN = 0.7
DEFAULT_MAX_STEP_BODIES = 0.6
DEFAULT_STAT_WINDOW_MIN = 4
DEFAULT_STAT_WINDOW_MAX = 24
DEFAULT_SIGMA_FLOOR_PX = 0.4
DEFAULT_MIN_SIZE_GROWTH = 1.5
DEFAULT_SIZE_GROWTH_CV = 0.8
DEFAULT_STILLNESS_BODIES = 0.2
EDGE_MARGIN_PX = 5


def scaled_window(value, fps=REFERENCE_FPS, minimum=2):
    """Scale a 25-FPS reference window to the capture frame rate."""
    scale = max(0.01, float(fps)) / REFERENCE_FPS
    return max(minimum, int(round(float(value) * scale)))


def scaled_sigma_floor(value, fps=REFERENCE_FPS, frame_width=None):
    """Scale a 0.4 px @ 320 px / 25 FPS floor to the current frame."""
    scale = max(0.01, float(fps)) / REFERENCE_FPS
    width = REFERENCE_WIDTH_PX if frame_width is None else float(frame_width)
    return max(0.0, float(value)) * max(width, 1.0) / REFERENCE_WIDTH_PX * scale


def minimum_confirmed_speed_bodies_per_second(settings, fps=None):
    """Slowest translation that can satisfy ``d_min`` inside the max window."""
    reference_fps = REFERENCE_FPS if fps is None else float(fps)
    if reference_fps <= 0.0:
        return 0.0
    window_max = scaled_window(
        settings.get('tracker_stat_window_max', DEFAULT_STAT_WINDOW_MAX),
        reference_fps,
    )
    d_min = float(settings.get(
        'tracker_min_displacement_bodies', DEFAULT_MIN_DISPLACEMENT_BODIES
    ))
    intervals = max(1, window_max - 1)
    return d_min * reference_fps / intervals


class MotionConfirmer:
    """Decide whether an aligned box history proves motion.

    ``boxes`` may contain ``None`` for missed frames.  ``frame_indices``, when
    supplied, gives the real frame numbers so gaps stretch the time axis instead
    of being compressed into consecutive samples.
    """

    def __init__(
        self,
        min_hits=DEFAULT_MIN_HITS,
        window=None,
        min_displacement_bodies=DEFAULT_MIN_DISPLACEMENT_BODIES,
        t_min=DEFAULT_T_MIN,
        t_stat_min=None,
        straightness_min=DEFAULT_STRAIGHTNESS_MIN,
        max_step_bodies=DEFAULT_MAX_STEP_BODIES,
        stat_window_min=DEFAULT_STAT_WINDOW_MIN,
        stat_window_max=DEFAULT_STAT_WINDOW_MAX,
        sigma_floor_px=DEFAULT_SIGMA_FLOOR_PX,
        fps=REFERENCE_FPS,
        frame_size=None,
        min_size_growth=DEFAULT_MIN_SIZE_GROWTH,
        size_growth_cv=DEFAULT_SIZE_GROWTH_CV,
        stillness_bodies=DEFAULT_STILLNESS_BODIES,
        path_efficiency=None,
        direction_consistency=None,
        gating_factor=None,
    ):
        # window/path_efficiency/direction_consistency/gating_factor are kept
        # as accepted arguments for old callers but deliberately unused.
        self.min_hits = max(1, int(min_hits))
        if t_stat_min is not None:
            t_min = t_stat_min
        self.t_min = max(0.0, float(t_min))
        self.min_displacement_bodies = max(0.0, float(min_displacement_bodies))
        self.straightness_min = max(0.0, float(straightness_min))
        self.max_step_bodies = max(0.01, float(max_step_bodies))
        self.stat_window_min_base = max(2, int(stat_window_min))
        self.stat_window_max_base = max(
            self.stat_window_min_base, int(stat_window_max)
        )
        self.sigma_floor_px = max(0.0, float(sigma_floor_px))
        self.fps = max(0.01, float(fps))
        self.frame_size = None if frame_size is None else tuple(frame_size)
        self.min_size_growth = max(1.0, float(min_size_growth))
        self.size_growth_cv = max(0.0, float(size_growth_cv))
        self.stillness_bodies = max(0.0, float(stillness_bodies))
        self.last_metrics = {}
        self._recompute()

    def _recompute(self):
        # A window shorter than ``min_hits`` can never be filled, so both
        # effective bounds are clamped to the hit requirement as well.
        min_required = max(2, self.min_hits)
        self.stat_window_min = max(
            min_required,
            int(math.ceil(self.stat_window_min_base * self.fps / REFERENCE_FPS)),
        )
        self.stat_window_max = max(
            self.stat_window_min,
            min_required,
            scaled_window(self.stat_window_max_base, self.fps),
        )
        width = REFERENCE_WIDTH_PX
        if self.frame_size and self.frame_size[0] > 0:
            width = float(self.frame_size[0])
        self.effective_sigma_floor = scaled_sigma_floor(
            self.sigma_floor_px, self.fps, width
        )
        # Older callers size track deques by ``window``; keep it equal to the
        # effective maximum so history is never truncated too early.
        self.window = self.stat_window_max

    def configure(self, **values):
        """Update individual thresholds in place; ``None`` means unchanged."""
        if values.get('t_stat_min') is not None and values.get('t_min') is None:
            values = dict(values)
            values['t_min'] = values['t_stat_min']
        for name in ('min_hits', 't_min', 'min_displacement_bodies',
                     'straightness_min', 'max_step_bodies',
                     'stat_window_min', 'stat_window_max',
                     'sigma_floor_px', 'fps', 'frame_size', 'min_size_growth',
                     'size_growth_cv', 'stillness_bodies'):
            if values.get(name) is None:
                continue
            value = values[name]
            if name == 'min_hits':
                value = max(1, int(value))
            elif name == 'stat_window_min':
                self.stat_window_min_base = max(2, int(value))
                continue
            elif name == 'stat_window_max':
                self.stat_window_max_base = max(2, int(value))
                continue
            elif name == 'fps':
                value = max(0.01, float(value))
            elif name == 'frame_size':
                value = None if value is None else tuple(value)
            else:
                value = float(value)
            setattr(self, name, value)
        self.stat_window_min_base = max(2, int(self.stat_window_min_base))
        self.stat_window_max_base = max(
            self.stat_window_min_base, int(self.stat_window_max_base)
        )
        self.t_min = max(0.0, float(self.t_min))
        self.min_displacement_bodies = max(0.0, float(self.min_displacement_bodies))
        self.straightness_min = max(0.0, float(self.straightness_min))
        self.max_step_bodies = max(0.01, float(self.max_step_bodies))
        self.sigma_floor_px = max(0.0, float(self.sigma_floor_px))
        self.min_size_growth = max(1.0, float(self.min_size_growth))
        self.size_growth_cv = max(0.0, float(self.size_growth_cv))
        self.stillness_bodies = max(0.0, float(self.stillness_bodies))
        self._recompute()
        return self

    @staticmethod
    def center(box):
        return ((float(box[0]) + float(box[2])) / 2.0,
                (float(box[1]) + float(box[3])) / 2.0)

    @staticmethod
    def distance(first, second):
        return ((first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2) ** 0.5

    @staticmethod
    def area(box):
        width = max(0.0, float(box[2]) - float(box[0]))
        height = max(0.0, float(box[3]) - float(box[1]))
        return width * height

    @staticmethod
    def body_size(box):
        width = abs(float(box[2]) - float(box[0]))
        height = abs(float(box[3]) - float(box[1]))
        return max(width, height)

    @staticmethod
    def _growth(areas):
        """Return (last/first, relative variance of deltas) for growth."""
        if len(areas) < 2 or areas[0] <= 0.0:
            return 0.0, float('inf')
        for first, second in zip(areas, areas[1:]):
            if second <= first:
                return 0.0, float('inf')
        deltas = [second - first for first, second in zip(areas, areas[1:])]
        mean_delta = sum(deltas) / len(deltas)
        if mean_delta <= 0.0:
            return 0.0, float('inf')
        variance = sum((delta - mean_delta) ** 2 for delta in deltas) / len(deltas)
        return areas[-1] / areas[0], (variance ** 0.5) / mean_delta

    @property
    def required_observations(self):
        """Fewest observations in the window that metrics() accepts."""
        return max(self.min_hits, self.stat_window_min)

    def reject_insufficient(self):
        """Record and return the 'insufficient_history' decision without computing it."""
        self.last_metrics = self._reject()
        return dict(self.last_metrics)

    @staticmethod
    def _reject(reason='insufficient_history'):
        return {
            'confirmed': False,
            'reason': reason,
            'points': 0,
            'frames': [],
            'speed': 0.0,
            't_stat': 0.0,
            'net': 0.0,
            'net_body': 0.0,
            'path': 0.0,
            'straightness': 0.0,
            'body': 0.0,
            'sigma': 0.0,
            'sxx': 0.0,
            'max_step': 0.0,
            'area_ratio': 0.0,
            'growth_cv': float('inf'),
            'conditions': {},
        }

    def metrics(self, boxes, frame_indices=None):
        """Return the full statistical decision for ``boxes``."""
        items = list(boxes)
        if frame_indices is None:
            indices = list(range(len(items)))
        else:
            indices = list(frame_indices)[:len(items)]
        if len(items) > self.stat_window_max:
            items = items[-self.stat_window_max:]
            indices = indices[-self.stat_window_max:]
        observations = [
            (float(index), box) for index, box in zip(indices, items)
            if box is not None
        ]
        required = self.required_observations
        if len(observations) < required:
            self.last_metrics = self._reject()
            return dict(self.last_metrics)

        times = [item[0] for item in observations]
        valid = [item[1] for item in observations]
        count = len(times)
        mean_time = sum(times) / count
        sxx = sum((time - mean_time) ** 2 for time in times)
        if sxx <= 0.0:
            self.last_metrics = self._reject('zero_time_span')
            return dict(self.last_metrics)

        xs = [float(box[0]) + (float(box[2]) - float(box[0])) / 2.0 for box in valid]
        ys = [float(box[1]) + (float(box[3]) - float(box[1])) / 2.0 for box in valid]
        centered = [time - mean_time for time in times]
        mean_x = sum(xs) / count
        mean_y = sum(ys) / count
        vx = sum(dt * (x - mean_x) for dt, x in zip(centered, xs)) / sxx
        vy = sum(dt * (y - mean_y) for dt, y in zip(centered, ys)) / sxx
        speed = math.hypot(vx, vy)
        residual_squares = 0.0
        for dt, x, y in zip(centered, xs, ys):
            residual_squares += (x - mean_x - vx * dt) ** 2
            residual_squares += (y - mean_y - vy * dt) ** 2
        residual_std = math.sqrt(residual_squares / count)
        sigma = max(residual_std, self.effective_sigma_floor)
        t_stat = speed * math.sqrt(sxx) / sigma if sigma > 0.0 else 0.0

        centers = list(zip(xs, ys))
        net = self.distance(centers[0], centers[-1])
        path = sum(
            self.distance(first, second)
            for first, second in zip(centers, centers[1:])
        )
        straightness = net / path if path > 0.0 else 0.0
        bodies = [self.body_size(box) for box in valid]
        body = sum(bodies) / count if count else 0.0
        net_body = net / body if body > 0.0 else 0.0
        max_step = 0.0
        observations_3d = list(zip(times, centers, bodies))
        for first, second in zip(observations_3d, observations_3d[1:]):
            first_time, first_center, first_body = first
            second_time, second_center, second_body = second
            elapsed = max(0.001, second_time - first_time)
            step_body = (first_body + second_body) / 2.0
            if step_body > 0.0:
                max_step = max(
                    max_step,
                    self.distance(first_center, second_center) / step_body / elapsed,
                )

        areas = [self.area(box) for box in valid]
        area_ratio, growth_cv = self._growth(areas)
        conditions = {
            't_stat': t_stat >= self.t_min,
            'net_body': net_body >= self.min_displacement_bodies,
            'straightness': straightness >= self.straightness_min,
            'max_step': max_step <= self.max_step_bodies,
        }
        statistical = all(conditions.values())
        growth = (
            area_ratio >= self.min_size_growth
            and growth_cv <= self.size_growth_cv
            and net_body <= self.stillness_bodies
        )
        reason = 'statistical' if statistical else ('growth' if growth else 'none')
        self.last_metrics = {
            'confirmed': statistical or growth,
            'reason': reason,
            'points': count,
            'frames': times,
            'speed': speed,
            't_stat': t_stat,
            'net': net,
            'net_body': net_body,
            'path': path,
            'straightness': straightness,
            'body': body,
            'sigma': sigma,
            'sxx': sxx,
            'max_step': max_step,
            'area_ratio': area_ratio,
            'growth_cv': growth_cv,
            'conditions': conditions,
            'growth': growth,
        }
        return dict(self.last_metrics)

    def is_confirmed(self, boxes, frame_indices=None):
        """Return True when the aligned box history proves motion."""
        return bool(self.metrics(boxes, frame_indices)['confirmed'])

    def explain(self, boxes, frame_indices=None):
        """Human-readable passing/failing conditions for diagnostics."""
        metrics = self.metrics(boxes, frame_indices)
        if metrics['reason'] == 'statistical':
            return (
                'statistical: t_stat={:.2f}>={:.2f}, '
                'net/body={:.3f}>={:.3f}, straightness={:.3f}>={:.3f}, '
                'max_step={:.3f}<={:.3f}'
            ).format(
                metrics['t_stat'], self.t_min,
                metrics['net_body'], self.min_displacement_bodies,
                metrics['straightness'], self.straightness_min,
                metrics.get('max_step', 0.0), self.max_step_bodies,
            )
        if metrics['reason'] == 'growth':
            return (
                'growth: area_ratio={:.2f}>={:.2f}, cv={:.2f}<={:.2f}, '
                'net/body={:.3f}<={:.3f}'
            ).format(
                metrics['area_ratio'], self.min_size_growth,
                metrics['growth_cv'], self.size_growth_cv,
                metrics['net_body'], self.stillness_bodies,
            )
        conditions = metrics.get('conditions') or {}
        return (
            'rejected: t_stat={:.2f}<{:.2f}, net/body={:.3f}<{:.3f}, '
            'straightness={:.3f}<{:.3f}, max_step={:.3f}>{:.3f}'
        ).format(
            metrics.get('t_stat', 0.0), self.t_min,
            metrics.get('net_body', 0.0), self.min_displacement_bodies,
            metrics.get('straightness', 0.0), self.straightness_min,
            metrics.get('max_step', 0.0), self.max_step_bodies,
        )


__all__ = [
    'MotionConfirmer',
    'REFERENCE_FPS',
    'REFERENCE_WIDTH_PX',
    'scaled_window',
    'scaled_sigma_floor',
    'minimum_confirmed_speed_bodies_per_second',
]
