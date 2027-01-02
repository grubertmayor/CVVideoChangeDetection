"""What a cell of the picture looks like: a few numbers per cell of 4 x 4 pixels."""
import cv2
import numpy as np

CELL = 4


def _whole_cells(picture, cell=CELL):
    """The picture with its last row and column repeated until the sides are multiples of the cell."""
    down, right = -picture.shape[0] % cell, -picture.shape[1] % cell
    return cv2.copyMakeBorder(picture, 0, down, 0, right, cv2.BORDER_REPLICATE) if down or right else picture


def _means(channels, cell):
    return cv2.resize(channels, (channels.shape[1] // cell, channels.shape[0] // cell), interpolation=cv2.INTER_AREA)


def hand_made(picture, cell=CELL):
    """rows x cols x 6: L, 2a, 2b (8-bit Lab), 6 sqrt of the mean |gx| and |gy|, 6 sqrt of the spread of L."""
    lab = cv2.cvtColor(_whole_cells(picture, cell), cv2.COLOR_BGR2LAB).astype(np.float32)
    light = lab[..., 0]
    gx, gy = cv2.Sobel(light, cv2.CV_32F, 1, 0, ksize=1), cv2.Sobel(light, cv2.CV_32F, 0, 1, ksize=1)
    means = _means(np.dstack([lab, light * light]), cell)
    slopes = _means(np.dstack([np.abs(gx), np.abs(gy)]), cell)
    spread = np.sqrt(np.maximum(means[..., 3] - means[..., 0] ** 2, 0))
    return np.dstack([means[..., 0], 2 * means[..., 1], 2 * means[..., 2], 6 * np.sqrt(slopes), 6 * np.sqrt(spread)])
