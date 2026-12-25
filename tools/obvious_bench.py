"""Does an obvious object alert at once, and does light alone stay quiet (S14 H, S)? Clips: tools.obvious_scenes.

    python -m tools.obvious_bench                              # 56 hands and 24 light changes, 2 algorithms, 2 trackers
    python -m tools.obvious_bench --what hand --fps 30
    python -m tools.obvious_bench --what light --set shadow_filter_enabled=false

Every clip goes through the corrupt-frame filter and the whole processor with the day preset. The background model's masks
are recorded once (``<cache>/masks``) and replayed, so another setting behind the model costs seconds.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path

import cv2
import numpy as np

from corruption import CorruptionFilter
from tools import eval_events, missed, obvious_scenes, track_bench, track_real

CACHE = track_real.ROOT / '.bench' / 'obvious'


def clip(what, how):
    if what == 'hand':
        return obvious_scenes.hand(**how)
    frames, info = obvious_scenes.light(**how)
    return frames, [None] * len(frames), info


def run_clip(task):
    """[one row per tracker] of one clip and one algorithm."""
    what, how, algorithm, trackers, extra, cache = task
    from tools.opt import replay

    frames, truth, info = clip(what, how)
    fps = info['fps']
    guard = CorruptionFilter(track_bench.settings_for(algorithm, 'simple', fps, extra))
    kept = [index for index, frame in enumerate(frames) if guard.process(frame).accepted]
    model = {k: v for k, v in track_bench.settings_for(algorithm, 'simple', fps, extra).items()
             if k in replay.model_keys(algorithm)}
    drawn = hashlib.sha1(repr(sorted(model.items())).encode())
    for index in kept:
        drawn.update(frames[index])
    made = drawn.hexdigest()[:12]
    path = Path(cache) / 'masks' / '{}_{}_{}_{}.pkl'.format(info['name'], info['seed'], algorithm, made)
    found = track_real.recorded_masks(path, algorithm, track_bench.settings_for(algorithm, 'simple', fps, extra), fps,
                                      lambda: [frames[index].copy() for index in kept])
    rows = []
    for tracker in trackers:
        with replay.replaying(algorithm, found):
            processor = eval_events.create_processor(algorithm, tracker, track_bench.settings_for(algorithm, tracker, fps, extra))
            alerts, costs, metrics = [], [], {}
            for number, index in enumerate(kept):
                begin = time.perf_counter()
                result = track_bench._process(processor, frames[index].copy(), number, index / fps)
                costs.append((time.perf_counter() - begin) * 1000.0)
                boxes = dict(zip(result['confirmed_ids'], result['confirmed_boxes'])) if 'confirmed_ids' in result else {}
                why = {int(d['id']): d.get('metrics', {}).get('reason') for d in processor.alert_details}
                alerts += [(index, boxes.get(number_), why.get(number_)) for number_ in result['new_tracks']]
                for key, value in (result.get('light') or {}).items():
                    metrics[key] = metrics.get(key, 0) + value
        row = {'what': what, 'clip': info['name'], 'seed': info['seed'], 'fps': fps, 'algorithm': algorithm,
               'tracker': tracker, 'rejected': len(frames) - len(kept), 'alerts': len(alerts), 'light': metrics,
               'reasons': [why for _index, _box, why in alerts], 'ms_p95': round(float(np.percentile(costs, 95)), 2),
               'when': [round(index / fps - info['start'], 2) for index, _box, _why in alerts]}
        if what == 'hand':
            first = next(index for index, box in enumerate(truth) if box is not None)
            hit = next((index for index, box, _why in alerts if box is not None and any(
                truth[at] is not None and missed.covers(box, truth[at]) for at in range(max(0, index - 2), index + 1))), None)
            row['delay_s'] = None if hit is None else round((hit - first) / fps, 3)
            row['false'] = sum(1 for index, _box, _why in alerts if index < first)
        rows.append(row)
    return rows


def tasks(what, fps, algorithms, trackers, extra, cache, seeds=(0, 1), look='usual'):
    out = []
    for kind in what:
        clips = obvious_scenes.hand_clips(fps) if kind == 'hand' else obvious_scenes.light_clips(
            fps, 'room' if kind == 'light_room' else 'street')
        if kind == 'hand' and look != 'usual':
            clips = [dict(how, look=look) for how in clips]
        out += [('hand' if kind == 'hand' else 'light', how, algorithm, tuple(trackers), extra, str(cache or CACHE))
                for algorithm in algorithms for how in clips if how['seed'] in seeds]
    return out


def table(rows):
    lines = ['| clips | model · tracker | clips | alerted / alerts | median delay s | longest s | frames thrown away | ms p95 |',
             '|---|---|---|---|---|---|---|---|']
    for what in dict.fromkeys(r['what'] for r in rows):
        for combo in dict.fromkeys((r['algorithm'], r['tracker'], r['fps']) for r in rows):
            mine = [r for r in rows if r['what'] == what and (r['algorithm'], r['tracker'], r['fps']) == combo]
            if not mine:
                continue
            if what == 'hand':
                delays = [r['delay_s'] for r in mine if r['delay_s'] is not None]
                cells = ['{} / {}'.format(len(delays), len(mine)),
                         '{:.2f}'.format(statistics.median(delays)) if delays else '-',
                         '{:.2f}'.format(max(delays)) if delays else '-']
            else:
                cells = [str(sum(r['alerts'] for r in mine)), '-', '-']
            lines.append('| {} {} fps | {} · {} | {} | {} | {} | {} |'.format(
                what, combo[2], combo[0], combo[1], len(mine), ' | '.join(cells), sum(r['rejected'] for r in mine),
                max(r['ms_p95'] for r in mine)))
    lost = [r for r in rows if r['what'] == 'hand' and r['delay_s'] is None]
    lines += ['missed: {} seed {} {} · {}'.format(r['clip'], r['seed'], r['algorithm'], r['tracker']) for r in lost]
    kinds = {}
    for r in rows:
        if r['what'] == 'light':
            key = (r['clip'].split('_')[1], r['algorithm'], r['tracker'])
            kinds[key] = kinds.get(key, 0) + r['alerts']
    if kinds:
        lines.append('light alerts: ' + ', '.join('{} {}·{} {}'.format(k[0], k[1], k[2], n) for k, n in sorted(kinds.items())))
    return '\n'.join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--what', default='hand,light', help='hand, light, light_room')
    p.add_argument('--fps', type=int, default=16)
    p.add_argument('--look', default='usual', choices=sorted(obvious_scenes.HAND_LOOKS), help='how the hand looks')
    p.add_argument('--seeds', default='0,1')
    p.add_argument('--algorithms', default=','.join(track_bench.ALGORITHMS))
    p.add_argument('--trackers', default=','.join(track_bench.TRACKERS))
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    p.add_argument('--cache', default=None)
    p.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument('--out', default=None)
    args = p.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    extra = {k: eval_events._parse_override(v) for k, v in (item.split('=', 1) for item in args.set)}
    begin = time.perf_counter()
    rows = track_bench.pooled(run_clip, tasks(args.what.split(','), args.fps, args.algorithms.split(','),
                                              args.trackers.split(','), extra, args.cache,
                                              tuple(int(s) for s in args.seeds.split(',')), args.look), args.workers)
    if args.out:
        Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
    print(table(rows))
    print('\n{} runs, {:.0f} s'.format(len(rows), time.perf_counter() - begin))
    return 0


if __name__ == '__main__':
    cv2.setNumThreads(1)
    sys.exit(main())
