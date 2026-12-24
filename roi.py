"""Pure ROI ignore-zone state and mask building (no Qt dependency)."""

import json

import numpy as np


Rect = tuple


def _clamp(value, low, high):
    return max(low, min(high, value))


def normalize_rect(rect):
    """Clamp a rectangle to 0..1 and order its corners."""
    x1, y1, x2, y2 = (float(value) for value in rect)
    x1 = _clamp(x1, 0.0, 1.0)
    x2 = _clamp(x2, 0.0, 1.0)
    y1 = _clamp(y1, 0.0, 1.0)
    y2 = _clamp(y2, 0.0, 1.0)
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def normalize_rects(rects):
    return [normalize_rect(rect) for rect in (rects or ())]


class RoiState:
    """Working/applied ignore zones in normalized display-image coordinates."""

    def __init__(self, working=None, committed=None):
        self.working = normalize_rects(working)
        self.committed = normalize_rects(committed)

    @property
    def dirty(self):
        return self.working != self.committed

    def add(self, rect):
        normalized = normalize_rect(rect)
        self.working.append(normalized)
        return normalized

    def index_at(self, point):
        """Return the topmost working rectangle containing ``point``, or -1."""
        x, y = (float(value) for value in point)
        for index in range(len(self.working) - 1, -1, -1):
            x1, y1, x2, y2 = self.working[index]
            if x1 <= x <= x2 and y1 <= y <= y2:
                return index
        return -1

    def remove_at(self, point):
        """Remove and return the topmost working rectangle under ``point``."""
        index = self.index_at(point)
        if index < 0:
            return None
        return self.working.pop(index)

    def apply(self):
        """Copy working into committed. Return True when anything changed."""
        if not self.dirty:
            return False
        self.committed = list(self.working)
        return True

    def replace(self, rects):
        """Other applied zones (the detector moved to another camera), nothing pending."""
        self.committed = normalize_rects(rects)
        self.working = list(self.committed)

    def clear(self):
        self.working = []
        self.committed = []

    def to_dict(self):
        return {
            'working': [list(rect) for rect in self.working],
            'committed': [list(rect) for rect in self.committed],
        }

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(
            working=data.get('working') or [],
            committed=data.get('committed') or [],
        )

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_json(cls, text):
        return cls.from_dict(json.loads(text))

    @classmethod
    def from_legacy_pixels(cls, regions, width, height):
        """Migrate old pixel rectangles; current builds never persisted them."""
        if width <= 0 or height <= 0:
            return cls()
        rects = [
            (
                float(x1) / width,
                float(y1) / height,
                float(x2) / width,
                float(y2) / height,
            )
            for x1, y1, x2, y2 in (regions or ())
        ]
        state = cls(committed=rects)
        state.working = list(state.committed)
        return state


def build_roi_mask(rects, width, height):
    """Build one uint8 mask at processing resolution from normalized zones."""
    width = int(width)
    height = int(height)
    mask = np.zeros((height, width), dtype=np.uint8)
    if width <= 0 or height <= 0:
        return mask
    for x1, y1, x2, y2 in normalize_rects(rects):
        left = _clamp(int(round(x1 * width)), 0, width)
        right = _clamp(int(round(x2 * width)), 0, width)
        top = _clamp(int(round(y1 * height)), 0, height)
        bottom = _clamp(int(round(y2 * height)), 0, height)
        if right > left and bottom > top:
            mask[top:bottom, left:right] = 255
    return mask


class RoiMaskCache:
    """Cache one binary mask; rebuild only for new zones or a new size."""

    def __init__(self):
        self._key = None
        self._mask = None
        self.rebuild_count = 0

    @staticmethod
    def _key_for(rects, width, height):
        return (
            tuple(tuple(rect) for rect in normalize_rects(rects)),
            int(width),
            int(height),
        )

    def get(self, rects, width, height):
        key = self._key_for(rects, width, height)
        if key != self._key:
            self._mask = build_roi_mask(rects, width, height)
            self._key = key
            self.rebuild_count += 1
        return self._mask

    def reset(self):
        self._key = None
        self._mask = None


def apply_roi_mask(frame, foreground_mask, rects, cache=None):
    """Mask input pixels and foreground together using one cached ROI mask."""
    height, width = frame.shape[:2]
    mask = (
        cache.get(rects, width, height)
        if cache is not None
        else build_roi_mask(rects, width, height)
    )
    if np.any(mask):
        frame[mask != 0] = 0
        if (
            foreground_mask is not None
            and foreground_mask.shape[:2] == mask.shape
        ):
            foreground_mask[mask != 0] = 0
    return frame, foreground_mask, mask
