"""What a cell of the picture looks like: a few numbers per cell of 4 x 4 pixels, or of 8 x 8 from a small network."""
from pathlib import Path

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


# -- the first blocks of MobileNetV3-small, ImageNet weights

NETWORK = Path(__file__).resolve().parents[2] / '.bench' / 's22' / 'net' / 'first.onnx'      # features[:4], 24 numbers, stride 8
AXES = NETWORK.with_name('axes.npz')
NETWORK_CELL = 8
MEAN, SPREAD = (123.7, 116.3, 103.5), 58.0


class Axes:
    """The main directions of the points, scaled so that the mean variance is the same as that of the hand-made features."""

    def __init__(self, middle, turn):
        self.middle, self.turn = middle, turn

    @classmethod
    def of(cls, points, count, variance):
        middle = points.mean(0)
        values, vectors = np.linalg.eigh(np.cov((points - middle).T))
        values, vectors = values[::-1][:count], vectors[:, ::-1][:, :count]
        return cls(middle, vectors * np.sqrt(variance / values.mean()))

    def __call__(self, points):
        return (points - self.middle) @ self.turn

    def save(self, path):
        np.savez(path, middle=self.middle, turn=self.turn)

    @classmethod
    def load(cls, path):
        with np.load(path) as kept:
            return cls(kept['middle'].astype(np.float32), kept['turn'].astype(np.float32))


class Network:
    """rows x cols x 12, cells of 8 x 8 pixels."""

    def __init__(self, axes=None):
        self.net = cv2.dnn.readNetFromONNX(str(NETWORK))
        self.axes = axes or Axes.load(AXES)

    def raw(self, picture):
        whole = _whole_cells(picture, NETWORK_CELL)
        self.net.setInput(cv2.dnn.blobFromImage(whole, 1 / SPREAD, whole.shape[1::-1], MEAN, swapRB=True))
        return self.net.forward()[0].transpose(1, 2, 0)

    def __call__(self, picture):
        cells = self.raw(picture)
        return self.axes(cells.reshape(-1, cells.shape[2])).reshape(*cells.shape[:2], -1).astype(np.float32)


# -- the reference of the paper, offline only: ResNet-50 taught without labels (VICReg, MIT licence), stages 1 and 2

RESNET = NETWORK.with_name('resnet.onnx')                                                    # outputs a: 256 numbers, b: 512
RESNET_SIDE = 256


class ResNet:
    """64 x 64 x 24 or 32 x 32 x 24 of the picture stretched to a square, as the paper does it."""

    def __init__(self, stage, axes=None):
        self.net, self.output = cv2.dnn.readNetFromONNX(str(RESNET)), ' ab'[stage]
        self.axes = axes or Axes.load(RESNET.with_name('axes_res{}.npz'.format(stage)))

    def raw(self, picture):
        whole = cv2.resize(picture, (RESNET_SIDE, RESNET_SIDE), interpolation=cv2.INTER_AREA)
        self.net.setInput(cv2.dnn.blobFromImage(whole, 1 / SPREAD, whole.shape[1::-1], MEAN, swapRB=True))
        return self.net.forward(self.output)[0].transpose(1, 2, 0)

    def __call__(self, picture):
        cells = self.raw(picture)
        return self.axes(cells.reshape(-1, cells.shape[2])).reshape(*cells.shape[:2], -1).astype(np.float32)
