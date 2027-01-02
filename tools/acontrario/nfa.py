"""How many regions this strange chance alone would give in one picture (Bou et al. 2025, eq. 19-22), and the score made of it.

NFA(R) = X^2 Y^2 (alpha beta^n / n) (prod p)^(1/c_f) for a region of n cells on a grid of X x Y. With the score x(R) below,
NFA < 1 is the same as x > c_f: «by how much the region beats chance», and c_f is only a cut on it. X, Y and n have to be
counted in the same cells.
"""
import numpy as np

ALPHA, BETA = 0.317, 4.06                  # number of connected shapes of n cells: about ALPHA * BETA^n / n
SIGHTS, NEEDED = 5, 3                      # a track passes with NEEDED of its last SIGHTS above c_f


def log_tests(n, x_cells, y_cells):
    """ln of the number of regions of ``n`` cells."""
    return 2 * np.log(x_cells * y_cells) + np.log(ALPHA) + n * np.log(BETA) - np.log(n)


def log_nfa(logp_cells, x_cells, y_cells, c_f):
    return log_tests(len(logp_cells), x_cells, y_cells) + np.sum(logp_cells) / c_f


def score(logp_cells, x_cells, y_cells):
    return -np.sum(logp_cells) / log_tests(len(logp_cells), x_cells, y_cells)


def tail(evidence, n):
    """-ln of the chance that n usual cells give a product as small as ``evidence`` = -sum of ln p (Chernoff's bound, so never rarer
    than it is). The product itself is no chance: it is small for every large blob."""
    per_cell = np.maximum(np.asarray(evidence) / n, 1.0)
    return n * (per_cell - 1 - np.log(per_cell))


def scores(logp_cells, sizes, x_cells, y_cells):
    """The score of many regions: their cells one after another, ``sizes`` cells each."""
    sizes = np.asarray(sizes, int)
    if not len(sizes):
        return np.zeros(0)
    return -np.add.reduceat(logp_cells, np.r_[0, np.cumsum(sizes)[:-1]]) / log_tests(sizes, x_cells, y_cells)


def passes(track_scores, c_f):
    """A contrario lets the track through: enough of its last sights are above ``c_f``."""
    return sum(x > c_f for x in track_scores[-SIGHTS:]) >= NEEDED
