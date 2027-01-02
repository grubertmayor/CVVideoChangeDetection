"""CUSUM of ranks: does a track stay stranger than the noise of its place for too long (Lang, Zoubir 2015, sections 3 and 4)?

C adds up how far the ranks U lie above the reference value k and never falls below 0; T counts the sights since it was last 0.
An alarm is C above a limit of its own for every T: so rare for independent ranks that it happens once in ``arl`` sights.
"""
import functools

import numpy as np

K = 0.5825                              # mean T of 6 for evenly spread ranks
ZERO = 1e-12


def sequential_ranks(x):
    """The rank of every value among the earlier ones of the same series, divided by n + 1."""
    x = np.asarray(x, float)
    return np.array([(1 + np.count_nonzero(x[:n] < x[n])) / (n + 2) for n in range(len(x))])


def step(c, t, u, k=K):
    """The next (C, T)."""
    c = c + u - k
    return (0., 0) if c <= ZERO else (c, t + 1)


def cusum(ranks, k=K):
    C, T, c, t = np.empty(len(ranks)), np.empty(len(ranks), int), 0., 0
    for i, u in enumerate(ranks):
        C[i], T[i] = c, t = step(c, t, u, k)
    return C, T


def limit_at(t, limits):
    """The limit for a sprint of ``t`` sights; beyond the last length the last one stays."""
    return np.asarray(limits)[np.clip(np.asarray(t) - 1, 0, len(limits) - 1)]


def over(c, t, limits):
    return (np.asarray(t) > 0) & (np.asarray(c) > limit_at(t, limits))


def _chains(k, chains, steps, seed):
    """(C, T) of many independent runs side by side, step by step, once they have settled."""
    rng = np.random.default_rng(seed)
    c, t = np.zeros(chains), np.zeros(chains, int)
    for number in range(steps + 200):
        c += rng.random(chains) - k
        zero = c <= ZERO
        c[zero] = 0
        t = np.where(zero, 0, t + 1)
        if number >= 200:
            yield c, t


@functools.lru_cache(maxsize=None)
def reference_value(mean_sprint, seed=0):
    """k at which T is ``mean_sprint`` on average."""
    low, high = 0.5005, 0.9
    for _ in range(12):
        k = (low + high) / 2
        mean = np.mean([t.mean() for _c, t in _chains(k, 4000, 1000, seed)])
        low, high = (k, high) if mean > mean_sprint else (low, k)
    return (low + high) / 2


@functools.lru_cache(maxsize=None)
def _limits(k, arl, lengths, grid):
    """The density of C after j sights that all stayed above 0, step by step on a grid of 1 / ``grid``."""
    width, out = 1.0 / grid, []
    c = (np.arange(lengths * grid) + .5) * width
    density = (c < 1 - k).astype(float)
    for _ in range(lengths):
        below = np.r_[0, np.cumsum(density) * width]
        wanted = below[-1] * (1 - 1 / arl)
        at = np.searchsorted(below, wanted) - 1
        out.append((at + (wanted - below[at]) / (below[at + 1] - below[at])) * width)
        edges = np.arange(len(below)) * width
        density = np.interp(c + k, edges, below) - np.interp(c + k - 1, edges, below)       # one more evenly spread rank
    return tuple(out)


def limits(k=K, arl=20000, lengths=24, grid=5000):
    """h_1 ... h_lengths: for independent, evenly spread ranks C exceeds h_T once in ``arl`` sights at sprint length T. Computed,
    not drawn: a quantile of 1 in 20 000 is still noisy after 12 million ranks."""
    return np.array(_limits(k, arl, lengths, grid))
