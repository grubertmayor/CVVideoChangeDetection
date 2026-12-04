"""Stage-1 search: background model + blur, per algorithm and preset.

  python -m tools.opt.stage_search --algorithm gsoc --preset day [--random 60] [--workers 4]

1. Trial 0 = app defaults, then RANDOM seeded random samples of the stage
   space; every trial runs on all TUNE clips of the preset (deterministic
   mode, one OpenCV thread per process; (trial, clip) tasks share one
   process pool, longest clips first).
2. The best PROBE_TOP by quality (rule without speed) get an isolated cost
   probe (model + blur p95, default threading); the rule with speed gives
   the top 3.
3. Local refinement: one-step neighbours of the top 3, re-rank, repeat
   while the top 3 changes (at most REFINE_ROUNDS rounds) [ПРИПУЩЕННЯ].
4. Every one-step neighbour of the final top 3 is evaluated (robustness:
   the worst neighbour under the rule); the top 3 and the defaults are
   evaluated on VALIDATION.
Resumable: trials are appended to datasets/stage_runs/stage1_<alg>_<preset>/trials.jsonl.
Result: tools/opt/results/stage1_<alg>_<preset>.json.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import datetime
import hashlib
import json
import logging
import math
import os
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import cv2
import numpy as np

from tools import eval_events
from tools.eval_events import configure_determinism, iter_frames
from tools.opt.mask_metrics import ClipScorer, aggregate
from tools.opt.object_masks import MaskReader
from tools.opt.search import _init_worker
from tools.opt.spaces import defaults_for, load_space, neighbours, sample
from tools.opt.stage1_data import LABELS, ROOT
from tools.opt.stage_rule import Candidate, budget_for, rank
from tools.opt.stages import RESULTS, STAGE1, mask_frames, result_path, stage_settings

LOG = logging.getLogger('stage_search')
RUNS = ROOT.parent / 'stage_runs'
SEED = 1000
RANDOM_TRIALS = 60
PROBE_TOP = 8                 # candidates probed for cost after each phase
REFINE_ROUNDS = 3
TOP_K = 3
PROBE_FRAMES = 300            # per probe clip, after PROBE_WARMUP frames
PROBE_WARMUP = 60


# ------------------------------------------------------------------ evaluation

def params_key(params):
    norm = {k: (round(v, 9) if isinstance(v, float) else v) for k, v in sorted(params.items())}
    return json.dumps(norm, sort_keys=True)


def select_rows(split, preset, labels=LABELS):
    rows = json.loads(Path(labels).read_text(encoding='utf-8'))
    return [r for r in rows if r['split'] == split and r['preset'] == preset]


def evaluate_clip(task):
    """Clip result of the stage-1 metric for one parameter set."""
    row, root, algorithm, settings = task
    reader = MaskReader(Path(root) / row['masks'])
    try:
        first = max(int(row['eval_first']), int(settings['warmup_frames']) + 1)
        scorer = ClipScorer(reader.instances, row['fps'], first, int(row['eval_last']))
        frames = iter_frames(Path(root) / row['clip'])
        for number, mask, _ in mask_frames(frames, algorithm, settings):
            labels = reader.frame(number)
            if mask is None:
                foreground = np.zeros(labels.shape, bool)
            else:
                if mask.shape != labels.shape:
                    raise ValueError('{}: mask {} != labels {}'.format(row['clip'], mask.shape, labels.shape))
                foreground = mask > 0
            scorer.add(number, foreground, labels)
    finally:
        reader.close()
    return scorer.result()


def _run_task(task):
    trial_key, row, root, algorithm, settings = task
    return trial_key, row['clip'], evaluate_clip((row, root, algorithm, settings))


def evaluate_batch(param_sets, rows, algorithm, workers, sink=None, root=ROOT):
    """{params key: summary} for every parameter set (all rows each).

    sink(key, params, summary, clip_results) is called as soon as a set is
    complete (resumability)."""
    pending = {params_key(p): p for p in param_sets}
    if not pending:
        return {}
    order = sorted(rows, key=lambda r: -(r['frames'] / r['fps']))
    tasks = [(key, row, str(root), algorithm, stage_settings(STAGE1, algorithm, params))
             for key, params in pending.items() for row in order]
    collected = {key: {} for key in pending}
    out = {}

    def done(key, clip, result):
        collected[key][clip] = result
        if len(collected[key]) == len(rows):
            results = [collected[key][r['clip']] for r in rows]
            out[key] = aggregate(results)
            if sink is not None:
                sink(key, pending[key], out[key], results)

    if workers <= 1:
        for task in tasks:
            done(*_run_task(task))
        return out
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(True,)) as pool:
        futures = [pool.submit(_run_task, task) for task in tasks]
        for future in as_completed(futures):
            done(*future.result())
    return out


def cost_probe(rows, algorithm, params, root=ROOT):
    """Isolated model + blur p95 (ms), default OpenCV threading."""
    settings = stage_settings(STAGE1, algorithm, params)
    previous_threads = cv2.getNumThreads()
    previous_mode = eval_events._deterministic
    configure_determinism(False)
    cv2.setNumThreads(-1)
    times = []
    try:
        probe_rows = [r for r in rows if r['source'] != 'procedural'] or rows
        runs = [(probe_rows[0], PROBE_WARMUP, False)] + [
            (row, int(settings['warmup_frames']) + PROBE_FRAMES, True) for row in probe_rows]
        for row, limit, keep in runs:
            stream = mask_frames(iter_frames(Path(root) / row['clip']), algorithm, settings)
            try:
                for _, (number, mask, ms) in zip(range(limit), stream):
                    if keep and mask is not None:
                        times.append(ms)
            finally:
                stream.close()
    finally:
        configure_determinism(previous_mode)
        cv2.setNumThreads(previous_threads)
    return float(np.percentile(times, 95)) if times else float('nan')


# ------------------------------------------------------------------ search state

class Run:
    def __init__(self, algorithm, preset, folder, root=ROOT, labels=LABELS):
        self.algorithm, self.preset = algorithm, preset
        self.root, self.labels = Path(root), Path(labels)
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.trials_path = self.folder / 'trials.jsonl'
        self.costs_path = self.folder / 'costs.json'
        self.batches_path = self.folder / 'batches.jsonl'      # wall seconds per evaluated batch
        self.trials = {}
        if self.trials_path.is_file():
            for line in self.trials_path.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning('dropping a truncated trial line')
                    continue
                self.trials[(record['split'], record['key'])] = record
        self.costs = json.loads(self.costs_path.read_text(encoding='utf-8')) if self.costs_path.is_file() else {}

    def record(self, split, phase):
        def sink(key, params, summary, clip_results):
            record = {'split': split, 'key': key, 'params': params, 'phase': phase, 'summary': summary,
                      'clips': [{k: v for k, v in r.items() if k != 'instances'} for r in clip_results],
                      'time': time.time()}
            self.trials[(split, key)] = record
            with self.trials_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, default=float) + '\n')
        return sink

    def evaluate(self, split, param_sets, rows, workers, phase):
        missing = [p for p in param_sets if (split, params_key(p)) not in self.trials]
        unique = list({params_key(p): p for p in missing}.values())
        if unique:
            started = time.time()
            evaluate_batch(unique, rows, self.algorithm, workers, self.record(split, phase), self.root)
            with self.batches_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'split': split, 'phase': phase, 'trials': len(unique),
                                         'workers': workers, 'seconds': time.time() - started}) + '\n')
            LOG.info('%s %s %s: %d trials in %.0f s', self.algorithm, self.preset, split, len(unique),
                     time.time() - started)
        return [self.trials[(split, params_key(p))] for p in param_sets]

    def cost(self, rows, params):
        key = params_key(params)
        if key not in self.costs:
            self.costs[key] = cost_probe(rows, self.algorithm, params, self.root)
            temporary = self.costs_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(self.costs, indent=1), encoding='utf-8')
            os.replace(temporary, self.costs_path)
        return self.costs[key]

    def candidates(self, keys, with_cost=True):
        return [Candidate(key, self.trials[('tune', key)]['summary'], self.costs.get(key) if with_cost else None)
                for key in sorted(keys)]

    def top(self, rows, keys, k=TOP_K):
        """Among ``keys`` (the trials the search has reached so far, so a
        resumed run takes the same path): probe the best PROBE_TOP by
        quality, then rank with speed."""
        for candidate in rank(self.candidates(keys, with_cost=False), PROBE_TOP):
            self.cost(rows, self.trials[('tune', candidate.name)]['params'])
        return rank([c for c in self.candidates(keys) if c.p95 is not None], k, budget_for(self.algorithm))


def search(algorithm, preset, workers=4, n_random=RANDOM_TRIALS, folder=None, seed=SEED,
           root=ROOT, labels=LABELS, results=RESULTS, dims=None):
    dims = dims or STAGE1.searched(algorithm)
    run = Run(algorithm, preset, folder or RUNS / 'stage1_{}_{}'.format(algorithm, preset), root, labels)
    tune = select_rows('tune', preset, labels)
    validation = select_rows('validation', preset, labels)
    if not tune or not validation:
        raise RuntimeError('no stage-1 rows for {}'.format(preset))
    defaults = defaults_for(dims)
    rng = np.random.default_rng(seed)
    randoms = [sample(dims, rng) for _ in range(n_random)]
    started = time.time()
    run.evaluate('tune', [defaults] + randoms, tune, workers, 'random')
    reached = {params_key(p) for p in [defaults] + randoms}
    top = run.top(tune, reached)
    for round_number in range(REFINE_ROUNDS):
        params = [run.trials[('tune', c.name)]['params'] for c in top]
        refine = [n for p in params for n in neighbours(p, dims)]
        run.evaluate('tune', refine, tune, workers, 'refine{}'.format(round_number + 1))
        reached |= {params_key(p) for p in refine}
        new_top = run.top(tune, reached)
        if [c.name for c in new_top] == [c.name for c in top]:
            top = new_top
            break
        top = new_top
    final = [run.trials[('tune', c.name)]['params'] for c in top]
    run.evaluate('tune', [n for p in final for n in neighbours(p, dims)], tune, workers, 'robustness')
    run.evaluate('validation', final + [defaults], validation, workers, 'validation')
    run.cost(tune, defaults)
    search_seconds = time.time() - started
    return write_result(run, dims, final, defaults, search_seconds, results)


def finalize(algorithm, preset, workers=4, folder=None, root=ROOT, labels=LABELS, results=RESULTS, dims=None):
    """Result file from the TUNE trials already computed (a stopped search):
    top 3 over all of them, no new TUNE trials; the top 3 and the defaults are
    evaluated on VALIDATION and cost-probed as in search()."""
    dims = dims or STAGE1.searched(algorithm)
    run = Run(algorithm, preset, folder or RUNS / 'stage1_{}_{}'.format(algorithm, preset), root, labels)
    tune = select_rows('tune', preset, labels)
    validation = select_rows('validation', preset, labels)
    defaults = defaults_for(dims)
    reached = {key for split, key in run.trials if split == 'tune'}
    if params_key(defaults) not in reached:
        raise RuntimeError('{} {}: the defaults were never evaluated on TUNE'.format(algorithm, preset))
    started = time.time()
    final = [run.trials[('tune', c.name)]['params'] for c in run.top(tune, reached)]
    run.evaluate('validation', final + [defaults], validation, workers, 'validation')
    run.cost(tune, defaults)
    seconds = sum(b['seconds'] for b in _batches(run) if b['split'] == 'tune') + time.time() - started
    return write_result(run, dims, final, defaults, seconds, results, finalized_from_trials=True)


# ------------------------------------------------------------------ result

def _summary(run, split, params):
    record = run.trials.get((split, params_key(params)))
    return None if record is None else record['summary']


def _worst_neighbour(run, params, dims):
    items = []
    for neighbour in neighbours(params, dims):
        record = run.trials.get(('tune', params_key(neighbour)))
        if record is not None:
            changed = {k: neighbour[k] for k in neighbour if neighbour[k] != params.get(k)}
            items.append((Candidate(record['key'], record['summary'], None), changed))
    if not items:
        return None
    order = rank([c for c, _ in items], len(items))
    worst = order[-1]
    changed = next(ch for c, ch in items if c is worst)
    return {'changed': changed, 'tune': worst.summary, 'neighbours': len(items)}


def _dataset_version(labels):
    return hashlib.sha1(Path(labels).read_bytes()).hexdigest()[:12]


def _commit():
    try:
        return subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as error:
        LOG.warning('git rev-parse failed: %s', error)
        return None


def write_result(run, dims, final, defaults, search_seconds, folder=RESULTS, **extra):
    tune_trials = [r for (s, _), r in run.trials.items() if s == 'tune']
    trial_seconds = _trial_seconds(run)
    result = {
        'stage': STAGE1.name, 'algorithm': run.algorithm, 'preset': run.preset,
        'dataset_version': _dataset_version(run.labels), 'commit': _commit(),
        'date': datetime.datetime.now().isoformat(timespec='seconds'),
        'searched_keys': sorted(dims), 'fixed': _fixed(run.algorithm),
        'defaults': {'params': defaults, 'tune': _summary(run, 'tune', defaults),
                     'validation': _summary(run, 'validation', defaults),
                     'p95_ms': run.costs.get(params_key(defaults))},
        'candidates': [{
            'params': params, 'tune': _summary(run, 'tune', params),
            'validation': _summary(run, 'validation', params),
            'p95_ms': run.costs.get(params_key(params)),
            'worst_neighbour': _worst_neighbour(run, params, dims),
        } for params in final],
        'trials': {'tune': len(tune_trials), 'validation': sum(1 for (s, _) in run.trials if s == 'validation'),
                   'probed': len(run.costs)},
        'seconds': {'search': round(search_seconds, 1), 'per_trial_wall': trial_seconds,
                    'evaluation_total': round(sum(b['seconds'] for b in _batches(run)), 1)},
        'speedup': _speedup(run),
    }
    result.update(extra)
    path = result_path(STAGE1.name, run.algorithm, run.preset, folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=1, default=float), encoding='utf-8')
    return result


def _fixed(algorithm):
    """Keys this stage holds fixed: the space's fixed keys, warm-up, disabled modules."""
    settings = stage_settings(STAGE1, algorithm, {})
    keys = list(load_space(algorithm)['fixed']) + ['warmup_frames'] + list(STAGE1.disabled)
    return {key: settings[key] for key in keys}


def _batches(run):
    if not run.batches_path.is_file():
        return []
    return [json.loads(line) for line in run.batches_path.read_text(encoding='utf-8').splitlines() if line.strip()]


def _trial_seconds(run):
    """Wall seconds per TUNE trial (pool of the run's workers), from the batch timings."""
    tune = [b for b in _batches(run) if b['split'] == 'tune']
    trials = sum(b['trials'] for b in tune)
    return round(sum(b['seconds'] for b in tune) / trials, 1) if trials else None


def _speedup(run):
    path = run.folder / 'speedup.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None


def speedup(algorithm, preset, workers, trials=4):
    """Wall time of one batch of ``trials`` trials (defaults + seeded random
    samples, as the search runs them) with 1 and with ``workers`` processes."""
    rows = select_rows('tune', preset)
    dims = STAGE1.searched(algorithm)
    rng = np.random.default_rng(SEED + 1)
    batch = [defaults_for(dims)] + [sample(dims, rng) for _ in range(trials - 1)]
    times = {}
    for count in (1, workers):
        configure_determinism(True)
        started = time.time()
        evaluate_batch(batch, rows, algorithm, count)
        times[count] = time.time() - started
    return {'workers': workers, 'trials': trials, 'seconds_1': round(times[1], 1),
            'seconds_n': round(times[workers], 1), 'speedup': round(times[1] / times[workers], 2)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--algorithm', required=True, choices=('gsoc', 'subsense', 'mog2'))
    parser.add_argument('--preset', required=True, choices=('day', 'night'))
    parser.add_argument('--random', type=int, default=RANDOM_TRIALS)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--speedup', action='store_true', help='only measure the pool speed-up')
    parser.add_argument('--finalize', action='store_true',
                        help='write the result from the TUNE trials already computed (no more search)')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    configure_determinism(True)
    if args.speedup:
        measured = speedup(args.algorithm, args.preset, args.workers)
        folder = RUNS / 'stage1_{}_{}'.format(args.algorithm, args.preset)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'speedup.json').write_text(json.dumps(measured), encoding='utf-8')
        print(json.dumps(measured))
        return
    if args.finalize:
        result = finalize(args.algorithm, args.preset, args.workers)
    else:
        result = search(args.algorithm, args.preset, args.workers, args.random)
    print(json.dumps({k: result[k] for k in ('algorithm', 'preset', 'trials', 'seconds')}))


if __name__ == '__main__':
    main()
