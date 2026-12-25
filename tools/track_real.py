"""The tracker bench on real video (CDnet 2014 clips of datasets/clips, 381 people and vehicles, 178 by day and 203 by night).

    python -m tools.track_bench --real                         # 8 rows: SuBSENSE, GSOC x Simple, OC-SORT x day, night
    python -m tools.track_bench --real --set shadow_filter_enabled=false --clips shadow_,baseline_highway
    python -m tools.track_bench --real --tracks                # only the trackers on stored blobs: about a minute

The background model is the slow part and does not depend on anything behind it: its masks are recorded once per clip and
algorithm in ``<cache>/masks`` (about 20 min on 4 cores) and replayed. Everything else runs for real on the pictures.
``--tracks`` also stores what comes out before the tracker (blobs, and which of them are only light) and runs the trackers
on that. Day clips use the day presets, night clips the night ones.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import hashlib
import json
import os
import pickle
import statistics
import time
import zlib
from pathlib import Path

import numpy as np

from tools import eval_events, missed, track_bench

ROOT = Path(__file__).resolve().parents[1]
CLIPS = ROOT / 'datasets' / 'clips'
CACHE = ROOT / '.bench' / 'real'


def clip_rows(names=()):
    found = json.loads((CLIPS / 'labels.json').read_text(encoding='utf-8'))
    found = found if isinstance(found, list) else found['clips']
    return [row for row in found if row['clip'].startswith('cdnet/')
            and (not names or any(row['clip'][6:].startswith(name) for name in names))]


def night_preset(algorithm):
    preset = json.loads((ROOT / 'presets' / '{}_night.json'.format(algorithm)).read_text(encoding='utf-8'))
    return {key: value for key, value in preset.items() if key != 'meta'}


def settings_for(row, algorithm, tracker, extra=None):
    return track_bench.settings_for(algorithm, tracker, row['fps'],
                                    dict(night_preset(algorithm) if row['night'] else {}, **(extra or {})))


def _name(row, algorithm):
    return '{}_{}'.format(row['clip'][6:-4], algorithm)


# -- the model's masks

def _pack(mask):
    return None if mask is None else (mask.shape, zlib.compress(np.packbits(mask == 255).tobytes(), 1))


def _unpack(stored):
    if stored is None:
        return None
    shape, bits = stored
    count = shape[0] * shape[1]
    return np.unpackbits(np.frombuffer(zlib.decompress(bits), np.uint8), count=count).reshape(shape) * np.uint8(255)


def recorded_masks(path, algorithm, settings, fps, frames):
    """The model's answer to every frame of ``frames()``, recorded in ``path`` on the first call."""
    path = Path(path)
    if path.exists():
        return [_unpack(item) for item in pickle.loads(path.read_bytes())]
    from tools.opt import replay

    class Packed(list):
        def append(self, mask):
            super().append(_pack(mask))

    sink = Packed()
    eval_events.configure_determinism(True)
    with replay.recording(algorithm, sink):
        processor = eval_events.create_processor(algorithm, 'simple', settings)
        for index, frame in enumerate(frames()):
            track_bench._process(processor, frame, index, index / fps)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix('.{}'.format(os.getpid()))
    part.write_bytes(pickle.dumps(list(sink), protocol=5))
    part.replace(path)
    return [_unpack(item) for item in sink]


def masks(row, algorithm, cache, extra=None):
    """Stored per set of values that change them: a new value of the model never gets the old masks."""
    from tools.opt import replay
    settings = settings_for(row, algorithm, 'simple', extra)
    model = sorted((key, settings.get(key)) for key in replay.model_keys(algorithm))
    made = hashlib.sha1(repr(model).encode()).hexdigest()[:10]
    return recorded_masks(Path(cache) / 'masks' / '{}_{}.pkl'.format(_name(row, algorithm), made), algorithm,
                          settings, row['fps'],
                          lambda: eval_events.iter_frames(CLIPS / row['clip']))


def run_masks(row, algorithm, tracker, cache, extra=None, keep_blobs=False):
    """(steps, ms per frame without the model, blobs per frame): the whole pipeline on the recorded masks."""
    from tools.opt import replay

    eval_events.configure_determinism(True)
    steps, costs, blobs = [], [], []
    with replay.replaying(algorithm, masks(row, algorithm, cache, extra)):
        processor = eval_events.create_processor(algorithm, tracker, settings_for(row, algorithm, tracker, extra))
        if keep_blobs:
            track_bench.keep_blobs(processor, blobs)
        for index, frame in enumerate(eval_events.iter_frames(CLIPS / row['clip'])):
            before = len(blobs)
            begin = time.perf_counter()
            result = track_bench._process(processor, frame, index, index / row['fps'])
            costs.append((time.perf_counter() - begin) * 1000.0)
            if len(blobs) == before:
                blobs.append(None)
            if not result.get('calibrating'):
                steps.append((index, result['confirmed_boxes'], result['confirmed_ids'], result['new_tracks']))
            size = frame.shape[1], frame.shape[0]
    return steps, costs, (blobs, size)


def stored_blobs(row, algorithm, cache, extra=None):
    """Blobs per frame before the tracker, stored per set of settings that act before it."""
    chosen = settings_for(row, algorithm, 'simple', extra)
    mine = {key: value for key, value in chosen.items() if not key.startswith(('tracker_', 'ocsort_'))}
    made = hashlib.sha1(repr(sorted(mine.items(), key=str)).encode()).hexdigest()[:10]
    path = Path(cache) / 'blobs' / '{}_{}.pkl'.format(_name(row, algorithm), made)
    if not path.exists():
        _steps, _costs, found = run_masks(row, algorithm, 'simple', cache, extra, keep_blobs=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pickle.dumps(found, protocol=5))
    return pickle.loads(path.read_bytes())


def run_tracks(row, algorithm, tracker, cache, extra=None, blob_file=None):
    found, size = pickle.loads(Path(blob_file).read_bytes()) if blob_file else stored_blobs(row, algorithm, cache, extra)
    processor = track_bench.Replay(settings_for(row, algorithm, tracker, extra), size)
    steps, costs = [], []
    for index, blobs in enumerate(found):
        if blobs is not None:
            boxes, ids, new, cost = processor.feed(blobs, index, index / row['fps'])
            steps.append((index, boxes, ids, new))
            costs.append(cost)
    return steps, costs, size


# -- scoring

def score(row, steps, picture=None):
    """One clip: every required object with (alert of its own, ever under an alerted box), false alarms, times."""
    from tools.opt import evaluate

    gt = evaluate.load_gt(row, CLIPS)
    run, shown = evaluate.ClipRun(row['clip']), missed.ShownBoxes()
    for index, boxes, ids, new in steps:
        at = {int(i): tuple(float(v) for v in box[:4]) for i, box in zip(ids, boxes)}
        run.alerts += [(index + 1, int(i), at.get(int(i))) for i in sorted(int(x) for x in new)]
        shown.add(index + 1, ids, boxes, new)
    scored = evaluate.score_clip(row, gt, run)
    seen = missed.shown_objects(row, gt, run, shown.rows, picture)
    events = [e for e in scored['events'] if e['tier'] == 'required']
    return {'clip': row['clip'][6:-4], 'night': bool(row['night']), 'split': row['split'], 'minutes': scored['minutes'],
            'false': scored['false_alarms'], 'false_frames': scored['fa_frames'],
            'duplicates': sum(e['duplicates'] for e in scored['events']),
            'objects': [{'id': e['object_id'], 'first': e['first'], 'last': e['last'], 'kind': e['kind'],
                         'shown': e['object_id'] in seen, 'own': bool(e['detected']),
                         'tta_s': None if e['tta_first_ms'] is None else round(e['tta_first_ms'] / 1000.0, 3)}
                        for e in events]}


def run_one(task):
    row, algorithm, trackers, cache, extra, tracks, blob_folder = task
    out = []
    for tracker in trackers:
        if tracks or blob_folder:
            stored = Path(blob_folder) / (_name(row, algorithm) + '.pkl') if blob_folder else None
            steps, costs, size = run_tracks(row, algorithm, tracker, cache, extra, stored)
        else:
            steps, costs, (_blobs, size) = run_masks(row, algorithm, tracker, cache, extra)
        out.append(dict(score(row, steps, size), algorithm=algorithm, tracker=tracker,
                        ms_p95=round(float(np.percentile(costs, 95)), 2) if costs else None))
    return out


def tasks(names, algorithms, trackers, cache, extra, tracks, blob_folder=None):
    rows = sorted(clip_rows(names), key=lambda row: -row['eval_last'])
    return [(row, algorithm, tuple(trackers), str(cache or CACHE), extra, tracks, blob_folder)
            for algorithm in algorithms for row in rows]


def table(results):
    lines = ['| model / tracker | | events | {} | {} | false | per hour | repeated | time to alert, median / p90 s | '
             'ms without the model, p95 |'.format(missed.MISSED, missed.NO_OWN), '|---|---|---|---|---|---|---|---|---|---|']
    for algorithm in dict.fromkeys(r['algorithm'] for r in results):
        for tracker in dict.fromkeys(r['tracker'] for r in results):
            for part in ('day', 'night'):
                mine = [r for r in results if (r['algorithm'], r['tracker']) == (algorithm, tracker)
                        and r['night'] == (part == 'night')]
                if not mine:
                    continue
                objects = [o for r in mine for o in r['objects']]
                events, lost, no_own = missed.totals([(part == 'night', o['shown'], o['own']) for o in objects])[part]
                times = sorted(o['tta_s'] for o in objects if o['tta_s'] is not None)
                false, hours = sum(r['false'] for r in mine), sum(r['minutes'] for r in mine) / 60.0
                lines.append('| {} · {} | {} | {} | {} | {} | {} | {:.0f} | {} | {} | {} |'.format(
                    eval_events.ALGORITHM_LABELS[algorithm], tracker, part, events, missed._share(lost, events),
                    missed._share(no_own, events), false, false / hours if hours else 0.0,
                    sum(r['duplicates'] for r in mine),
                    '{:.2f} / {:.2f}'.format(statistics.median(times), float(np.percentile(times, 90))) if times else '-',
                    max(r['ms_p95'] or 0.0 for r in mine)))
    return '\n'.join(lines)
