"""What alerts, out of the recorded scores: every row of the table decides on the same sights.

A: seen 3 times. A15: 15 times. B: A and a contrario. C: A and CUSUM. D: both. E: both, or CUSUM far above its limit. F: E and our
proof of motion. While there is no model yet every row is A; while hardly any noise is known, D and E are a contrario alone and C is A.
"""
from dataclasses import dataclass

import numpy as np

from tools.acontrario import nfa, rank_cusum
from tools.acontrario.scene import LEVELS, SceneOptions, limit, went_through

SEEN = 3
ROWS = ('A', 'A15', 'B', 'C', 'D', 'E')


@dataclass(frozen=True)
class Rule:
    factor: float = 5.0                  # c_f = factor x median of the noise ...
    level: float = 0.5                   # ... or another quantile of it, one of scene.LEVELS
    soft: float = 2.0                    # E: C above soft x its limit needs no a contrario
    k: float = rank_cusum.K
    arl: int = 20000
    lengths: int = 24
    quantile: float = 0.8                # of the largest C / h per noise track ...
    ratio: float = 1.0                   # ... times this raises all limits of the scene
    least: int = 20                      # noise sights before CUSUM counts
    least_tracks: int = 20               # noise tracks before the limits are raised
    wait_s: float = 5.0
    history_s: float = 900.0
    scene: SceneOptions = SceneOptions()

    def of_noise(self, quantiles):
        return quantiles[:, LEVELS.index(self.level)]


class Order:
    """The sights sorted by track, each track one after another."""

    def __init__(self, sights):
        self.by_track = np.argsort(sights.track, kind='stable')
        self.track = sights.track[self.by_track]
        self.frame = sights.frame[self.by_track]
        self.first = np.flatnonzero(np.r_[True, self.track[1:] != self.track[:-1]]) if len(self.track) else np.zeros(0, int)
        sizes = np.diff(np.r_[self.first, len(self.track)])
        self.place = np.arange(len(self.track)) - np.repeat(self.first, sizes)          # 0 for the first sight of a track

    def recent(self, flags, span):
        """How many of the last ``span`` sights of the track, this one included, have the flag."""
        total = np.r_[0, np.cumsum(flags)]
        here = np.arange(len(flags))
        return total[here + 1] - total[here + 1 - np.minimum(self.place + 1, span)]

    def first_true(self, flags):
        """{track: frame of its first sight with the flag}"""
        at = np.flatnonzero(flags)
        numbers, first = np.unique(self.track[at], return_index=True)
        return dict(zip(numbers.tolist(), self.frame[at[first]].tolist()))


def sprints(order, rank, k):
    """C and T of every sight, track by track; a sight without a rank changes nothing."""
    C, T, c, t = np.zeros(len(rank)), np.zeros(len(rank), int), 0., 0
    for i, (place, u) in enumerate(zip(order.place.tolist(), rank.tolist())):
        if place == 0:
            c, t = 0., 0
        if u == u:
            c, t = rank_cusum.step(c, t, u, k)
        C[i], T[i] = c, t
    return C, T


def over_limit(order, rank, rule):
    """C as a share of its limit, per sight (in the order of ``order``)."""
    C, T = sprints(order, rank, rule.k)
    return C / rank_cusum.limit_at(T, rank_cusum.limits(rule.k, rule.arl, rule.lengths))


def noise_factor(sights, seen, rule, at, order=None, share=None):
    """By how much the limits have to be raised in this scene, as known at the seconds ``at``: for the noise of a real scene the
    sights of a track are not independent. From the tracks that did not go through, as far as they are known by then."""
    order = order or Order(sights)
    share = over_limit(order, seen.rank[order.by_track], rule) if share is None else share
    tracks = []
    for first, last in zip(order.first, np.r_[order.first[1:], len(order.track)]):
        if last - first < SEEN:
            continue
        through = went_through(sights.box[order.by_track[first:last]], rule.scene.side)
        ends = order.frame[first + through] if through is not None else np.inf
        tracks.append((order.frame[first:last] / sights.fps, np.maximum.accumulate(share[first:last]), ends / sights.fps))
    out = []
    for now in at:
        worst = []
        for when, most, through in tracks:
            if when[0] > now - rule.wait_s:
                continue
            number = np.searchsorted(when, now - rule.wait_s, side='right')
            if through > now and number >= SEEN and when[number - 1] >= now - rule.history_s:
                worst.append(most[number - 1])
        out.append(max(1.0, rule.ratio * float(np.quantile(worst, rule.quantile))) if len(worst) >= rule.least_tracks else 1.0)
    return np.array(out)


def live_factor(sights, seen, rule, every_s=5.0, order=None, share=None):
    """``noise_factor`` for every sight as it was known then, renewed every ``every_s``."""
    at = np.arange(0, sights.count / sights.fps + every_s, every_s)
    return noise_factor(sights, seen, rule, at, order, share)[(sights.frame / sights.fps // every_s).astype(int)]


def phases(sights, seen, rule):
    """{phase: seconds it lasted} of a live run: each begins with the first sight that is judged by it."""
    when, whole = sights.frame / sights.fps, sights.count / sights.fps
    model = float(when[~np.isnan(seen.x)].min(initial=whole))
    full = max(model, float(when[np.asarray(seen.known) >= rule.least].min(initial=whole)))
    return {'no model': model, 'little noise': full - model, 'full': whole - full}


def decide(sights, seen, rule=Rule(), factor=None, chosen=ROWS, proof=None):
    """{row: {track: frame of its alert}}. ``factor``: how much the limits are raised, one number or one per sight; None: live.
    ``proof``: {track: frame} of the program's proof of motion, for row F."""
    order = Order(sights)
    x, rank, level, known = (np.asarray(each)[order.by_track] for each in (seen.x, seen.rank, rule.of_noise(seen.noise), seen.known))
    share = over_limit(order, rank, rule)
    if factor is None:
        factor = live_factor(sights, seen, rule, order=order, share=share)
    share = share / (np.asarray(factor)[order.by_track] if np.ndim(factor) else factor)
    enough, no_model, no_noise = order.place >= SEEN - 1, np.isnan(x), known < rule.least
    strange = order.recent(np.nan_to_num(x, nan=-np.inf) > limit(level, known, rule.factor, rule.scene), nfa.SIGHTS) >= nfa.NEEDED
    lasting, long = share > 1, share > rule.soft
    flags = {
        'A': enough,
        'A15': order.place >= 14,
        'B': enough & (no_model | strange),
        'C': enough & (no_model | no_noise | lasting),
        'D': enough & (no_model | (strange & (no_noise | lasting))),
        'E': enough & (no_model | (strange & (no_noise | lasting)) | (long & ~no_noise)),
    }
    if 'F' in chosen:
        never = np.iinfo(np.int64).max
        flags['F'] = flags['E'] & (order.frame >= np.array([proof.get(number, never) for number in order.track.tolist()], np.int64))
    return {name: order.first_true(flags[name]) for name in chosen}
