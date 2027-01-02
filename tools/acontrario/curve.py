"""How long a scene has to be learned: the same exam after 5 s ... 15 min of learning, frozen (section 5, the main curve)."""
import numpy as np

from tools.acontrario import clips, evaluate, nfa, rows, store, work

LENGTHS = (5, 15, 30, 60, 120, 240, 480, 900)
BEGINS, LONGEST_BEGUN = (0, 300, 600), 240             # up to 4 min three pieces of the clean part, the worst one counts


def strength(sights, x):
    """{track: score of a track}: the best «3 of 5», that is the highest c_f at which a contrario would still agree."""
    order = rows.Order(sights)
    x, out = np.nan_to_num(np.asarray(x)[order.by_track], nan=-np.inf), {}
    for first, last in zip(order.first, np.r_[order.first[1:], len(order.track)]):
        mine = x[first:last]
        out[int(order.track[first])] = max((float(np.sort(mine[max(0, i + 1 - nfa.SIGHTS):i + 1])[-nfa.NEEDED])
                                            for i in range(nfa.NEEDED - 1, len(mine))), default=-np.inf)
    return out


def headroom(sights, x, objects, noise):
    """Score of the weakest object / highest score of the noise. ``objects``: {name: its tracks}, ``noise``: tracks."""
    scores = strength(sights, x)
    return min(max(scores[t] for t in tracks) for tracks in objects.values()) / max(scores[t] for t in noise)


def time_to_peak(points):
    """The shortest time from which on, for all longer ones too, there is at most one false alert more than at the best point and no
    object more is missed. ``points``: {seconds: (false alerts, names of the missed)}."""
    best = min(points, key=lambda seconds: (len(points[seconds][1]), points[seconds][0], -seconds))       # of equal ones the longest
    (false, missed), peak = points[best], None
    for seconds in sorted(points, reverse=True):
        if points[seconds][0] > false + 1 or set(points[seconds][1]) - set(missed):
            break
        peak = seconds
    return peak


def exam(video, setting, length, begin, versions=(1, 2, 3), row='E'):
    """One point: false alerts on the clean piece, missed objects by name, noise median of x, headroom."""
    out = {'false': 0, 'missed': [], 'weakest': np.inf, 'noise': -np.inf, 'who': ''}
    for name in ('{}_clean'.format(video), *('{}_v{}'.format(video, version) for version in versions)):
        clip = clips.long_clip(name)
        known = work.learned(video, setting, lengths_from(begin), begin)[length]
        path = clip.folder / 'asked_{}_{}_{}.npz'.format(setting.key(), begin, length)
        if not path.exists():
            store.extract(clip, setting.looks, [(setting.colour, setting.smallest)])
            evaluate.keep(path, evaluate.ask(setting.recorded(clip), known))
        found, seen = evaluate.judged(clip, setting), evaluate.kept(path)
        alerts = rows.decide(found.sights, seen, setting.rule, known.factor(setting.rule), ('A', row))
        if name.endswith('clean'):
            out['false'] = len(found.score(alerts[row])['false'])
            out['median'] = float(seen.noise[0, 0]) if len(seen.noise) else np.nan
            hit = set(found.sights.track[[i for i, each in enumerate(found.hit) if each is not None]].tolist())
            out['noise'] = max((v for t, v in strength(found.sights, seen.x).items() if t not in hit), default=-np.inf)
            continue
        missed = [o['id'] for o in found.score(alerts[row])['objects'] if not o['shown']]
        out['missed'] += missed
        scores = strength(found.sights, seen.x)
        for each in found.score(alerts['A'])['objects']:                # who is shown by the bare rule can be caught
            if each['shown']:
                mine = max((scores[int(found.sights.track[i])] for i, hit in enumerate(found.hit) if hit == each['id']), default=np.inf)
                if mine < out['weakest']:
                    out['weakest'], out['who'] = mine, each['id']
    out['headroom'] = out['weakest'] / out['noise']
    return out


def lengths_from(begin):
    return LENGTHS if begin == 0 else tuple(length for length in LENGTHS if length <= LONGEST_BEGUN)


def curve(video, setting, row='E'):
    """{seconds: the worst of its points}; of the worst one counts first who is missed, then the false alerts."""
    out = {}
    for length in LENGTHS:
        points = [dict(exam(video, setting, length, begin, row=row), begin=begin) for begin in BEGINS if length in lengths_from(begin)]
        out[length] = max(points, key=lambda point: (len(point['missed']), point['false']))
    return out


def text(points):
    lines = ['| learned s | false | missed | noise median | headroom | worst begin s | who |', '|---|---|---|---|---|---|---|']
    for seconds, p in points.items():
        lines.append('| {} | {} | {} | {:.2f} | {:.2f} | {} | {} |'.format(seconds, p['false'], len(p['missed']), p['median'], p['headroom'], p['begin'], ' '.join(p['missed'])))
    lines.append('time to peak: {} s'.format(time_to_peak({s: (p['false'], p['missed']) for s, p in points.items()})))
    return '\n'.join(lines)
