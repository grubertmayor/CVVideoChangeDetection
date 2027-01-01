"""The numbers that decide, by track, from scores of videos the network did not see while learning.

    python -m tools.comparator.measure <run>       # a folder of .bench/s20/runs with scores.npz; prints everything
    python -m tools.comparator.measure bar         # the bar: simple comparison without a network

Score of a track = median of its looks 1, 3, 5 (also: of all looks). Lower threshold: 99 % of the tracks to keep lie at or above
it. «Away»: share of the noise tracks below it.
"""
import json
import sys

import numpy as np

from tools.comparator import dataset, videos

KEPT, SURE = 0.99, 0.95
OWN_THRESHOLD = 300                              # tracks to keep that the night needs for a threshold of its own
HEIGHTS = ((0, 16), (16, 41), (41, 10000))


def lower_threshold(keep, kept=KEPT):
    """The largest threshold that at least ``kept`` of the scores reach."""
    keep = np.sort(np.asarray(keep, float))
    return float(keep[int(np.floor((1 - kept) * len(keep) + 1e-9))])


def upper_threshold(keep, noise, sure=SURE):
    """The smallest threshold from which on at least ``sure`` of the tracks are to keep; None when there is none."""
    keep, noise = np.sort(np.asarray(keep, float)), np.sort(np.asarray(noise, float))
    values = np.unique(np.r_[keep, noise])
    above_keep, above_noise = len(keep) - np.searchsorted(keep, values), len(noise) - np.searchsorted(noise, values)
    good = above_keep >= sure * (above_keep + above_noise)
    bad = np.flatnonzero(~good)
    first = 0 if not len(bad) else bad[-1] + 1
    return float(values[first]) if first < len(values) else None


def crossed(scores, keep, fold):
    """For every track the lower threshold that the tracks of the other folds give."""
    limits = {number: lower_threshold(scores[keep & (fold != number)]) for number in np.unique(fold)}
    return np.array([limits[number] for number in fold])


def away(noise, limit):
    return float((np.asarray(noise) < limit).mean()) if len(noise) else float('nan')


def judged(found, scores):
    """The tracks of the finished folds. The others have no score yet (NaN) and would count as lost objects."""
    return [t for t in found if not np.isnan(scores[t['looks'][0]])]


class Tracks:
    """The tracks of a table with one score each."""

    def __init__(self, table, scores, found=None):
        self.found = found if found is not None else dataset.tracks(table)
        self.early = np.array([np.median(scores[t['early']]) for t in self.found])
        self.all = np.array([np.median(scores[t['looks']]) for t in self.found])
        column = lambda name: np.array([t[name] for t in self.found])  # noqa: E731
        self.keep, self.keep_all, self.noise, self.night = (column(n) for n in ('keep', 'keep_all', 'noise', 'night'))
        self.video, self.height, self.level, self.model = (column(n) for n in ('video', 'height', 'level', 'model'))
        self.category = np.array([v.split('/')[0] for v in self.video])

    def limits(self, scores=None, keep=None, mask=None):
        """{False: threshold by day, True: at night}: one for both unless the night has enough tracks."""
        scores = self.early if scores is None else scores
        keep = (self.keep if keep is None else keep) & (True if mask is None else mask)
        both = lower_threshold(scores[keep])
        if (keep & self.night).sum() >= OWN_THRESHOLD:
            return {part: lower_threshold(scores[keep & (self.night == part)]) for part in (False, True)}
        return {False: both, True: both}

    def away(self, limits, mask=None, scores=None):
        """[share of the noise away by day, at night]"""
        scores = self.early if scores is None else scores
        mask = self.noise if mask is None else self.noise & mask
        return [away(scores[mask & (self.night == part)], limits[part]) for part in (False, True)]


def headline(tracks):
    """The one number the trials are compared by: noise away at 99 % kept, mean of day and night."""
    day, night = tracks.away(tracks.limits())
    return float(np.nanmean([day, night])), day, night


def near(tracks):
    """The same number averaged over 98 to 99.5 % kept: 19 tracks more or less decide the headline, so this one is calmer. It
    only helps to choose what to try next."""
    keep = tracks.early[tracks.keep]
    found = [tracks.away({part: lower_threshold(keep, kept) for part in (False, True)}) for kept in (.98, .985, .99, .995)]
    return float(np.nanmean(found))


def spread(tracks, times=1000, seed=20):
    """5 % and 95 % of the headline when whole videos are drawn anew."""
    rng, names = np.random.default_rng(seed), np.unique(tracks.video)
    places = {name: np.flatnonzero(tracks.video == name) for name in names}
    out = []
    for _ in range(times):
        picks = np.concatenate([places[name] for name in rng.choice(names, len(names))])
        keep, noise, night, score = (each[picks] for each in (tracks.keep, tracks.noise, tracks.night, tracks.early))
        if not keep.any() or not (noise & night).any() or not (noise & ~night).any():
            continue
        both = lower_threshold(score[keep])
        limits = {part: lower_threshold(score[keep & (night == part)]) if (keep & night).sum() >= OWN_THRESHOLD else both
                  for part in (False, True)}
        out.append([away(score[noise & (night == part)], limits[part]) for part in (False, True)])
    out = np.array(out)
    return {'both': np.percentile(out.mean(1), (5, 95)).round(3).tolist(),
            'day': np.percentile(out[:, 0], (5, 95)).round(3).tolist(),
            'night': np.percentile(out[:, 1], (5, 95)).round(3).tolist()}


def numbers(table, scores, found=None, with_spread=True, split=0):
    t = Tracks(table, scores, found)
    limits = t.limits()
    both, day, night = headline(t)
    kept_at = np.array([t.early[i] >= limits[bool(t.night[i])] for i in range(len(t.early))])
    out = {'headline': both, 'near': near(t), 'day': day, 'night': night, 'limits': [limits[False], limits[True]],
           'tracks': {'keep': [int((t.keep & (t.night == n)).sum()) for n in (False, True)],
                      'noise': [int((t.noise & (t.night == n)).sum()) for n in (False, True)]}}
    fold = np.array([videos.fold_of(split)[video] for video in t.video])
    if len(np.unique(fold)) > 1:                                      # an honest second number: no threshold from its own videos
        limit = crossed(t.early, t.keep, fold)
        out['crossed'] = {'kept': float((t.early >= limit)[t.keep].mean()),
                          'away': [float((t.early < limit)[t.noise & (t.night == n)].mean()) for n in (False, True)]}
    late = t.limits(t.all, t.keep_all)
    out['all_looks'] = t.away(late, scores=t.all)
    out['upper'] = upper_threshold(t.early[t.keep], t.early[t.noise])
    if out['upper'] is not None:
        out['above_upper'] = [float((t.early[t.keep] >= out['upper']).mean()), float((t.early[t.noise] >= out['upper']).mean())]
    share = lambda mask: float(kept_at[mask].mean()) if mask.any() else None  # noqa: E731
    out['groups'] = {}
    for title, groups in (('category', {c: t.category == c for c in np.unique(t.category)}),
                          ('height', {'{}-{} px'.format(a, b - 1): (t.height >= a) & (t.height < b) for a, b in HEIGHTS}),
                          ('model', {'{} {}'.format(m, v): (t.model == m) & (t.level == v)
                                     for m in videos.MODELS for v in videos.LEVELS}),
                          ('video', {v: t.video == v for v in np.unique(t.video)})):
        out['groups'][title] = {name: {'keep': int((t.keep & mask).sum()), 'kept': share(t.keep & mask),
                                       'noise': int((t.noise & mask).sum()),
                                       'away': None if not (t.noise & mask).any() else 1 - share(t.noise & mask)}
                                for name, mask in groups.items()}
    if with_spread:
        out['spread'] = spread(t)
    return out


def text(result):
    lines = ['away at 99 % kept: {:.1%} (day {:.1%}, night {:.1%}); all looks: day {:.1%}, night {:.1%}'.format(
        result['headline'], result['day'], result['night'], *result['all_looks'])]
    if 'spread' in result:
        lines.append('over videos, 5-95 %: both {both}, day {day}, night {night}'.format(**result['spread']))
    if 'crossed' in result:
        lines.append('threshold from the other folds: kept {:.1%}, away by day {:.1%}, at night {:.1%}'.format(
            result['crossed']['kept'], *result['crossed']['away']))
    lines.append('tracks to keep (day, night) {keep}, noise {noise}'.format(**result['tracks'])
                 + '; thresholds {}, upper {}, above it {}'.format(result['limits'], result['upper'], result.get('above_upper')))
    for title, groups in result['groups'].items():
        lines.append('| {} | to keep | kept | noise | away |'.format(title))
        lines.append('|---|---|---|---|---|')
        for name, g in groups.items():
            if g['keep'] or g['noise']:
                lines.append('| {} | {} | {} | {} | {} |'.format(name, g['keep'], '-' if g['kept'] is None else '{:.1%}'.format(g['kept']),
                                                                 g['noise'], '-' if g['away'] is None else '{:.0%}'.format(g['away'])))
    return '\n'.join(lines)


def bar():
    """The simple comparison of S19 on the same tracks, and a logistic regression on it learned on the other folds."""
    from tools.comparator import simple
    table, _looks = dataset.load('learn')
    found = dataset.tracks(table)
    for name, scores in simple.scores(table).items():
        result = numbers(table, scores, found, with_spread=name == 'logistic')
        print(name, '\n', text(result) if name == 'logistic' else text(result).splitlines()[0], sep='')


if __name__ == '__main__':
    if sys.argv[1] == 'bar':
        bar()
    else:
        run = videos.WORK / 'runs' / sys.argv[1]
        split = json.loads((run / 'config.json').read_text(encoding='utf-8')).get('split', 0)
        with np.load(run / 'scores.npz') as data:
            table, scores = dataset.load('learn')[0], data['scores']
        result = numbers(table, scores, judged(dataset.tracks(table), scores), split=split)
        print(text(result))
