"""Searcher (B5): random search plus local refinement, outer x inner.

Outer loop = model params (one model run per clip, masks recorded once);
inner loop = post-model params (replayed from the recorded masks, B3).
Each loop: trial 0 = defaults, then random samples, then one-step
neighbours of the current best (local refinement) until its budget is
spent.  Seeds are fixed: trial k of a run always draws the same params.

Resumable: every finished (outer, inner) trial is a line in results.jsonl;
a rerun skips finished trials (an outer trial whose inner loop is complete
is not recorded again).  Parallel: clips of a trial run in a process pool.

Frame cost: the p95 used for selection is measured isolated (single
process, default threading) on a timing probe for each outer candidate,
because pool workers contend for the CPU.

  python -m tools.opt.search --algorithm subsense --tracker simple --preset day \
      --split tune --outer 50 --inner 300 --workers 4 --out datasets/search/subsense_simple_day
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import logging
import pickle
import shutil
import time
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import cv2
import numpy as np

from params import default_settings
from tools.opt.evaluate import aggregate, load_gt, run_clip, score_clip
from tools.opt.objective import scalar_score, selection_key
from tools.opt.replay import recording, replaying
from tools.opt.spaces import load_space, neighbours, sample

LOG = logging.getLogger('search')
PROBE_FRAMES = 300            # per probe clip
PROBE_CLIPS = 2
WARMUP_FRAMES = 60          # discarded run before each timing probe
RANDOM_SHARE = 0.6            # [ПРИПУЩЕННЯ] share of each budget spent on random samples


# ------------------------------------------------------------------ storage

def save_masks(path, masks):
    payload = [None if m is None else (m.shape, m.dtype.str, zlib.compress(m.tobytes(), 1)) for m in masks]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'wb') as stream:
        pickle.dump(payload, stream, protocol=pickle.HIGHEST_PROTOCOL)


def load_masks(path):
    with open(path, 'rb') as stream:
        payload = pickle.load(stream)
    return [None if item is None else
            np.frombuffer(zlib.decompress(item[2]), dtype=np.dtype(item[1])).reshape(item[0]).copy()
            for item in payload]


def read_results(path):
    done = {}
    if Path(path).is_file():
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            if line.strip():
                record = json.loads(line)
                done[(record['outer'], record['inner'])] = record
    return done


# ------------------------------------------------------------------ workers

def _record_clip(task):
    row, clips_root, algorithm, tracker, settings, mask_path = task
    masks = []
    with recording(algorithm, masks):
        run = run_clip(row, clips_root, algorithm, tracker, settings)
    save_masks(Path(mask_path), masks)
    return row['clip'], run.apply_ms


def _replay_clip(task):
    row, clips_root, algorithm, tracker, settings, mask_path = task
    masks = load_masks(Path(mask_path))
    with replaying(algorithm, masks):
        run = run_clip(row, clips_root, algorithm, tracker, settings)
    score = score_clip(row, load_gt(row, clips_root), run)
    return score, run


def _direct_clip(task):
    row, clips_root, algorithm, tracker, settings = task
    run = run_clip(row, clips_root, algorithm, tracker, settings)
    return score_clip(row, load_gt(row, clips_root), run), run


def _init_worker(deterministic):
    # pybgs SuBSENSE reads its parameters from <app data>/config/SuBSENSE.xml;
    # the app guards that file with a thread lock only, so every pool
    # process gets its own directory.
    import os
    import tempfile
    folder = Path(tempfile.gettempdir()) / 'cvvcd_opt_worker_{}'.format(os.getpid())
    folder.mkdir(parents=True, exist_ok=True)
    os.environ['FRAMEGUARD_APP_DATA_DIR'] = str(folder)
    from tools.eval_events import configure_determinism
    configure_determinism(deterministic)


def _map(function, tasks, workers, deterministic=True):
    if workers <= 1:
        return [function(task) for task in tasks]
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                             initargs=(deterministic,)) as pool:
        return list(pool.map(function, tasks))


# ------------------------------------------------------------------ probe

def timing_profile(rows, clips_root, algorithm, tracker, settings, clips=PROBE_CLIPS, frames=PROBE_FRAMES):
    """Isolated per-frame p95 (ms) over the first frames of `clips` clips
    (None: all), overall and per clip.

    Runs with OpenCV's default thread count (timing runs are not
    deterministic-mode runs)."""
    previous = cv2.getNumThreads()
    cv2.setNumThreads(-1)
    times, by_clip = [], {}
    try:
        if rows:      # warm-up: the first run after start pays caches and clocks
            run_clip(rows[0], clips_root, algorithm, tracker, settings, max_frames=WARMUP_FRAMES)
        for row in rows[:clips]:
            run = run_clip(row, clips_root, algorithm, tracker, settings, max_frames=frames)
            kept = run.frame_ms[min(30, len(run.frame_ms) // 4):]     # skip start-up
            times.extend(kept)
            by_clip[row['clip']] = float(np.percentile(kept, 95)) if kept else float('nan')
    finally:
        cv2.setNumThreads(previous)
    return (float(np.percentile(times, 95)) if times else float('nan')), by_clip


def timing_probe(rows, clips_root, algorithm, tracker, settings, clips=PROBE_CLIPS, frames=PROBE_FRAMES):
    """Isolated per-frame p95 (ms) on the first frames of a few clips."""
    return timing_profile(rows, clips_root, algorithm, tracker, settings, clips, frames)[0]


# ------------------------------------------------------------------ search

class Budget:
    """Trial k -> params: defaults, random samples, then refinement."""

    def __init__(self, dims, total, seed, defaults):
        self.dims, self.total, self.seed, self.defaults = dims, total, seed, defaults
        self.random_until = max(1, int(round(total * RANDOM_SHARE)))

    def params(self, index, best, tried):
        if index == 0:
            return dict(self.defaults)
        if index < self.random_until or best is None:
            return sample(self.dims, np.random.default_rng([self.seed, index]))
        rng = np.random.default_rng([self.seed, index, 1])
        candidates = [c for c in neighbours(best, self.dims) if _key(c) not in tried]
        if not candidates:
            return sample(self.dims, rng)
        return candidates[int(rng.integers(len(candidates)))]


def _key(params):
    return json.dumps(params, sort_keys=True)


def run_search(rows, clips_root, algorithm, tracker, out_dir, n_outer, n_inner, seed=0, workers=1,
               preset='day'):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / 'results.jsonl'
    done = read_results(results_path)
    space = load_space(algorithm)
    inner_dims = dict(space['inner'], **space['inner_tracker'][tracker])
    defaults = default_settings()
    base = dict(defaults, **space['fixed'], tracker_type=tracker)
    outer_budget = Budget(space['outer'], n_outer, seed * 1000 + 1, {k: defaults[k] for k in space['outer']})
    inner_budget = Budget(inner_dims, n_inner, seed * 1000 + 2, {k: defaults[k] for k in inner_dims})

    def best_of(records):
        if not records:
            return None
        return min(records, key=lambda r: selection_key(_metrics(r)))

    outer_tried = set()
    for outer in range(n_outer):
        finished = [done[(o, i)] for (o, i) in done if o == outer]
        outer_records = [r for r in done.values()]
        best_outer = best_of(outer_records)
        outer_params = (finished[0]['outer_params'] if finished else
                        outer_budget.params(outer, best_outer and best_outer['outer_params'], outer_tried))
        outer_tried.add(_key(outer_params))
        if len(finished) >= n_inner:
            continue
        model_settings = dict(base, **outer_params)
        started = time.time()
        mask_dir = out_dir / 'masks' / str(outer)
        tasks = [(row, str(clips_root), algorithm, tracker, model_settings,
                  str(mask_dir / (row['clip'].replace('/', '_') + '.pkl'))) for row in rows]
        _map(_record_clip, tasks, workers)
        record_s = time.time() - started
        probe = timing_probe(rows, clips_root, algorithm, tracker, model_settings)
        inner_tried = {_key(r['inner_params']) for r in finished}
        for inner in range(n_inner):
            if (outer, inner) in done:
                continue
            best_inner = best_of([r for r in done.values() if r['outer'] == outer])
            inner_params = inner_budget.params(inner, best_inner and best_inner['inner_params'], inner_tried)
            inner_tried.add(_key(inner_params))
            settings = dict(model_settings, **inner_params)
            t0 = time.time()
            replayed = _map(_replay_clip, [t[:4] + (settings, t[5]) for t in tasks], workers)
            scores = [score for score, _ in replayed]
            runs = [run for _, run in replayed]
            summary, metrics = aggregate(scores, runs, '{}:{}'.format(outer, inner))
            summary['frame_ms_p95_probe'] = probe
            metrics.p95_ms = probe
            record = {
                'outer': outer, 'inner': inner, 'preset': preset, 'algorithm': algorithm,
                'tracker': tracker, 'outer_params': outer_params, 'inner_params': inner_params,
                'summary': summary, 'score': str(scalar_score(metrics)),
                'record_s': round(record_s, 1), 'inner_s': round(time.time() - t0, 1),
            }
            with results_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, default=float) + '\n')
            done[(outer, inner)] = record
        shutil.rmtree(mask_dir, ignore_errors=True)
    return best_of(list(done.values()))


def _metrics(record):
    from tools.opt.objective import Metrics
    s = record['summary']
    nan_to_zero = lambda v: 0.0 if v is None or v != v else v  # noqa: E731
    return Metrics(
        name='{}:{}'.format(record['outer'], record['inner']),
        p95_ms=s['frame_ms_p95_probe'],
        required_misses=s['required_misses'],
        desired_weighted=s['desired_weighted'],
        fa_per_hour_real=nan_to_zero(s['fa_per_hour_real']),
        fa_per_hour_synthetic=nan_to_zero(s['fa_per_hour_synthetic']),
        tta_p90_ms=s['tta_first_ms_p90'],
    )


def select_rows(labels_path, split, preset, robustness=False):
    rows = json.loads(Path(labels_path).read_text(encoding='utf-8'))
    night = preset == 'night'
    return [r for r in rows if r['split'] == split and bool(r['night']) == night
            and bool(r.get('robustness')) == robustness]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--algorithm', required=True, choices=('subsense', 'gsoc', 'mog2'))
    parser.add_argument('--tracker', default='simple', choices=('simple', 'ocsort'))
    parser.add_argument('--preset', default='day', choices=('day', 'night'))
    parser.add_argument('--split', default='tune', choices=('tune',))     # HOLDOUT/VALIDATION never tuned
    parser.add_argument('--labels', default='datasets/clips/labels.json')
    parser.add_argument('--outer', type=int, default=50)
    parser.add_argument('--inner', type=int, default=300)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    from tools.eval_events import configure_determinism
    configure_determinism(True)
    rows = select_rows(args.labels, args.split, args.preset)
    best = run_search(rows, Path(args.labels).parent, args.algorithm, args.tracker, args.out,
                      args.outer, args.inner, args.seed, args.workers, args.preset)
    print(json.dumps(best, indent=1, default=float))


if __name__ == '__main__':
    main()
