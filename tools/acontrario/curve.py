"""How long a scene has to be learned: the same exam after 5 s ... 15 min of learning, frozen (section 5, the main curve)."""
import numpy as np

from tools.acontrario import long_video, nfa, rows, work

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


def headroom(weakest, loudest):
    """Score of the weakest object that must be caught / highest score of the noise; infinite where there is no noise at all."""
    return weakest / loudest if loudest > 0 else np.inf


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
    found, seen, known = work.asked('{}_clean'.format(video), setting, length, begin, lengths_from(begin))
    alerts = rows.decide(found.sights, seen, setting.rule, known.factor(setting.rule), (row,))[row]
    hit = {int(track) for track, each in zip(found.sights.track, found.hit) if each is not None}
    out = {'false': len(found.score(alerts)['false']), 'missed': [], 'median': float(seen.noise[0, 0]) if len(seen.noise) else np.nan}
    loudest, weakest = max((v for t, v in strength(found.sights, seen.x).items() if t not in hit), default=-np.inf), np.inf
    for version in versions:
        found, seen, known = work.asked('{}_v{}'.format(video, version), setting, length, begin, lengths_from(begin))
        alerts, scores = rows.decide(found.sights, seen, setting.rule, known.factor(setting.rule), ('A', row)), strength(found.sights, seen.x)
        out['missed'] += [o['id'] for o in found.score(alerts[row])['objects'] if not o['shown']]
        for each in found.score(alerts['A'])['objects']:                # who is shown by the bare rule can be caught
            if each['shown']:
                weakest = min(weakest, max((scores[int(t)] for t, hit in zip(found.sights.track, found.hit) if hit == each['id']), default=np.inf))
    return dict(out, headroom=headroom(weakest, loudest))


def tile(box):
    """The name of the part of the mosaic the middle of a box lies in."""
    corner = tuple(side * int((box[i] + box[i + 2]) / 2 >= side) for i, side in enumerate(long_video.TILE))
    return next((name for name, _video, place in long_video.TILES if place == corner), 'branches')


def by_tile(setting, length, row='E'):
    """{part of the mosaic: {noise: x of its sights in the clean piece, false, missed}} after so many seconds of learning."""
    out = {name: {'noise': [], 'false': 0, 'missed': []} for name in ('branches', *(each[0] for each in long_video.TILES))}
    for piece in ('clean', 'v1', 'v2', 'v3'):
        found, seen, known = work.asked('M_' + piece, setting, length, lengths=LENGTHS)
        score = found.score(rows.decide(found.sights, seen, setting.rule, known.factor(setting.rule), (row,))[row])
        if piece == 'clean':
            for box, x in zip(found.sights.box, seen.x):
                out[tile(box)]['noise'].append(x)
            for frame, track in score['false']:
                out[tile(found.sights.box[(found.sights.track == track) & (found.sights.frame == frame - 1)][0])]['false'] += 1
            continue
        boxes = found.truth.gt['objects']
        for each in (o for o in score['objects'] if not o['shown']):
            middle = str((each['first'] + each['last']) // 2)
            out[tile(next(box for box in boxes[middle] if box[4] == each['id']))]['missed'].append(each['id'])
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


def tiles_text(setting):
    lines = ['| learned s | tile | noise sights | x median / 95 % | false | missed |', '|---|---|---|---|---|---|']
    for length in LENGTHS:
        for name, got in by_tile(setting, length).items():
            x = [value for value in got['noise'] if value == value]
            lines.append('| {} | {} | {} | {} | {} | {} |'.format(length, name, len(got['noise']), '{:.2f} / {:.2f}'.format(*np.quantile(x, (.5, .95))) if x else '-',
                                                              got['false'], ' '.join(got['missed']) or 0))
    return '\n'.join(lines)


def text(points):
    lines = ['| learned s | false | missed | noise median | headroom | worst begin s | who |', '|---|---|---|---|---|---|---|']
    for seconds, p in points.items():
        lines.append('| {} | {} | {} | {:.2f} | {:.2f} | {} | {} |'.format(seconds, p['false'], len(p['missed']), p['median'], p['headroom'], p['begin'], ' '.join(p['missed'])))
    lines.append('time to peak: {} s'.format(time_to_peak({s: (p['false'], p['missed']) for s, p in points.items()})))
    return '\n'.join(lines)
