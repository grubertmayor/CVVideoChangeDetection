"""False boxes on clips made from the user's own frames (S15 D). Clips: tools.session_scenes, they need the pictures.

    python -m tools.session_bench                              # 33 clips, 2 algorithms, 2 trackers
    python -m tools.session_bench --cache C:/some/temp --set clean_mask_enabled=false

The pictures show the user's room: without ``--cache`` nothing is written; the folder must lie outside the repository.
A box is false when more than half of it is not the object (compared with the object now and two frames ago), so a box that
is dragged from an old place to the person is false too. Frames count from the end of the warm-up on.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import hashlib
import json
import os
import pickle
import sys
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np

from tools import eval_events, missed, session_scenes, track_bench, track_real

LAG_FRAMES = 2
OBJECT_SHARE = 0.5


def _area(box):
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _common(a, b):
    return _area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def is_false(box, truths):
    return not any(_common(box, truth) >= OBJECT_SHARE * _area(box) for truth in truths)


def clip(kind, number, cache):
    """(frames at 320 px, truth at 320 px, info)."""
    path = Path(cache) / 'clip_{}_{}.pkl'.format(kind, number) if cache else None
    if path is not None and path.exists():
        return pickle.loads(path.read_bytes())
    frames, truth, info = session_scenes.clip(kind, number, session_scenes.session_folder())
    scale = 320.0 / session_scenes.WIDTH
    made = ([track_bench.small(f).copy() for f in frames],
            [None if box is None else tuple(float(v) * scale for v in box) for box in truth], info)
    if path is not None:
        path.write_bytes(pickle.dumps(made, protocol=5))
    return made


def run_clip(task):
    """[one row per tracker] of one clip and one algorithm."""
    from tools.opt import replay

    kind, number, algorithm, trackers, extra, cache = task
    frames, truth, info = clip(kind, number, cache)
    fps = info['fps']
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        settings = track_bench.settings_for(algorithm, 'simple', fps, extra)
        model = sorted((k, settings.get(k)) for k in replay.model_keys(algorithm))
        name = 'masks_{}_{}_{}.pkl'.format(info['name'], algorithm, hashlib.sha1(repr(model).encode()).hexdigest()[:10])
        found = track_real.recorded_masks(Path(cache or folder) / name, algorithm, settings, fps,
                                          lambda: [f.copy() for f in frames])
    rows = []
    for tracker in trackers:
        steps, costs, removed = [], [], {}
        with replay.replaying(algorithm, found):
            processor = eval_events.create_processor(algorithm, tracker, track_bench.settings_for(algorithm, tracker, fps, extra))
            for index, frame in enumerate(frames):
                picture = frame.copy()
                begin = time.perf_counter()
                result = track_bench._process(processor, picture, index, index / fps)
                costs.append((time.perf_counter() - begin) * 1000.0)
                for key, value in (result.get('cleaned') or {}).items():
                    removed[key] = removed.get(key, 0) + value
                if not result.get('calibrating'):
                    steps.append((index, result['confirmed_boxes'], result['confirmed_ids'], result['new_tracks']))
        rows.append(dict(score(steps, truth), kind=kind, clip=info['name'], algorithm=algorithm, tracker=tracker,
                         removed=removed, ms_p95=round(float(np.percentile(costs, 95)), 2)))
    return rows


def score(steps, truth):
    false_frames, alerts, own, ids, sizes = 0, 0, [], set(), []
    for index, boxes, numbers, new in steps:
        near = [truth[at] for at in range(max(0, index - LAG_FRAMES), index + 1) if truth[at] is not None]
        wrong = [is_false(box, near) for box in boxes]
        false_frames += any(wrong)
        for number, box, bad in zip(numbers, boxes, wrong):
            on = any(missed.covers(box, t) for t in near)
            if on:
                ids.add(number)
                if truth[index] is not None:
                    sizes.append(_area(box) / _area(truth[index]))
            if number in new:
                alerts += bad
                if on:
                    own.append(index)
    first = next((i for i, box in enumerate(truth) if box is not None), None)
    return {'frames': len(steps), 'false_frames': false_frames, 'alerts_on_nothing': alerts, 'object': first is not None,
            'found': bool(own) or bool(ids), 'delay_frames': own[0] - first if own else None, 'ids': len(ids),
            'size_p90': round(float(np.percentile(sizes, 90)), 2) if sizes else None}


def table(rows):
    combos = list(dict.fromkeys((r['algorithm'], r['tracker']) for r in rows))
    lines = ['frames with a false box / alerts on nothing / not found / ids per clip / size of the box p90', '',
             '| clips | ' + ' | '.join('{} · {}'.format(*c) for c in combos) + ' |', '|---|' + '---|' * len(combos)]
    for kind in dict.fromkeys(r['kind'] for r in rows):
        cells = []
        for combo in combos:
            mine = [r for r in rows if r['kind'] == kind and (r['algorithm'], r['tracker']) == combo]
            cell = '{:.1f} % / {}'.format(100.0 * sum(r['false_frames'] for r in mine) / max(1, sum(r['frames'] for r in mine)),
                                         sum(r['alerts_on_nothing'] for r in mine))
            real = [r for r in mine if r['object']]
            if real:
                sizes = [r['size_p90'] for r in real if r['size_p90']]
                cell += ' / {} / {:.1f} / {}'.format(sum(not r['found'] for r in real), np.mean([r['ids'] for r in real]),
                                                    max(sizes) if sizes else '-')
            cells.append(cell)
        lines.append('| {} | {} |'.format(kind, ' | '.join(cells)))
    lines.append('| ms without the model, p95 | {} |'.format(' | '.join(
        str(max(r['ms_p95'] for r in rows if (r['algorithm'], r['tracker']) == combo)) for combo in combos)))
    return '\n'.join(lines)


def tasks(kinds, algorithms, trackers, extra, cache):
    return [(kind, number, algorithm, tuple(trackers), extra, cache)
            for kind in kinds for number in range(session_scenes.KINDS[kind]) for algorithm in algorithms]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--kinds', default=','.join(session_scenes.KINDS))
    p.add_argument('--algorithms', default=','.join(track_bench.ALGORITHMS))
    p.add_argument('--trackers', default=','.join(track_bench.TRACKERS))
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    p.add_argument('--cache', default=None, help='keeps clips and masks between runs; outside the repository')
    p.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument('--out', default=None)
    args = p.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    if session_scenes.session_folder() is None:
        print('The pictures are not here (screenshots/session19): nothing to measure.')
        return 2
    if args.cache:
        if track_real.ROOT in Path(args.cache).resolve().parents:
            p.error('--cache must lie outside the repository: the clips show the user\'s room')
        Path(args.cache).mkdir(parents=True, exist_ok=True)
    extra = {k: eval_events._parse_override(v) for k, v in (item.split('=', 1) for item in args.set)}
    begin = time.perf_counter()
    rows = track_bench.pooled(run_clip, tasks(args.kinds.split(','), args.algorithms.split(','), args.trackers.split(','),
                                              extra, args.cache), args.workers)
    if args.out:
        Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
    print(table(rows))
    print('\n{} runs, {:.0f} s'.format(len(rows), time.perf_counter() - begin))
    return 0


if __name__ == '__main__':
    cv2.setNumThreads(1)
    sys.exit(main())
