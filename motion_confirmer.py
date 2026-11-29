"""Tracker-independent motion confirmation used by both trackers.

Confirmation is deliberately geometric: a track is confirmed only after its
observation history shows real movement relative to the *object* size, not a
fraction of the frame diagonal.  The same instance is used by SimpleTracker
and by the OC-SORT wrapper, so both trackers share one set of rules.

Size change never counts as motion by itself.  It can only confirm a track
when the bounding box grows monotonically with low variance while its centre
stays almost fixed (an object approaching the camera).  Random size noise and
a box shrinking in place are therefore always rejected.
"""

DEFAULT_MIN_HITS = 3
DEFAULT_WINDOW = 6
DEFAULT_MIN_DISPLACEMENT_BODIES = 0.4
DEFAULT_PATH_EFFICIENCY = 0.6
DEFAULT_DIRECTION_CONSISTENCY = 0.3
DEFAULT_MIN_SIZE_GROWTH = 1.5
DEFAULT_SIZE_GROWTH_CV = 0.8
DEFAULT_STILLNESS_BODIES = 0.2
DEFAULT_GATING_FACTOR = 2.0
EDGE_MARGIN_PX = 5


class MotionConfirmer:
    """Decide whether a track's recent box history proves motion.

    ``boxes`` passed to :meth:`is_confirmed` must be aligned by frame: use
    ``None`` for frames where the object was not observed.  Histories shorter
    than ``window`` are never confirmed.
    """

    def __init__(
        self,
        min_hits=DEFAULT_MIN_HITS,
        window=DEFAULT_WINDOW,
        min_displacement_bodies=DEFAULT_MIN_DISPLACEMENT_BODIES,
        path_efficiency=DEFAULT_PATH_EFFICIENCY,
        direction_consistency=DEFAULT_DIRECTION_CONSISTENCY,
        min_size_growth=DEFAULT_MIN_SIZE_GROWTH,
        size_growth_cv=DEFAULT_SIZE_GROWTH_CV,
        stillness_bodies=DEFAULT_STILLNESS_BODIES,
        gating_factor=DEFAULT_GATING_FACTOR,
        frame_size=None,
    ):
        self.min_hits = max(1, int(min_hits))
        self.window = max(self.min_hits, int(window))
        self.min_displacement_bodies = max(0.0, float(min_displacement_bodies))
        self.path_efficiency = max(0.0, float(path_efficiency))
        self.direction_consistency = float(direction_consistency)
        self.min_size_growth = max(1.0, float(min_size_growth))
        self.size_growth_cv = max(0.0, float(size_growth_cv))
        self.stillness_bodies = max(0.0, float(stillness_bodies))
        self.gating_factor = max(1.0, float(gating_factor))
        self.frame_size = None if frame_size is None else tuple(frame_size)

    def configure(self, **values):
        """Update individual thresholds in place; ``None`` means unchanged."""
        for name in (
            'min_hits', 'window', 'min_displacement_bodies', 'path_efficiency',
            'direction_consistency', 'min_size_growth', 'size_growth_cv',
            'stillness_bodies', 'gating_factor', 'frame_size',
        ):
            if values.get(name) is not None:
                setattr(self, name, values[name])
        self.min_hits = max(1, int(self.min_hits))
        self.window = max(self.min_hits, int(self.window))
        self.min_displacement_bodies = max(0.0, float(self.min_displacement_bodies))
        self.path_efficiency = max(0.0, float(self.path_efficiency))
        self.direction_consistency = float(self.direction_consistency)
        self.min_size_growth = max(1.0, float(self.min_size_growth))
        self.size_growth_cv = max(0.0, float(self.size_growth_cv))
        self.stillness_bodies = max(0.0, float(self.stillness_bodies))
        self.gating_factor = max(1.0, float(self.gating_factor))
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

    def _touches_edge(self, box):
        if not self.frame_size:
            return False
        width, height = self.frame_size
        margin = EDGE_MARGIN_PX
        return (
            float(box[0]) <= margin
            or float(box[1]) <= margin
            or float(box[2]) >= width - margin
            or float(box[3]) >= height - margin
        )

    @staticmethod
    def _path_stats(centers):
        """Return (path length, weakest consecutive direction alignment)."""
        path_length = 0.0
        vectors = []
        for first, second in zip(centers, centers[1:]):
            vector = (second[0] - first[0], second[1] - first[1])
            length = (vector[0] ** 2 + vector[1] ** 2) ** 0.5
            path_length += length
            if length > 0.0:
                vectors.append((vector[0] / length, vector[1] / length))
        if len(vectors) < 2:
            return path_length, 1.0
        alignment = min(
            max(-1.0, min(1.0, first[0] * second[0] + first[1] * second[1]))
            for first, second in zip(vectors, vectors[1:])
        )
        return path_length, alignment

    def _monotonic_growth(self, areas):
        """Return (ratio, relative variance) for strictly growing areas."""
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

    def is_confirmed(self, boxes):
        """Return True when the aligned box history proves real motion."""
        window = list(boxes)[-self.window:]
        if len(window) < self.window:
            return False
        valid = [box for box in window if box is not None]
        if len(valid) < self.min_hits:
            return False

        centers = [self.center(box) for box in valid]
        sizes = [self.body_size(box) for box in valid]
        mean_size = sum(sizes) / len(sizes)
        if mean_size <= 0.0:
            return False
        net = self.distance(centers[0], centers[-1])

        threshold = self.min_displacement_bodies * mean_size
        last_box = next((box for box in reversed(window) if box is not None), None)
        if last_box is not None and self._touches_edge(last_box):
            threshold /= self.gating_factor

        path_length, alignment = self._path_stats(centers)
        if (
            self.path_efficiency > 0.0
            and path_length > 0.0
            and net / path_length < self.path_efficiency
        ):
            return False
        if (
            self.direction_consistency > 0.0
            and alignment < self.direction_consistency
        ):
            return False
        if net >= threshold:
            return True

        # Growth-only confirmation: an approaching object keeps its centre
        # nearly fixed while its area grows monotonically and smoothly.
        ratio, growth_cv = self._monotonic_growth(
            [self.area(box) for box in valid]
        )
        if ratio < self.min_size_growth or growth_cv > self.size_growth_cv:
            return False
        return net <= self.stillness_bodies * mean_size


__all__ = ['MotionConfirmer']
