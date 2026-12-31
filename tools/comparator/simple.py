"""The bar the network has to beat: simple comparison of the two pictures, no network.

A module of measure.py: ``python -m tools.comparator.measure bar``.
"""
import numpy as np

from tools.comparator import pictures as p
from tools.comparator import videos


def features(table):
    """Mean |now - empty| under the mask, the correlations under the mask and in the box, how much of the box is mask."""
    box = table['box']
    area = np.maximum((box[:, 2] - box[:, 0]) * (box[:, 3] - box[:, 1]), 1)
    return np.stack([np.log1p(table['difference']), table['correlation'], table['correlation_box'], table['mask_px'] / area], 1)


def fit(x, y, weight, steps=60, ridge=1e-2):
    """Logistic regression by Newton steps: (mean, spread, weights)."""
    mean, scale = x.mean(0), x.std(0) + 1e-9
    a = np.c_[(x - mean) / scale, np.ones(len(x))]
    w = np.zeros(a.shape[1])
    for _ in range(steps):
        guess = 1 / (1 + np.exp(-a @ w))
        slope = a.T @ (weight * (guess - y)) + ridge * w
        bend = (a * (weight * guess * (1 - guess))[:, None]).T @ a + ridge * np.eye(len(w))
        step = np.linalg.solve(bend, slope)
        w -= step
        if np.abs(step).max() < 1e-8:
            break
    return mean, scale, w


def balanced(table, picks):
    """Every video counts the same within an answer, both answers count the same."""
    weight = np.zeros(len(picks))
    for answer in (0, 1):
        names, place, count = np.unique(table['video'][picks][table['answer'][picks] == answer], return_inverse=True, return_counts=True)
        weight[table['answer'][picks] == answer] = 1.0 / count[place] / len(names)
    return weight * len(picks) / weight.sum()


def scores(table, split=0):
    x, fold, out = features(table), videos.fold_of(split), np.zeros(len(table['answer']))
    own = np.array([fold[v] for v in table['video']])
    for number in range(videos.FOLDS):
        picks = np.flatnonzero((own != number) & (table['answer'] != p.DOUBT))
        mean, scale, w = fit(x[picks], table['answer'][picks], balanced(table, picks))
        out[own == number] = np.c_[(x[own == number] - mean) / scale, np.ones((own == number).sum())] @ w
    return {'difference': x[:, 0], 'correlation': -x[:, 1], 'logistic': out}
