"""Shared by the tracker tests: a proof of motion that only counts observations, and raw track states by hand."""

from unittest.mock import patch

from motion_confirmer import MotionConfirmer, velocity


class ByHits(MotionConfirmer):
    """Confirms a track after ``min_hits`` observations: tests of association and of ids need no real motion."""

    @property
    def required_observations(self):
        return max(2, self.min_hits)

    def _decide(self, boxes, times, small=False, way=1.0):
        seen = [box for box in boxes if box is not None]
        if len(seen) < self.required_observations:
            return self.refuse()
        return dict(self.refuse('motion'), confirmed=True, points=len(seen))


def by_hits():
    """Context: every tracker and processor made inside confirms by hits."""
    return patch.multiple(MotionConfirmer, _decide=ByHits._decide, required_observations=ByHits.required_observations)


class Raw:
    """One raw track, as both trackers report it."""

    def __init__(self, number, keep_s=2.1):
        self.number, self.keep_s = number, keep_s
        self.times, self.boxes = [], []

    def state(self, now, box, confirmed=False, reason='motion'):
        """``box`` None: the track coasts."""
        if box is not None:
            self.times.append(now)
            self.boxes.append(tuple(float(v) for v in box))
        return {'id': self.number, 'box': self.boxes[-1], 'times': list(self.times), 'boxes': list(self.boxes),
                'velocity': velocity(self.times, self.boxes) if self.times else (0.0, 0.0), 'confirmed': confirmed,
                'coasting': box is None, 'metrics': {'reason': reason, 'confirmed': confirmed}}
