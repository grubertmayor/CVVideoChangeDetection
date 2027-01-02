"""The background of every cell, learned beside the detection: one dictionary of Gaussians for the whole picture, own weights
for every cell (Bou et al. 2025, section 4.1, made live).

Start: k-means and a few steps of EM on the first frames. Then stepwise EM: every ``per_step`` learned frames the dictionary
moves a little towards what they showed. The weights of a cell come from counts that are averaged over its neighbours, drawn
to the weights of the whole picture (a new cell works at once) and slowly forgotten.
"""
import copy
from dataclasses import dataclass

import cv2
import numpy as np

from tools.acontrario.mixture import Gaussians


@dataclass(frozen=True)
class Options:
    components: int = 48
    per_step: int = 8                 # learned frames for one step of the dictionary
    decay: float = 0.6                # step t weighs (t + 2) ** -decay ...
    slowest: float = 0.01             # ... and never less than this
    widen: float = 1.0                # added to every variance, in units of the scaled features
    around: int = 9                   # the counts of a cell are averaged over around x around cells
    pull: float = 20.0                # so many frames' worth of the weights of the whole picture
    half_life_s: float = 900.0
    seed: int = 0


class Learner:
    def __init__(self, rows, cols, options=Options()):
        self.rows, self.cols, self.options = rows, cols, options
        self.gaussians, self.weights, self.counts = None, None, None
        self.steps = 0                                     # of the dictionary since the start
        self._sums, self._waiting, self._local = None, None, None

    # -- the dictionary

    def _share(self, points):
        """Which Gaussian explains each point: n x K, by the weights of the whole picture."""
        far = np.log(np.maximum(self.weights, 1e-12)) - .5 * (self.gaussians.distances(points) + self.gaussians.const)
        far -= far.max(1, keepdims=True)
        np.exp(far, out=far)
        far /= far.sum(1, keepdims=True)
        return far

    @staticmethod
    def _statistics(points, share):
        pairs = points[:, :, None] * points[:, None, :]
        return [share.sum(0), share.T @ points, (share.T @ pairs.reshape(len(points), -1)).reshape(share.shape[1], *pairs.shape[1:])]

    def _rebuild(self, sums):
        """Gaussians and weights out of the statistics; one that explains nothing keeps its place."""
        mass = sums[0]
        alive = mass > 1e-9 * mass.sum()
        safe = np.where(alive, mass, 1)
        mu = sums[1] / safe[:, None]
        cov = sums[2] / safe[:, None, None] - mu[:, :, None] * mu[:, None, :]
        if self.gaussians is not None and not alive.all():
            mu[~alive], cov[~alive] = self.gaussians.mu[~alive], self.gaussians.cov[~alive] - self.options.widen * np.eye(mu.shape[1])
        cov = (cov + cov.transpose(0, 2, 1)) / 2 + self.options.widen * np.eye(mu.shape[1])
        self.gaussians, self.weights = Gaussians(mu, cov), mass / mass.sum()

    def start(self, frames, left_out=None, steps=6):
        """``frames``: rows x cols x d each; ``left_out``: a mask per frame, or None."""
        masks = left_out or [None] * len(frames)
        points = np.concatenate([self._points(frame, mask)[0] for frame, mask in zip(frames, masks)])
        rng = np.random.default_rng(self.options.seed)
        some = points[rng.permutation(len(points))[:20000]]
        cv2.setRNGSeed(self.options.seed + 1)
        _, labels, _ = cv2.kmeans(some.astype(np.float32), self.options.components, None,
                                  (cv2.TERM_CRITERIA_COUNT, 15, 0), 1, cv2.KMEANS_PP_CENTERS)
        self._rebuild(self._statistics(some, np.eye(self.options.components)[labels.ravel()]))
        for _ in range(steps):
            sums = self._statistics(points, self._share(points))
            self._rebuild(sums)
        self._sums = [each / len(points) for each in sums]
        self.counts = np.zeros((self.rows, self.cols, self.options.components), np.float32)
        for frame, mask in zip(frames, masks):
            self._count(*self._points(frame, mask))
        self.steps, self._waiting, self._local = 0, None, None

    def _points(self, frame, left_out):
        flat = np.asarray(frame, float).reshape(-1, frame.shape[-1])
        kept = np.arange(len(flat)) if left_out is None else np.flatnonzero(~np.asarray(left_out).ravel())
        return flat[kept], kept

    def _count(self, points, kept):
        share = self._share(points)
        self.counts.reshape(-1, share.shape[1])[kept] += share
        return share

    def learn(self, frame, seconds, left_out=None):
        """One more frame, ``seconds`` after the last one; the cells of ``left_out`` are not looked at. True when the dictionary
        has moved: everything scored before was measured with another ruler."""
        points, kept = self._points(frame, left_out)
        self.counts *= 0.5 ** (seconds / self.options.half_life_s)
        share = self._count(points, kept)
        sums = self._statistics(points, share)
        number, waiting = self._waiting or (0, [0, 0, 0])
        self._waiting, self._local = (number + 1, [a + b for a, b in zip(waiting, sums)]), None
        if self._waiting[0] < self.options.per_step:
            return False
        sums, self._waiting = self._waiting[1], None
        if not sums[0].sum():
            return False                                   # every cell was left out
        self.steps += 1
        rate = max((self.steps + 2) ** -self.options.decay, self.options.slowest)
        self._sums = [(1 - rate) * old + rate * new / sums[0].sum() for old, new in zip(self._sums, sums)]
        self._rebuild(self._sums)
        return True

    # -- the cells

    def log_weights(self, cells):
        """ln of the weights at ``cells``, n x 2 (row, column)."""
        if self._local is None:
            size = (self.options.around,) * 2
            near = cv2.blur(self.counts, size, borderType=cv2.BORDER_REFLECT_101) if self.options.around > 1 else self.counts
            mixed = near + self.options.pull * self.weights.astype(np.float32)
            self._local = np.log(np.maximum(mixed / mixed.sum(2, keepdims=True), 1e-12)).astype(float)
        cells = np.asarray(cells)
        return self._local[cells[:, 0], cells[:, 1]]

    def log_pvalue(self, points, cells):
        return self.gaussians.log_pvalue(points, self.log_weights(cells))

    def frozen(self):
        """A copy that stays as it is now."""
        out = copy.copy(self)
        out.counts = self.counts.copy()
        return out
