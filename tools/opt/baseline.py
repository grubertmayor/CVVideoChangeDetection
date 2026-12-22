"""Baseline (C): app defaults on VALIDATION and HOLDOUT, day and night.

For each algorithm x tracker x preset x split: B1 metrics (deterministic
evaluation), the selection outcome (objective.select_best per preset and
split), frame cost isolated (default threading, every clip of the split,
PROBE_FRAMES frames each) and under --live-sim at the clip FPS through the
app's reader path (15 FPS clips: the slowest one and one CDnet clip), and
the estimated search time per tracker (one outer trial = model recording
over TUNE + timing probe, one inner trial = replay over TUNE).

  python -m tools.opt.baseline --out datasets/baseline
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from params import default_settings
from tools.eval_events import configure_determinism
from tools.opt.evaluate import aggregate
from tools.opt.objective import select_best
from tools.opt.search import _map, _record_clip, _replay_clip, select_rows, timing_probe, timing_profile

LOG = logging.getLogger('baseline')
ALGORITHMS = ('subsense', 'gsoc', 'mog2')
TRACKERS = ('simple', 'ocsort')
PRESETS = ('day', 'night')
SPLITS = ('validation', 'holdout')
LIVE_SECONDS = 60.0          # at most this long per live clip
LIVE_FPS = 15.0              # live-sim only clips at the primary rate
LIVE_SKIP = 30               # start-up frames left out of the live stats
LIVE_SOURCES = ('cdnet', 'composite_day', 'composite_night', 'composite_nightneg')


@contextmanager
def _timing_mode():
    """Default OpenCV threading for timing, deterministic mode restored after."""
    configure_determinism(False)
    try:
        yield
    finally:
        configure_determinism(True)


def _write_records(path, records):
    """Rewrite baseline.jsonl atomically."""
    temporary = path.with_suffix('.tmp')
    temporary.write_text(''.join(json.dumps(r, default=float) + '\n' for r in records), encoding='utf-8')
    os.replace(temporary, path)


def read_records(path):
    """Records of baseline.jsonl; a truncated last line (interrupted append) is dropped."""
    records = []
    if not path.is_file():
        return records
    lines = [line for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    for number, line in enumerate(lines):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if number != len(lines) - 1:
                raise
            LOG.warning('dropping truncated last line of %s', path)
    return records


def _evaluate_direct(rows, clips_root, algorithm, tracker, settings, workers):
    from tools.opt.search import _direct_clip
    results = _map(_direct_clip, [(row, str(clips_root), algorithm, tracker, settings) for row in rows], workers)
    return aggregate([s for s, _ in results], [r for _, r in results], '{}/{}'.format(algorithm, tracker))[0]


def live_rows(rows, by_clip):
    """Clips for --live-sim: the slowest (isolated p95) 15 FPS video clip,
    then the first plain CDnet 15 FPS clip if it is another one."""
    video = [r for r in rows if r['source'] in LIVE_SOURCES and abs(float(r['fps']) - LIVE_FPS) < 0.01]
    chosen = []
    if video:
        chosen.append(max(video, key=lambda r: by_clip.get(r['clip'], float('-inf'))))
    real = [r for r in video if r['source'] == 'cdnet']
    if real and real[0] is not chosen[0]:
        chosen.append(real[0])
    return chosen


def _live(rows, clips_root, algorithm, tracker, settings):
    from tools.opt.live_sim import run_live
    frame_ms, latency, dropped = [], [], []
    for row in rows:
        run, stats = run_live(row, str(clips_root), algorithm, tracker, settings,
                              max_seconds=LIVE_SECONDS)
        frame_ms.extend(run.frame_ms[LIVE_SKIP:])
        latency.extend(stats['latency_ms'][LIVE_SKIP:])
        dropped.append(stats['dropped_share'])
    pct = lambda v, q: float(np.percentile(v, q)) if v else float('nan')  # noqa: E731
    return {'clips': [r['clip'] for r in rows],
            'frame_ms_p50': pct(frame_ms, 50), 'frame_ms_p95': pct(frame_ms, 95),
            'latency_ms_p95': pct(latency, 95), 'dropped_share': float(np.mean(dropped)) if dropped else float('nan')}


def _timing(summary, rows, clips_root, algorithm, tracker, settings, live):
    """Fill the isolated p95 (all clips) into summary; return live stats or None."""
    summary['frame_ms_p95_isolated'], summary['frame_ms_p95_isolated_by_clip'] = timing_profile(
        rows, clips_root, algorithm, tracker, settings, clips=None)
    if not live:
        return None
    return _live(live_rows(rows, summary['frame_ms_p95_isolated_by_clip']), clips_root, algorithm, tracker, settings)


def _reprobe(results_path, labels, clips_root, live):
    records = read_records(results_path)
    with _timing_mode():
        for record in records:
            settings = dict(default_settings(), tracker_type=record['tracker'])
            rows = select_rows(labels, record['split'], record['preset'])
            record['live'] = _timing(record['summary'], rows, clips_root, record['algorithm'], record['tracker'],
                                     settings, live)
            LOG.info('%s/%s %s %s reprobed: p95 %.1f ms', record['algorithm'], record['tracker'], record['preset'],
                     record['split'], record['summary']['frame_ms_p95_isolated'])
            _write_records(results_path, records)


def _trial_times(rows, clips_root, algorithm, tracker, settings, work_dir):
    """Seconds per frame for a model recording and for one replay (1 process,
    deterministic mode, the longest TUNE clip)."""
    row = max(rows, key=lambda r: r['eval_last'])
    mask = Path(work_dir) / 'trial_masks.pkl'
    task = (row, str(clips_root), algorithm, tracker, settings, str(mask))
    try:
        started = time.time()
        frames = len(_record_clip(task)[1])
        record_s = time.time() - started
        started = time.time()
        _replay_clip(task)
        replay_s = time.time() - started
    finally:
        mask.unlink(missing_ok=True)
    if frames == 0:
        raise ValueError('{} has no frames'.format(row['clip']))
    return record_s / frames, replay_s / frames


def _estimates(labels, clips_root, algorithms, trackers, out):
    """Per algorithm: TUNE frames, timing-probe seconds, per-tracker s/frame."""
    tune = select_rows(labels, 'tune', 'day') + select_rows(labels, 'tune', 'night')
    frames = sum(r['eval_last'] for r in tune)
    estimates = {}
    for algorithm in algorithms:
        entry = {'tune_frames': frames, 'trackers': {}}
        for tracker in trackers:
            settings = dict(default_settings(), tracker_type=tracker)
            record_spf, replay_spf = _trial_times(tune, clips_root, algorithm, tracker, settings, out)
            entry['trackers'][tracker] = {'record_s_per_frame': record_spf, 'replay_s_per_frame': replay_spf}
        settings = dict(default_settings(), tracker_type=trackers[0])
        with _timing_mode():
            started = time.time()
            timing_probe([r for r in tune if r['source'] == 'cdnet' and not r['night']], clips_root,
                         algorithm, trackers[0], settings)
            entry['probe_s'] = time.time() - started
        estimates[algorithm] = entry
    return estimates


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--labels', default='datasets/clips/labels.json')
    parser.add_argument('--out', default='datasets/baseline')
    parser.add_argument('--algorithms', default=','.join(ALGORITHMS))
    parser.add_argument('--trackers', default=','.join(TRACKERS))
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--no-live', action='store_true')
    parser.add_argument('--reprobe', action='store_true',
                        help='recompute only the isolated and live timing of the existing records')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    configure_determinism(True)
    clips_root = Path(args.labels).parent
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / 'baseline.jsonl'
    if args.reprobe:
        _reprobe(results_path, args.labels, clips_root, not args.no_live)
        return
    records = read_records(results_path)
    _write_records(results_path, records)          # drops a truncated last line before appending
    done = {(r['algorithm'], r['tracker'], r['preset'], r['split']) for r in records}
    for algorithm in args.algorithms.split(','):
        for tracker in args.trackers.split(','):
            settings = dict(default_settings(), tracker_type=tracker)
            for preset in PRESETS:
                for split in SPLITS:
                    if (algorithm, tracker, preset, split) in done:
                        continue
                    rows = select_rows(args.labels, split, preset)
                    if not rows:
                        continue
                    started = time.time()
                    summary = _evaluate_direct(rows, clips_root, algorithm, tracker, settings, args.workers)
                    with _timing_mode():
                        live = _timing(summary, rows, clips_root, algorithm, tracker, settings, not args.no_live)
                    record = {'algorithm': algorithm, 'tracker': tracker, 'preset': preset, 'split': split,
                              'summary': summary, 'live': live, 'seconds': round(time.time() - started, 1)}
                    with results_path.open('a', encoding='utf-8') as stream:
                        stream.write(json.dumps(record, default=float) + '\n')
                    LOG.info('%s/%s %s %s done in %.0f s', algorithm, tracker, preset, split, time.time() - started)
    # search-time estimate (TUNE, day + night); merged into earlier estimates
    times_path = out / 'trial_times.json'
    estimates = json.loads(times_path.read_text(encoding='utf-8')) if times_path.is_file() else {}
    estimates = {k: v for k, v in estimates.items() if 'trackers' in v}       # older layout
    estimates.update(_estimates(args.labels, clips_root, args.algorithms.split(','),
                                args.trackers.split(','), out))
    times_path.write_text(json.dumps(estimates, indent=1), encoding='utf-8')


def selection(records):
    """Best (algorithm, tracker) per preset and split under the selection rule."""
    from tools.opt.search import _metrics
    out = {}
    for preset in PRESETS:
        for split in SPLITS:
            chosen = [r for r in records if r['preset'] == preset and r['split'] == split]
            metrics = []
            for r in chosen:
                s = dict(r['summary'], frame_ms_p95_probe=r['summary']['frame_ms_p95_isolated'])
                m = _metrics({'summary': s, 'outer': r['algorithm'], 'inner': r['tracker']})
                metrics.append(m)
            best = select_best(metrics)
            out['{}/{}'.format(preset, split)] = None if best is None else best.name
    return out


if __name__ == '__main__':
    main()
