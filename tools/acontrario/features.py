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
FINE = NETWORK.with_name('fine.onnx')                       # features[:2], 16 numbers, stride 4
LIGHT_AXES = NETWORK.with_name('axes_light.npz')         # of the same network, hardly moved by another light
NETWORK_CELL = 8
MEAN, SPREAD = (123.7, 116.3, 103.5), 58.0


class Axes:
    """The main directions of the points, scaled so that the mean variance is the same as that of the hand-made features."""

    def __init__(self, middle, turn):
        self.middle, self.turn = middle, turn

    @classmethod
    def of(cls, points, count, variance, light=None, least=.02):
        """``light``: how the points move when only the light changes. Measured in units of that, its directions are small; ``least``:
        this share of its mean variance is added to every direction."""
        middle = points.mean(0)
        white = np.eye(points.shape[1])
        if light is not None:
            moved = light.T @ light / len(light)
            values, vectors = np.linalg.eigh(moved + least * np.trace(moved) / len(moved) * np.eye(len(moved)))
            white = vectors / np.sqrt(values) @ vectors.T
        values, vectors = np.linalg.eigh(np.cov(((points - middle) @ white).T))
        values, vectors = values[::-1][:count], vectors[:, ::-1][:, :count]
        return cls(middle, white @ vectors * np.sqrt(variance / values.mean()))

    def __call__(self, points):
        return (points - self.middle) @ self.turn

    def save(self, path):
        np.savez(path, middle=self.middle, turn=self.turn)

    @classmethod
    def load(cls, path):
        with np.load(path) as kept:
            return cls(kept['middle'].astype(np.float32), kept['turn'].astype(np.float32))


def other_light(picture, rng, strongest=.5):
    """The same picture in another light: soft shade and brighter patches, at most ``1 / strongest`` times brighter and ``strongest`` times
    as dark."""
    coarse = rng.uniform(-1, 1, (int(rng.integers(2, 7)), int(rng.integers(2, 9)))).astype(np.float32)
    field = np.clip(cv2.resize(coarse, picture.shape[1::-1], interpolation=cv2.INTER_CUBIC), -1, 1)
    return np.clip(picture * np.exp(-np.log(strongest) * field)[..., None], 0, 255).astype(np.uint8)


class Network:
    """rows x cols x 12, cells of 8 x 8 pixels; ``cell`` = 4: an earlier stage, 16 numbers."""

    def __init__(self, axes=None, cell=NETWORK_CELL):
        self.net, self.cell = cv2.dnn.readNetFromONNX(str(NETWORK if cell == NETWORK_CELL else FINE)), cell
        self.axes = axes or Axes.load(AXES)

    def raw(self, picture):
        whole = _whole_cells(picture, self.cell)
        self.net.setInput(cv2.dnn.blobFromImage(whole, 1 / SPREAD, whole.shape[1::-1], MEAN, swapRB=True))
        return self.net.forward()[0].transpose(1, 2, 0)

    def __call__(self, picture):
        cells = self.raw(picture)
        return self.axes(cells.reshape(-1, cells.shape[2])).reshape(*cells.shape[:2], -1).astype(np.float32)


def _listed(cells):
    return cells.reshape(-1, cells.shape[2])


def light_axes(pictures, variance, count=12, least=.1, seed=0, cell=NETWORK_CELL):
    """Axes of the network's numbers that answer to the scene and hardly to its light, out of pictures in their own and in drawn light."""
    net, rng, points, moved = Network(axes=lambda numbers: numbers, cell=cell), np.random.default_rng(seed), [], []
    for picture in pictures:
        points.append(_listed(net.raw(picture)).astype(float))
        moved += [_listed(net.raw(other_light(picture, rng))) - points[-1] for _ in range(2)]
    return Axes.of(np.concatenate(points), count, variance, np.concatenate(moved), least)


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
