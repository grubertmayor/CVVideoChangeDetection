"""Step 8, once, when every setting is fixed: the finished network on what nobody has looked at.

    python -m tools.comparator.exam looks <run>    # the looks at 56 hands and 24 light clips: no network is asked
    python -m tools.comparator.dataset exam        # the looks of the 9 exam videos (then ``exam wide`` for a run with wide looks)
    python -m tools.comparator.exam ask <run>      # asks final.onnx of the run with the thresholds of its numbers.json
    python -m tools.comparator.alerts <run> --videos exam

A hand counts as kept when the track that alerts on it in the present program has a score (median of looks 1, 3, 5) at or above
the lower threshold. A look of the user's own recordings is information only.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import json
import pickle
import sys
from pathlib import Path

import cv2
import numpy as np

from tools import missed
from tools.comparator import collect, describe, measure, videos
from tools.comparator import pictures as p
from tools.comparator.export import opened

FOLDER = videos.WORK / 'exam'
EARLY = (1, 3, 5)


def scenes():
    from tools import obvious_scenes
    return [('hand', how) for how in obvious_scenes.hand_clips()] + [('light', how) for how in obvious_scenes.light_clips()]


def variant_of(run):
    """(name of the variant, does it need the surroundings) of a run."""
    from tools.comparator.alerts import RUNS
    name = json.loads((RUNS / run / 'config.json').read_text(encoding='utf-8'))['variant']
    return name, 'wider' in describe.VARIANTS[name]


def looks_at(what, how, model, wide):
    """Rows and pictures of every track of one clip, made the way the program works today."""
    from corruption import CorruptionFilter
    from tools import eval_events, obvious_bench, track_bench
    frames, truth, info = obvious_bench.clip(what, how)
    fps, settings = info['fps'], track_bench.settings_for(model, 'simple', info['fps'], {})
    guard = CorruptionFilter(settings)
    kept = [index for index, frame in enumerate(frames) if guard.process(frame).accepted]
    eval_events.configure_determinism(True)
    holder, sink = [], []

    class Sink:
        write = staticmethod(sink.append)

    with collect.watched(model, lambda eye, picture: holder[0].seen(eye, picture) if holder else None):
        processor = eval_events.create_processor(model, 'simple', settings)
        taker = collect.Taker('{}:{}:{}'.format(info['name'], info['seed'], model), processor, None, 1.0 / fps, Sink, None,
                              np.random.default_rng(0), wide)
        holder.append(taker)
        for number, index in enumerate(kept):
            taker.index = number
            track_bench._process(processor, frames[index].copy(), number, index / fps)
        taker.end()
    rows = []
    for row in taker.rows:
        index = kept[row['frame'] - 1]
        on = any(truth[at] is not None and missed.covers(row['box'], truth[at]) for at in range(max(0, index - 2), index + 1))
        rows.append(dict(row, what=what, clip=info['name'], seed=info['seed'], model=model, on_hand=on, picture=frames[index].shape[:2]))
    return rows, np.frombuffer(b''.join(sink), collect.WIDE if wide else collect.RECORD)


def scenes_path(model, wide):
    return FOLDER / 'scenes_{}{}.pkl'.format(model, '_wide' if wide else '')


def looks(wide):
    FOLDER.mkdir(parents=True, exist_ok=True)
    cv2.setNumThreads(1)
    with collect.own_folders():
        for model in videos.MODELS:
            path = scenes_path(model, wide)
            if path.exists():
                continue
            rows, records = [], []
            for what, how in scenes():
                mine, pictures = looks_at(what, how, model, wide)
                rows += mine
                records.append(pictures)
            path.write_bytes(pickle.dumps((rows, np.concatenate(records)), protocol=5))
            print(model, len(rows), 'looks', flush=True)


def track_scores(rows, scores):
    """[(rows of one track, median of its looks 1, 3, 5)]"""
    tracks = {}
    for number, row in enumerate(rows):
        tracks.setdefault((row['clip'], row['seed'], row['track']), []).append(number)
    return [([rows[n] for n in mine], float(np.median([scores[n] for n in mine if rows[n]['sight'] + 1 in EARLY]))) for mine in tracks.values()]


def hands_and_light(rows, scores, lower):
    """{'hands': (kept, all), 'no_alert': hands no track alerts on, 'light_alerts': (away, all), 'light_tracks': (away, all)}"""
    best, light = {}, []
    for mine, score in track_scores(rows, scores):
        key = mine[0]['clip'], mine[0]['seed']
        if mine[0]['what'] == 'hand':
            best.setdefault(key, None)
            if mine[0]['alerted'] and any(row['on_hand'] for row in mine):
                first = min(row['alert_frame'] for row in mine)
                if best[key] is None or first < best[key][0]:
                    best[key] = first, score
        else:
            light.append((mine[0]['alerted'], score < lower))
    found = [value for value in best.values() if value is not None]
    alerts = [away for alerted, away in light if alerted]
    return {'hands': (sum(score >= lower for _first, score in found), len(best)), 'no_alert': len(best) - len(found),
            'lowest_hands': sorted(round(score, 2) for _first, score in found)[:6],
            'light_alerts': (sum(alerts), len(alerts)), 'light_tracks': (sum(away for _alerted, away in light), len(light))}


def fixed(table, scores, limits, upper):
    """The exam videos with the thresholds as they are: lines of a table."""
    t = measure.Tracks(table, scores)
    limit = np.array([limits[int(night)] for night in t.night])
    lines = ['| part | to keep | kept | noise | away | above the upper threshold: to keep, noise |', '|---|---|---|---|---|---|']
    new = np.array([videos.is_new(v) for v in t.video])
    parts = [('all', new | True), ('day', ~t.night), ('night', t.night), ('5 old', ~new), ('4 new', new)]
    parts += [('{}-{} px'.format(a, b - 1), (t.height >= a) & (t.height < b)) for a, b in measure.HEIGHTS]
    parts += [(v, t.video == v) for v in np.unique(t.video)]
    for name, mask in parts:
        keep, noise = t.keep & mask, t.noise & mask
        share = lambda what, above: '-' if not what.any() else '{:.1%}'.format(float(above[what].mean()))  # noqa: E731
        lines.append('| {} | {} | {} | {} | {} | {}, {} |'.format(
            name, keep.sum(), share(keep, t.early >= limit), noise.sum(), share(noise, t.early < limit),
            *((share(what, t.early >= upper) for what in (keep, noise)) if upper is not None else ('-', '-'))))
    return '\n'.join(lines)


def with_nothing_around(look):
    """A look without surroundings (the user's own were cut at 1.5 x) as a wide one: beyond it nothing is known."""
    from tools.comparator import changes
    first, last = (p.WIDE_SIZE - p.SIZE) // 2, (p.WIDE_SIZE + p.SIZE) // 2
    out = {name: np.zeros((p.WIDE_SIZE, p.WIDE_SIZE), np.uint8) for name in (*changes.NAMES, 'on', 'box')}
    for name in ('now', 'empty', 'mask'):
        out[name][first:last, first:last] = look[name]
    out['ago'], out['on'][first:last, first:last] = out['now'], 255
    ys, xs = np.nonzero(out['mask'])
    if len(ys):
        out['box'][ys.min():ys.max() + 1, xs.min():xs.max() + 1] = 255
    return out, (out['on'], out['box'])


def own_input(look, variant):
    if 'wider' in describe.VARIANTS[variant]:
        return describe.network_input(*with_nothing_around(look), describe.VARIANTS[variant])
    return p.looked(look['now'], look['empty'], look['mask'])


def ask(run):
    from tools.comparator.alerts import RUNS
    folder = RUNS / run
    if (folder / 'exam.md').exists():
        raise SystemExit('the exam is taken once: ' + str(folder / 'exam.md'))
    numbers = json.loads((folder / 'numbers.json').read_text(encoding='utf-8'))
    net = opened(folder / 'final.onnx')
    lower, (variant, wide) = numbers['limits'][0], variant_of(run)

    def score(x):
        net.setInput(x[None])
        return float(net.forward('score').ravel()[0])

    def scored(table, pictures):
        return np.array([score(describe.inputs(variant, table, pictures, [i])[0]) for i in range(len(pictures))], np.float32)

    table, pictures = describe.stored(variant, 'exam')
    scores = scored(table, pictures)
    lines = ['# Exam of {}: thresholds {}, upper {}'.format(run, numbers['limits'], numbers['upper']), '',
             fixed(table, scores, numbers['limits'], numbers['upper']), '']
    for model in videos.MODELS:
        rows, records = pickle.loads(scenes_path(model, wide).read_bytes())
        places = {name: np.array([row[name] for row in rows]) for name in ('square', 'picture', 'box')}
        found = hands_and_light(rows, scored(places, records), lower)
        lines.append('{}: hands kept {} of {} (no alert today {}; lowest {}); light clips: alerts away {} of {}, tracks away {} of {}'.format(
            model, *found['hands'], found['no_alert'], found['lowest_hands'], *found['light_alerts'], *found['light_tracks']))
    sort = videos.OUT / 'sort'
    marks = json.loads((sort / 'answers.json').read_text(encoding='utf-8'))
    with np.load(sort / 'looks.npz') as data:
        own = [(int(answer), score(own_input({name: data[name][int(n)] for name in ('now', 'empty', 'mask')}, variant)))
               for n, answer in marks.items() if answer in (0, 1)]
    lines.append("the user's own looks (information only): objects above {} of {}, noise below {} of {}".format(
        sum(a == 1 and s >= lower for a, s in own), sum(a == 1 for a, _s in own),
        sum(a == 0 and s < lower for a, s in own), sum(a == 0 for a, _s in own)))
    text = '\n'.join(lines)
    np.savez_compressed(folder / 'exam_scores.npz', scores=scores)
    (folder / 'exam.md').write_text(text + '\n', encoding='utf-8')
    print(text)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if sys.argv[1] == 'looks':
        looks(variant_of(Path(sys.argv[2]).name)[1])
    else:
        ask(Path(sys.argv[2]).name)
