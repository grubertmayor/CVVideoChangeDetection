"""Somebody switched the light on or off (S16 L): most of the picture is brighter or of another colour than half a second
ago, but the things in it are the same.

``ExposureGuard`` needs two thirds of the picture to jump the same way; a lamp changes it unevenly (measured in the user's
room: the lower part +39...56 %, the middle +-10 %, an overexposed white wall not at all). Here the picture is cut into
8 x 6 cells and compared with the one of 0.45 s ago: at least half of the cells must have another brightness or colour, and
three quarters of the changed cells with something in them must still show the same (correlation above 0.6). Measured: the
light changed 83-100 % of the cells and kept 85-100 % of them; a hand or a person, also a close one, changed at most 27 %
that stayed the same.
"""

import cv2
import numpy as np

SIZE, CELLS_X, CELLS_Y = (160, 120), 8, 6
LOOK_BACK_S = 0.45
CHANGED = 0.07                       # log of the ratio of the mean levels of a cell, the largest of the three colours
TEXTURE = 2.5                        # deviation of the gray levels in a cell that can be compared
SAME = 0.6                           # correlation of a cell
CHANGED_SHARE, SAME_SHARE, MIN_JUDGED = 0.5, 0.75, 6
OUTSIDE = 0.5                        # a cell counts when at least half of it lies outside the ignore zones


def _cells(picture):
    h, w = picture.shape[0] // CELLS_Y, picture.shape[1] // CELLS_X
    return picture.reshape(CELLS_Y, h, CELLS_X, w).transpose(0, 2, 1, 3).reshape(CELLS_X * CELLS_Y, -1)


class _Look:
    """One picture: the colours of every cell and what is in it."""

    def __init__(self, frame):
        small = cv2.GaussianBlur(cv2.resize(frame, SIZE, interpolation=cv2.INTER_AREA), (3, 3), 0)
        means = cv2.resize(small.astype(np.float32), (CELLS_X, CELLS_Y), interpolation=cv2.INTER_AREA)
        self.levels = np.log(means.reshape(-1, 3) + 6.0)
        gray = _cells(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32))
        self.things = gray - gray.mean(axis=1, keepdims=True)
        self.texture = np.sqrt((self.things * self.things).mean(axis=1))


class LightSwitched:
    """``look`` on every frame says once that the light was switched."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._seen = []                  # (time, _Look), at most LOOK_BACK_S old

    def look(self, frame, now, ignored=None):
        """``ignored``: a mask of 160 x 120, not 0 inside the ignore zones."""
        here = _Look(frame)
        self._seen = [(at, old) for at, old in self._seen if 0 <= now - at <= LOOK_BACK_S] + [(now, here)]
        if len(self._seen) < 3:
            return False
        old = self._seen[0][1]
        counts = np.ones(CELLS_X * CELLS_Y, bool)
        if ignored is not None:
            counts = (_cells(ignored) == 0).mean(axis=1) >= OUTSIDE
        changed = counts & (np.abs(here.levels - old.levels).max(axis=1) > CHANGED)
        if changed.sum() < max(1.0, CHANGED_SHARE * counts.sum()):
            return False
        judged = changed & (np.minimum(here.texture, old.texture) > TEXTURE)
        if judged.sum() < MIN_JUDGED:
            return False
        fits = (here.things[judged] * old.things[judged]).mean(axis=1) / (here.texture[judged] * old.texture[judged])
        if (fits > SAME).mean() < SAME_SHARE:
            return False
        self.reset()
        return True
