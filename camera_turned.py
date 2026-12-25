"""Has the camera been turned? (S15 D4) Then the picture of the empty scene is of another place and everything is «new».

Told by structure, not by brightness: the picture is cut into 8 x 6 cells and every cell with texture is correlated with
the same cell of the empty scene. The camera was turned when, for a whole second,

* most textured cells no longer fit, in all four quarters of the picture, and hardly any fits really well: beside an
  object close to the lens a part of the old scene is still there;
* the new picture has structure of its own: a hand or a coat in front of the lens is blurred and plain;
* the new picture stands still: the cells fit those of half a second ago. Somebody who walks past the lens does not.

Measured on the user's camera: turned 0.74-0.80 of the cells lost, a hand or a person before it at most 0.21. A small turn
(below about a tenth of the picture) is not recognised. In doubt nothing happens: learning anew makes the detector blind for the length of the warm-up.
"""

import cv2
import numpy as np

SIZE, CELLS = (160, 120), (8, 6)
EVERY_S, HELD_S, BACK_S = 0.25, 1.0, 0.5
TEXTURE = 5.0                                    # deviation of the gray levels in a cell that can be compared
FITS, SAME_PLACE = 0.45, 0.8                     # correlation of a cell: by chance, certainly the same
LOST_SHARE, LOST_IN_QUARTER, SAME_SHARE, STILL_SHARE = 0.6, 0.4, 0.1, 0.8
MIN_CELLS, MIN_QUARTER_CELLS = 10, 1
OWN_STRUCTURE = 0.5                              # textured cells now / in the scene


def _cells(picture):
    """(cells, pixels) gray, without the mean of each cell; the deviation of each cell."""
    gray = cv2.cvtColor(cv2.resize(picture, SIZE, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    across, down = SIZE[0] // CELLS[0], SIZE[1] // CELLS[1]
    cells = gray.reshape(CELLS[1], down, CELLS[0], across).transpose(0, 2, 1, 3).reshape(CELLS[0] * CELLS[1], -1)
    cells = cells - cells.mean(axis=1, keepdims=True)
    return cells, np.sqrt((cells * cells).mean(axis=1))


def _fit(a, b):
    """Correlation of every cell."""
    return (a[0] * b[0]).mean(axis=1) / np.maximum(a[1] * b[1], 1e-3)


_QUARTER = np.array([(y >= CELLS[1] // 2) * 2 + (x >= CELLS[0] // 2) for y in range(CELLS[1]) for x in range(CELLS[0])])


class CameraTurned:
    """``look`` on every frame says once that the camera was turned."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._looked_at = self._since = None
        self._earlier = []                       # (time, cells) of the last looks

    def look(self, frame, scene, now):
        if self._looked_at is not None and 0 <= now - self._looked_at < EVERY_S - 1e-3:
            return False
        if self._looked_at is not None and not 0 <= now - self._looked_at <= 3 * EVERY_S:       # a gap: another moment
            self.reset()
        self._looked_at = now
        cells = _cells(frame)
        earlier = next((old for at, old in reversed(self._earlier) if now - at >= BACK_S - 1e-3), None)
        self._earlier = [(at, old) for at, old in self._earlier if now - at < 2 * BACK_S] + [(now, cells)]
        if not self._another_place(cells, _cells(scene)):
            self._since = None
            return False
        if earlier is None:
            return False
        if not self._stands_still(cells, earlier):
            self._since = None
            return False
        if self._since is None:
            self._since = now
        if now - self._since < HELD_S - 1e-3:
            return False
        self.reset()
        return True

    @staticmethod
    def _another_place(cells, scene):
        known = scene[1] > TEXTURE
        if known.sum() < MIN_CELLS or np.bincount(_QUARTER[known], minlength=4).min() < MIN_QUARTER_CELLS:
            return False
        if (cells[1] > TEXTURE).sum() < OWN_STRUCTURE * known.sum():
            return False
        fit = _fit(cells, scene)
        shares = [(fit[known & (_QUARTER == quarter)] < FITS).mean() for quarter in range(4)]
        return ((fit[known] < FITS).mean() >= LOST_SHARE and min(shares) >= LOST_IN_QUARTER
                and (fit[known] > SAME_PLACE).mean() <= SAME_SHARE)

    @staticmethod
    def _stands_still(cells, earlier):
        textured = cells[1] > TEXTURE
        return (_fit(cells, earlier)[textured] >= FITS).mean() >= STILL_SHARE
