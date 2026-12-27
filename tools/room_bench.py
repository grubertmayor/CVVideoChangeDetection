"""The light switched on and off, arms at the edge, small people far away: alerts on the clips of tools.room_scenes (S16 L, E, S).

    python -m tools.room_bench                                                     # 62 clips, 2 algorithms, 2 trackers
    python -m tools.room_bench --kinds light --trackers simple --set light_switch_guard_enabled=false

The clips show the user's room: they are made in memory and written nowhere (``--cache`` keeps them in a folder outside the
repository). The whole detector runs, model included: the light rule starts it anew.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import os
import pickle
import sys
import time
from pathlib import Path

import cv2
import numpy as np

from tools import eval_events, missed, room_scenes, session_bench, track_bench, track_real


def clip(kind, number, cache):
    """(frames at 320 px, truth at 320 px, info)."""
    path = Path(cache) / 'room_{}_{}.pkl'.format(kind, number) if cache else None
    if path is not None and path.exists():
        return pickle.loads(path.read_bytes())
    frames, truth, info = room_scenes.clip(kind, number, room_scenes.room_folder())
    scale = 320.0 / room_scenes.WIDTH
    made = ([track_bench.small(f).copy() for f in frames],
            [None if box is None else tuple(float(v) * scale for v in box) for box in truth], info)
    if path is not None:
        path.write_bytes(pickle.dumps(made, protocol=5))
    return made


def run_clip(task):
    kind, number, algorithm, tracker, extra, cache = task
    frames, truth, info = clip(kind, number, cache)
    fps = info['fps']
    processor = eval_events.create_processor(algorithm, tracker, track_bench.settings_for(algorithm, tracker, fps, extra))
    alerts, costs = [], []
    for index, frame in enumerate(frames):
        picture = frame.copy()
        begin = time.perf_counter()
        result = track_bench._process(processor, picture, index, index / fps)
        costs.append((time.perf_counter() - begin) * 1000.0)
        alerts += [(index, box) for box, name in zip(result['confirmed_boxes'], result['confirmed_ids'])
                   if name in result['new_tracks']]
    first = next((i for i, box in enumerate(truth) if box is not None), None)
    false, found = 0, []
    for index, box in alerts:
        near = [truth[at] for at in range(max(0, index - session_bench.LAG_FRAMES), index + 1) if truth[at] is not None]
        if any(missed.covers(box, t) for t in near):
            found.append(index)
        else:
            false += 1
    return [dict(info, algorithm=algorithm, tracker=tracker, false=false, object=first is not None, found=bool(found),
                 delay_s=round((found[0] - first) / fps, 2) if found else None, restarts=processor.scene_resets,
                 ms_p95=round(float(np.percentile(costs, 95)), 2))]


def table(rows):
    combos = list(dict.fromkeys((r['algorithm'], r['tracker']) for r in rows))
    lines = ['false alerts · found / with an object · median delay s · restarts', '',
             '| clips | ' + ' | '.join('{} · {}'.format(*c) for c in combos) + ' |', '|---|' + '---|' * len(combos)]
    for kind in dict.fromkeys(r['kind'] for r in rows):
        cells = []
        for combo in combos:
            mine = [r for r in rows if r['kind'] == kind and (r['algorithm'], r['tracker']) == combo]
            real = [r for r in mine if r['object']]
            delays = sorted(r['delay_s'] for r in real if r['found'])
            cells.append('{} · {} / {} · {} · {}'.format(sum(r['false'] for r in mine), sum(r['found'] for r in real), len(real),
                                                         delays[len(delays) // 2] if delays else '-', sum(r['restarts'] for r in mine)))
        lines.append('| {} ({}) | {} |'.format(kind, len({r['seed'] for r in rows if r['kind'] == kind}), ' | '.join(cells)))
    lines.append('| ms, p95 | {} |'.format(' | '.join(
        str(max(r['ms_p95'] for r in rows if (r['algorithm'], r['tracker']) == combo)) for combo in combos)))
    return '\n'.join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--kinds', default=','.join(room_scenes.KINDS))
    p.add_argument('--algorithms', default=','.join(track_bench.ALGORITHMS))
    p.add_argument('--trackers', default=','.join(track_bench.TRACKERS))
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    p.add_argument('--cache', default=None, help='keeps the clips between runs; outside the repository')
    p.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument('--out', default=None)
    args = p.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    kinds = [kind for kind in args.kinds.split(',') if room_scenes.ready(kind)]
    if len(kinds) < len(args.kinds.split(',')):
        print('Not here (screenshots/session20, the recording of the street): {}'.format(
            ', '.join(sorted(set(args.kinds.split(',')) - set(kinds)))))
    if not kinds:
        return 2
    if args.cache:
        if track_real.ROOT in Path(args.cache).resolve().parents:
            p.error('--cache must lie outside the repository: the clips show the user\'s room')
        Path(args.cache).mkdir(parents=True, exist_ok=True)
    extra = {k: eval_events._parse_override(v) for k, v in (item.split('=', 1) for item in args.set)}
    begin = time.perf_counter()
    tasks = [(kind, number, algorithm, tracker, extra, args.cache) for kind in kinds
             for number in range(room_scenes.KINDS[kind]) for algorithm in args.algorithms.split(',')
             for tracker in args.trackers.split(',')]
    rows = track_bench.pooled(run_clip, tasks, args.workers)
    if args.out:
        Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
    print(table(rows))
    print('\n{} runs, {:.0f} s'.format(len(rows), time.perf_counter() - begin))
    return 0


if __name__ == '__main__':
    cv2.setNumThreads(1)
    sys.exit(main())
