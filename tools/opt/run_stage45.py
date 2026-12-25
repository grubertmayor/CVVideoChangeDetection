"""Stages 4 and 5, unattended: tracker / confirmation / alerts, then joint
refinement, final choice, HOLDOUT check and candidate presets.

  python -m tools.opt.run_stage45 [--workers 4] [--only subsense:night] [--tiny]

All decisions follow fixed rules (tools/opt/event_rule.py); nothing asks.
Resumable: every finished evaluation (configuration x split x clip) and every
p95 measurement is appended to datasets/stage_runs/stage45/results.jsonl;
a restart replays the same decisions from the cache and runs only what is
missing.  A crash in one algorithm x preset is logged and the others go on.

Evaluation (event level, tools/opt/event_eval.py; GROUP misses select,
strict and short shown):
- configurations whose model keys equal a beam member's are REPLAYED from
  the recorded stage-1 masks (datasets/stage_runs/beam1): morphology, blobs,
  tracker, confirmation and alerts run for real;
- a configuration with changed model keys (stage 5) and every HOLDOUT
  evaluation run the whole pipeline (model included);
- modules switched off as in stages 1-3 (corruption filter, exposure guard,
  stabilization); confirmation windows scaled to the clip FPS (15).
Speed: whole-pipeline p95 MEASURED in the main process (no workers running)
on one TUNE composite clip: PROBE_WARMUP frames, then PROBE_FRAMES timed,
median of PROBE_REPEATS runs.  Above the hard limit (SuBSENSE 50 ms, GSOC
40 ms) a configuration is discarded.

Stage 4 per algorithm x preset, on the stage-3 carried combinations:
 p95 of every combination -> (a) tracker_type -> (b) confirmation axes
 (grid if the estimate fits, else coordinate-wise, 2 rounds) -> (c) alert
 axes -> beam drop rule on VALIDATION -> carry 2.
Stage 5: per carried config one coordinate-wise round, replay keys first
 (morphology open/close, blob_merge_distance, fill_ratio; min_area_px stays
 80), then the most influential model keys (stage-1 neighbour spread), full
 runs; a change is kept only if it improves by the rule.  Final = best of
 the refined configs on TUNE+VALIDATION; safety guard against
 presets/pre_optimization.json on VALIDATION; HOLDOUT once (finals and
 pre-optimization), never used to choose.
Edge values: a chosen value at the edge of its axis is extended one step
outward once (inside the PARAM_SPECS range) and kept only if it improves.
Time budgets: per phase the cost is estimated from measured rates (seconds
per frame, replay and full); over budget the run reduces (coordinate-wise
instead of grid, fewer rounds, one carried config, fewer model keys) and
logs each reduction.

Outputs: datasets/stage_runs/stage45.log, tools/opt/results/stage45_summary.json,
tools/opt/results/stage45_report.txt, presets/candidate_<alg>_<preset>.json.
params.py defaults are never changed.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import datetime
import itertools
import json
import logging
import math
import re
import statistics
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import cv2
import numpy as np

from params import PARAM_SPECS, default_settings
from tools import eval_events
from tools.eval_events import configure_determinism, create_processor, iter_frames
from tools.opt import event_rule
from tools.opt.event_eval import gt_roi, histogram, json_gt, mask_gt, roi_mask, score, summarize
from tools.opt.event_rule import Option
from tools.opt.replay import replay_processor
from tools.opt.search import _init_worker, load_masks
from tools.opt.spaces import load_space, neighbours as space_neighbours
from tools.opt.stage1_beam import BEAM_RUNS, mask_path
from tools.opt.stage1_data import LABELS, ROOT
from tools.opt.stage3_blobs import ALLOWED_DISTANCES, SELECTED_MIN_AREA
from tools.opt.stage_rule import budget_for
from tools.opt.stage_search import RUNS, _commit, params_key, select_rows
from tools.opt.stages import (BLOB_FILL, MORPH_CLOSE, MORPH_OPEN, RESULTS, STAGE1, STAGE3, current_keys,
                             morph_params)

LOG = logging.getLogger('stage45')
REPO = Path(__file__).resolve().parents[2]
RUN_DIR = RUNS / 'stage45'
LOG_FILE = RUNS / 'stage45.log'
CLIPS_ROOT = ROOT.parent / 'clips'
CLIPS_LABELS = CLIPS_ROOT / 'labels.json'
PRE_OPTIMIZATION = REPO / 'presets' / 'pre_optimization.json'
PRESETS_DIR = REPO / 'presets'
COMBOS = (('subsense', 'day'), ('subsense', 'night'), ('gsoc', 'day'), ('gsoc', 'night'))
DISABLED = dict(STAGE3.disabled)

STAGE4_BUDGET_S = 3 * 3600
STAGE5_BUDGET_S = 3 * 3600
TOTAL_BUDGET_S = 7 * 3600
CARRY = 2                        # user decision
VALIDATE_TOP = 4                 # ranked configs checked on VALIDATION for the beam drop rule [ПРИПУЩЕННЯ]
PROBE_FRAMES = 300               # [ПРИПУЩЕННЯ] as the stage-1 cost probe
PROBE_WARMUP = 60
PROBE_REPEATS = 3                # median of 3 runs, as stage 1
SEARCH_SHARE = {'confirmation': 0.6, 'alerts': 0.8}   # share of the time left per step [ПРИПУЩЕННЯ]
FAILURE_TRACEBACKS = 5           # full tracebacks logged per run, then one line per FAILURE_EVERY
FAILURE_EVERY = 50
DEFAULT_RATES = {'replay': 0.0025, 'full_subsense': 0.012, 'full_gsoc': 0.008}   # wall s per frame, 4 workers [ПРИПУЩЕННЯ]

# Stage 4 axes: 3 values around the current ones [ПРИПУЩЕННЯ].  Window pairs are in 25-FPS
# frames (scaled to the clip FPS): (4, 16) confirms within 3..10 frames at 15 FPS.
CONFIRM_AXES = {
    'tracker_shift_w100': (0.2, 0.28, 0.4),       # S13 T2: windows in seconds; the old keys do nothing any more
    'tracker_t_w100': (10.0, 14.0, 18.0),
    'tracker_straight_w100': (0.86, 0.92, 0.96),
    'tracker_max_age': (10, 15, 25),
}
ALERT_AXES = {'alert_cooldown_s': (0.0, 0.1, 0.5), 'alert_dedup_iou': (0.2, 0.3, 0.5)}
TRACKERS = ('simple', 'ocsort')
# Stage 5 replay axes (one grid step either side) and the model keys per round
EFFECTIVE_OPEN = tuple(v for v in MORPH_OPEN if v != 1)
REPLAY_AXES = {'morph_open_size': EFFECTIVE_OPEN, 'morph_close_size': MORPH_CLOSE,
               'blob_merge_distance': ALLOWED_DISTANCES, 'fill_ratio': BLOB_FILL}
MODEL_KEYS_PER_ROUND = 3         # most influential model keys refined per config [ПРИПУЩЕННЯ]
_CREDENTIALS = re.compile(r'(rtsp[s]?://)[^/@\s]+@', re.IGNORECASE)


class MaskCredentials(logging.Filter):
    def filter(self, record):
        record.msg = _CREDENTIALS.sub(r'\1***@', str(record.msg))
        if record.args:
            record.args = tuple(_CREDENTIALS.sub(r'\1***@', a) if isinstance(a, str) else a for a in record.args)
        return True


# ------------------------------------------------------------------ settings

def expand(params):
    """Flat stage keys: the window pair and morphology copies."""
    out = dict(params)
    window = out.pop('tracker_stat_window', None)
    if window is not None:
        out['tracker_stat_window_min'], out['tracker_stat_window_max'] = int(window[0]), int(window[1])
    return out


def settings_for(algorithm, params):
    settings = dict(default_settings())
    for layer in (load_space(algorithm)['fixed'], expand(params), DISABLED):
        settings.update(current_keys(layer))
    return settings


def pre_optimization(algorithm):
    """Pre-optimization defaults (one file for every algorithm; settings_for()
    renames the old min_area to min_area_px unscaled: the evaluation clips are
    not downscaled)."""
    from tools.presets import read_preset
    values, _ = read_preset(PRE_OPTIMIZATION)
    values = {k: v for k, v in values.items() if k != 'algorithm'}
    return values


def config_key(config):
    return params_key({'member': config['member'], 'full': bool(config.get('full')), **config['params']})


# ------------------------------------------------------------------ worker side

def _alerts(processor, result, number):
    out = []
    boxes = {}
    for detail in (result.get('alert_details') or getattr(processor, 'alert_details', None) or []):
        if detail.get('frame', number) == number and detail.get('box') is not None:
            boxes[int(detail.get('id', -1))] = tuple(float(v) for v in detail['box'][:4])
    confirmed = getattr(processor, 'confirmed_tracks', {}) or {}
    for track_id in sorted(int(i) for i in result.get('new_tracks', [])):
        box = boxes.get(track_id) or confirmed.get(track_id)
        out.append((number, track_id, None if box is None else tuple(float(v) for v in box[:4])))
    return out


def _prepare(processor, fps):
    processor.set_roi_zones([])
    if hasattr(processor, 'set_capture_fps'):
        processor.set_capture_fps(fps)


def _post_ms(timings):
    return sum(float(v) for k, v in timings.items() if k not in ('apply', 'blur'))


def run_replay(algorithm, settings, raw, fps):
    processor, check = replay_processor(algorithm, settings, raw, tracker=settings['tracker_type'])
    _prepare(processor, fps)
    stand_in = np.zeros(next(m.shape for m in raw if m is not None)[:2] + (3,), np.uint8)
    alerts, post = [], []
    for number in range(1, len(raw) + 1):
        result = processor.process_frame(stand_in, use_artifact_filter=False, frame_idx=number)
        alerts.extend(_alerts(processor, result, number))
        post.append(_post_ms(result.get('timings') or {}))
    check()
    return alerts, post, []


def run_full(algorithm, settings, path, fps):
    processor = create_processor(algorithm, settings['tracker_type'], settings)
    _prepare(processor, fps)
    alerts, post, frame_ms = [], [], []
    for number, frame in enumerate(iter_frames(path), start=1):
        started = time.perf_counter()
        result = processor.process_frame(frame, use_artifact_filter=False, frame_idx=number)
        frame_ms.append((time.perf_counter() - started) * 1000.0)
        alerts.extend(_alerts(processor, result, number))
        post.append(_post_ms(result.get('timings') or {}))
    return alerts, post, frame_ms


def _ground_truth(row, root, gt_cache):
    if row.get('masks'):
        gt = mask_gt(row, root, gt_cache)
        return gt, gt_roi(gt)
    return json_gt(row, root, gt_cache), roi_mask(row, root)


def _task(task):
    """[(key, clip result)] for one clip and one or more configurations."""
    kind, algorithm, row, root, gt_cache, mask_file, items = task
    gt, roi = _ground_truth(row, root, gt_cache)
    raw = load_masks(Path(mask_file)) if kind == 'replay' else None
    out = []
    for key, settings in items:
        started = time.time()
        if kind == 'replay':
            alerts, post, frame_ms = run_replay(algorithm, settings, raw, float(row['fps']))
        else:
            alerts, post, frame_ms = run_full(algorithm, settings, Path(root) / row['clip'], float(row['fps']))
        result = score(row, gt, alerts, int(settings['blob_merge_distance']), roi)
        result.update(track_hist=histogram(post), frame_hist=histogram(frame_ms), frames=len(post),
                      seconds=time.time() - started)
        out.append((key, result))
    return out


# ------------------------------------------------------------------ cache and budget

class Deadline:
    def __init__(self, seconds):
        self.end = time.time() + seconds

    def left(self):
        return self.end - time.time()


class Store:
    """Append-only results file; resumes on restart."""

    def __init__(self, path):
        self.path = Path(path)
        self.clips = {}
        self.p95 = {}
        self.rates = {}
        self._started = None
        if self.path.is_file():
            text = self.path.read_text(encoding='utf-8')
            if text and not text.endswith(chr(10)):       # a crash mid-write: end the broken line
                with self.path.open('a', encoding='utf-8') as stream:
                    stream.write(chr(10))
            for line in text.splitlines():
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning('skipping a damaged results line (%d chars)', len(line))
                    continue
                self._take(record)

    def _take(self, record):
        if record['type'] == 'clip':
            self.clips[(record['key'], record['split'], record['clip'])] = record['result']
        elif record['type'] == 'p95':
            self.p95[record['key']] = record['p95']
        elif record['type'] == 'start':
            self._started = self._started or record['time']
        elif record['type'] == 'rate':
            self.rates[record['mode']] = record['seconds_per_frame']

    def started(self):
        """Time of the first start (budgets survive a restart)."""
        if self._started is None:
            self.add({'type': 'start', 'time': time.time()})
        return self._started

    def add(self, record):
        self._take(record)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record) + '\n')


# ------------------------------------------------------------------ orchestrator

class Runner:
    def __init__(self, workers=4, run_dir=RUN_DIR, root=ROOT, labels=LABELS, clips_root=CLIPS_ROOT,
                 clips_labels=CLIPS_LABELS, beam=BEAM_RUNS, results=RESULTS, presets=PRESETS_DIR, inputs=RESULTS,
                 tiny=False, budgets=(STAGE4_BUDGET_S, STAGE5_BUDGET_S)):
        self.workers = workers
        self.run_dir = Path(run_dir)
        self.root, self.labels = Path(root), Path(labels)
        self.clips_root, self.clips_labels = Path(clips_root), Path(clips_labels)
        self.beam, self.results, self.presets = Path(beam), Path(results), Path(presets)
        self.inputs = Path(inputs)            # stage-1 and stage-3 result files
        self.tiny = tiny
        self.budgets = budgets
        self.store = Store(self.run_dir / 'results.jsonl')
        self.gt_cache = self.run_dir / 'gt'
        self.summary = {'started': _now(), 'workers': workers, 'tiny': tiny, 'combos': {}}
        self.failures = 0

    # ---- rows
    def rows(self, split, preset):
        if split == 'holdout':
            rows = json.loads(self.clips_labels.read_text(encoding='utf-8'))
            rows = [r for r in rows if r['split'] == 'holdout' and not r.get('robustness')
                    and bool(r.get('night')) == (preset == 'night')]
        else:
            rows = select_rows(split, preset, self.labels)
        if self.tiny:
            rows = sorted(rows, key=lambda r: r.get('frames', 10 ** 6))[:2]
        return rows

    def frames(self, rows):
        return sum(int(r.get('frames') or (int(r['eval_last']) + 1)) for r in rows)

    # ---- evaluation
    def evaluate(self, algorithm, configs, split, preset, note=''):
        """{config key: summary}; runs what the cache lacks."""
        rows = self.rows(split, preset)
        holdout = split == 'holdout'
        root = self.clips_root if holdout else self.root
        tasks, replay_frames, full_frames = [], 0, 0
        for row in rows:
            replay_items = {}
            for config in configs:
                key = config_key(config)
                if (key, split, row['clip']) in self.store.clips:
                    continue
                settings = settings_for(algorithm, config['params'])
                if config.get('full') or holdout:
                    tasks.append(('full', algorithm, row, str(root), str(self.gt_cache), None, [(key, settings)]))
                    full_frames += self.frames([row])
                else:
                    replay_items.setdefault(config['member'], []).append((key, settings))
            for member, items in replay_items.items():
                path = mask_path(self.beam / '{}_{}'.format(algorithm, preset), member, split, row)
                tasks.append(('replay', algorithm, row, str(root), str(self.gt_cache), str(path), items))
                replay_frames += self.frames([row]) * len(items)
        if tasks:
            started = time.time()
            LOG.info('%s %s %s: %d configs, %d tasks (%d replay frames, %d full frames) %s',
                     algorithm, preset, split, len(configs), len(tasks), replay_frames, full_frames, note)
            self._run(tasks, split)
            seconds = time.time() - started
            if replay_frames and not full_frames:
                self.store.add({'type': 'rate', 'mode': 'replay', 'seconds_per_frame': seconds / replay_frames})
            elif full_frames and not replay_frames:
                self.store.add({'type': 'rate', 'mode': 'full_' + algorithm,
                                'seconds_per_frame': seconds / full_frames})
            LOG.info('  done in %.0f s', seconds)
        out = {}
        for config in configs:
            key = config_key(config)
            clips = [self.store.clips.get((key, split, r['clip'])) for r in rows]
            if any(c is None for c in clips):
                LOG.error('%s: %d clip results missing on %s; configuration excluded', config['name'],
                          sum(c is None for c in clips), split)
                continue
            out[key] = summarize(clips)
        return out

    def _run(self, tasks, split):
        tasks.sort(key=lambda t: -self.frames([t[2]]) * len(t[6]))

        def keep(results, task):
            for key, result in results:
                self.store.add({'type': 'clip', 'key': key, 'split': split, 'clip': task[2]['clip'],
                                'result': result})

        if self.workers <= 1:
            for task in tasks:
                try:
                    keep(_task(task), task)
                except Exception:
                    self.task_failed(task)
            return
        with ProcessPoolExecutor(max_workers=self.workers, initializer=_init_worker, initargs=(True,)) as pool:
            futures = {pool.submit(_task, task): task for task in tasks}
            for future in as_completed(futures):
                task = futures[future]
                try:
                    keep(future.result(), task)
                except BrokenProcessPool:
                    raise
                except Exception:
                    self.task_failed(task)

    def task_failed(self, task):
        """Rate-limited: full tracebacks for the first failures, then a count."""
        self.failures += 1
        if self.failures <= FAILURE_TRACEBACKS:
            LOG.error('task failed (%s %s): %s', task[1], task[2]['clip'], traceback.format_exc(limit=3))
        elif self.failures % FAILURE_EVERY == 0:
            LOG.error('%d tasks failed so far (last: %s %s)', self.failures, task[1], task[2]['clip'])

    def rate(self, mode):
        return self.store.rates.get(mode, DEFAULT_RATES.get(mode, 0.01))

    def estimate(self, algorithm, preset, n_replay=0, n_full=0, splits=('tune',)):
        frames = sum(self.frames(self.rows(s, preset)) for s in splits)
        return frames * (n_replay * self.rate('replay') + n_full * self.rate('full_' + algorithm))

    # ---- speed
    def p95(self, algorithm, preset, config):
        """Measured whole-pipeline p95 (ms), cached."""
        key = config_key(config)
        if key in self.store.p95:
            return self.store.p95[key]
        rows = [r for r in self.rows('tune', preset) if r['source'].startswith('stage1_')] or self.rows('tune', preset)
        row = max(rows, key=lambda r: int(r.get('frames') or 0))
        settings = settings_for(algorithm, config['params'])
        start = max(1, int(row['eval_first']) - PROBE_WARMUP)
        frames = PROBE_FRAMES if not self.tiny else 30
        runs = []
        previous_threads, previous_mode = cv2.getNumThreads(), eval_events._deterministic
        configure_determinism(False)
        cv2.setNumThreads(-1)
        try:
            for _ in range(PROBE_REPEATS):
                processor = create_processor(algorithm, settings['tracker_type'], settings)
                _prepare(processor, float(row['fps']))
                times = []
                for number, frame in enumerate(iter_frames(self.root / row['clip']), start=1):
                    if number < start:
                        continue
                    if number >= start + PROBE_WARMUP + frames:
                        break
                    started = time.perf_counter()
                    processor.process_frame(frame, use_artifact_filter=False, frame_idx=number)
                    if number >= start + PROBE_WARMUP:
                        times.append((time.perf_counter() - started) * 1000.0)
                if not times:
                    raise RuntimeError('p95 probe: no frames timed in {}'.format(row['clip']))
                runs.append(float(np.percentile(times, 95)))
        finally:
            configure_determinism(previous_mode)
            cv2.setNumThreads(previous_threads)
        value = statistics.median(runs)
        self.store.add({'type': 'p95', 'key': key, 'p95': value, 'runs': runs, 'clip': row['clip']})
        LOG.info('p95 %s %s %s: %.1f ms (runs %s)', algorithm, preset, config['name'], value,
                 ', '.join('{:.1f}'.format(r) for r in runs))
        return value

    # ---- options and ranking
    def options(self, algorithm, preset, configs, split='tune', with_p95=False, worst=None):
        summaries = self.evaluate(algorithm, configs, split, preset)
        out = []
        for config in configs:
            summary = summaries.get(config_key(config))
            if summary is None:
                continue
            p95 = self.p95(algorithm, preset, config) if with_p95 else config.get('p95')
            out.append(Option(config['name'], summary, p95, (worst or {}).get(config['name']), config))
        return out

    def drop_and_carry(self, algorithm, preset, ranked, k, log):
        """Beam drop rule on VALIDATION over the top VALIDATE_TOP, then the first k kept."""
        top = ranked[:VALIDATE_TOP]
        validation = self.evaluate(algorithm, [o.payload for o in top], 'validation', preset)
        tune = {o.name: o.summary for o in top if config_key(o.payload) in validation}
        val = {o.name: validation[config_key(o.payload)] for o in top if config_key(o.payload) in validation}
        dropped = event_rule.drop_beyond(tune, val) if tune else set()
        if dropped:
            log.append('dropped by the beam rule (worse on required on TUNE and VALIDATION): {}'.format(
                ', '.join(sorted(dropped))))
        kept = [o for o in ranked if o.name not in dropped][:k]
        return kept, val

    # ---- stage 4
    def stage3_configs(self, algorithm, preset):
        data = json.loads((self.inputs / 'stage3_{}_{}.json'.format(algorithm, preset)).read_text(encoding='utf-8'))
        out = []
        for c in data['candidates']:
            params = dict(current_keys(c['params']))
            params['min_area_px'] = SELECTED_MIN_AREA
            out.append({'name': '{}_d{}_f{}'.format(c['combo'], c['blob_merge_distance'], c['fill_ratio']),
                        'member': c['member'], 'params': params})
        return out

    def stage4(self, algorithm, preset, deadline, record):
        log = record.setdefault('log', [])
        budget = budget_for(algorithm)
        base = self.stage3_configs(algorithm, preset)
        for config in base:
            config['params'].setdefault('tracker_type', 'simple')
        record['stage3'] = []
        allowed = []
        for config in base:
            p95 = self.p95(algorithm, preset, config)
            record['stage3'].append({'name': config['name'], 'p95_ms': p95})
            if p95 > budget.hard_ms:
                log.append('stage-3 combination {} discarded: measured p95 {:.1f} ms > {} ms'.format(
                    config['name'], p95, budget.hard_ms))
            else:
                allowed.append(config)
        if not allowed:
            raise RuntimeError('no stage-3 combination within the speed limit')
        # (a) tracker type
        configs = [self.variant(c, {'tracker_type': t}, '{}_{}'.format(c['name'], t)) for c in allowed for t in TRACKERS]
        estimate = self.estimate(algorithm, preset, n_replay=len(configs))
        LOG.info('%s %s stage 4a: %d configs, estimate %.0f s, left %.0f s', algorithm, preset, len(configs),
                 estimate, deadline.left())
        options = self.options(algorithm, preset, configs, with_p95=True)
        ranked = event_rule.rank(options, algorithm)
        if not ranked:
            raise RuntimeError('no tracker configuration within the speed limit')
        record['tracker'] = [self.brief(o) for o in options]
        carried = [o.payload for o in ranked[:CARRY]]
        # (b) confirmation, (c) alerts
        carried = self.search_axes(algorithm, preset, carried, CONFIRM_AXES, 'confirmation', deadline, record, rounds=2)
        carried = self.search_axes(algorithm, preset, carried, ALERT_AXES, 'alerts', deadline, record, rounds=1)
        options = self.options(algorithm, preset, carried, with_p95=True)
        ranked = event_rule.rank(options, algorithm)
        kept, _ = self.drop_and_carry(algorithm, preset, ranked, CARRY, log)
        record['stage4_carried'] = [self.brief(o) for o in kept]
        return [o.payload for o in kept]

    def variant(self, config, change, name):
        return dict(config, name=name, params=dict(config['params'], **change))

    def brief(self, option):
        return {'name': option.name, 'params': option.payload['params'], 'p95_ms': option.p95,
                'tune': _short(option.summary)}

    def search_axes(self, algorithm, preset, carried, axes, label, deadline, record, rounds):
        """Grid if the estimate fits the time share, else coordinate-wise; per carried config."""
        log = record.setdefault('log', [])
        grid_size = 1
        for values in axes.values():
            grid_size *= len(values)
        coordinate = sum(len(v) - 1 for v in axes.values()) * rounds
        share = deadline.left() * SEARCH_SHARE[label]
        grid_cost = self.estimate(algorithm, preset, n_replay=grid_size * len(carried))
        coord_cost = self.estimate(algorithm, preset, n_replay=coordinate * len(carried))
        mode = 'grid' if grid_cost <= share else 'coordinate'
        if mode == 'coordinate':
            log.append('{}: grid {} configs x {} estimated {:.0f} s > share {:.0f} s -> coordinate-wise, {} rounds'
                       .format(label, grid_size, len(carried), grid_cost, share, rounds))
            if coord_cost > share and len(carried) > 1:
                carried = carried[:1]
                log.append('{}: coordinate-wise estimate {:.0f} s > share -> one carried config'.format(label, coord_cost))
            if self.estimate(algorithm, preset, n_replay=coordinate) > share and rounds > 1:
                rounds = 1
                log.append('{}: one coordinate round only (time)'.format(label))
        LOG.info('%s %s %s: %s, %d carried, left %.0f s', algorithm, preset, label, mode, len(carried), deadline.left())
        out, edges = [], record.setdefault('edges', [])
        for config in carried:
            if mode == 'grid':
                chosen = self.grid(algorithm, preset, config, axes)
            else:
                chosen = self.coordinate(algorithm, preset, config, axes, rounds, deadline)
            chosen, flags = self.extend_edges(algorithm, preset, chosen, axes, deadline)
            edges.extend(flags)
            out.append(self.within_limit(algorithm, preset, chosen, config, label, log))
        record.setdefault('modes', {})[label] = mode
        return out

    def within_limit(self, algorithm, preset, chosen, previous, label, log):
        """chosen if its measured p95 is within the hard limit, else previous (logged)."""
        if chosen is previous:
            return chosen
        p95 = self.p95(algorithm, preset, chosen)
        if p95 <= budget_for(algorithm).hard_ms:
            return chosen
        log.append('{}: {} reverted, measured p95 {:.1f} ms > {} ms'.format(
            label, chosen['name'], p95, budget_for(algorithm).hard_ms))
        return previous

    def axis_value(self, config, axis):
        params = config['params']
        if axis == 'tracker_stat_window':
            if 'tracker_stat_window' in params:
                return tuple(params['tracker_stat_window'])
            spec_min, spec_max = PARAM_SPECS['tracker_stat_window_min'].default, PARAM_SPECS['tracker_stat_window_max'].default
            return (params.get('tracker_stat_window_min', spec_min), params.get('tracker_stat_window_max', spec_max))
        return params.get(axis, PARAM_SPECS[axis].default if axis in PARAM_SPECS else None)

    def set_axis(self, config, axis, value):
        value = list(value) if isinstance(value, tuple) else value
        rest = [p for p in config['name'].split('|')[1:] if not p.startswith(axis + '=')]
        name = '|'.join([config['name'].split('|')[0]] + rest + ['{}={}'.format(axis, value)])
        change = {axis: value}
        if axis in ('morph_open_size', 'morph_close_size'):      # open and close travel as one pair
            open_size = value if axis == 'morph_open_size' else config['params'].get('morph_open_size', 0)
            close_size = value if axis == 'morph_close_size' else config['params'].get('morph_close_size', 0)
            change = morph_params(open_size, close_size)
        return self.variant(config, change, name)

    def grid(self, algorithm, preset, config, axes):
        names = list(axes)
        configs = [config]
        for values in itertools.product(*(axes[n] for n in names)):
            c = config
            for n, v in zip(names, values):
                c = self.set_axis(c, n, v)
            configs.append(c)
        options = self.options(algorithm, preset, configs)
        neighbours = self.worst_neighbours(options, axes, algorithm)
        for o in options:
            o.worst = neighbours.get(o.name)
        return event_rule.best(options, algorithm).payload

    def worst_neighbours(self, options, axes, algorithm):
        """{name: worst one-step neighbour summary} inside the evaluated set."""
        by_values = {}
        for o in options:
            by_values[tuple(_norm(self.axis_value(o.payload, a)) for a in axes)] = o
        out = {}
        names = list(axes)
        for values, option in by_values.items():
            found = []
            for i, axis in enumerate(names):
                grid = [_norm(v) for v in axes[axis]]
                if values[i] not in grid:
                    continue
                j = grid.index(values[i])
                for k in (j - 1, j + 1):
                    if 0 <= k < len(grid):
                        other = by_values.get(values[:i] + (grid[k],) + values[i + 1:])
                        if other is not None:
                            found.append(other)
            if found:
                worst = event_rule.rank(found, algorithm)[-1]
                out[option.name] = worst.summary
        return out

    def coordinate(self, algorithm, preset, config, axes, rounds, deadline=None):
        current = config
        for _ in range(rounds):
            changed = False
            for axis, values in axes.items():
                if deadline is not None and deadline.left() <= 0:
                    LOG.warning('coordinate search stopped at %s: time budget', axis)
                    return current
                configs = [current] + [self.set_axis(current, axis, v) for v in values
                                       if _norm(v) != _norm(self.axis_value(current, axis))]
                options = self.options(algorithm, preset, configs)
                best = event_rule.best(options, algorithm)
                incumbent = next((o for o in options if o.payload is current), None)
                if best is not None and incumbent is not None and best.payload is not current \
                        and improves(best.summary, incumbent.summary):
                    current, changed = best.payload, True
            if not changed:
                break
        return current

    def extend_edges(self, algorithm, preset, config, axes, deadline):
        flags = []
        for axis, values in axes.items():
            value = _norm(self.axis_value(config, axis))
            grid = [_norm(v) for v in values]
            if value not in (grid[0], grid[-1]) or len(grid) < 2:
                continue
            low = value == grid[0]
            step = [a - b for a, b in zip(_as_tuple(grid[1]), _as_tuple(grid[0]))] if low else \
                [a - b for a, b in zip(_as_tuple(grid[-1]), _as_tuple(grid[-2]))]
            outward = tuple(v - s if low else v + s for v, s in zip(_as_tuple(value), step))
            flag = {'config': config['name'].split('|')[0], 'axis': axis, 'value': _plain(value), 'side': 'low' if low else 'high'}
            if not _in_range(axis, outward):
                flag['extended'] = 'outside the parameter range'
                flags.append(flag)
                continue
            if deadline.left() <= 0:
                flag['extended'] = 'skipped: time budget'
                flags.append(flag)
                continue
            new_value = _plain(outward if len(outward) > 1 else outward[0])
            candidate = self.set_axis(config, axis, new_value)
            options = self.options(algorithm, preset, [config, candidate])
            current = next((o for o in options if o.payload is config), None)
            other = next((o for o in options if o.payload is candidate), None)
            if current is not None and other is not None and improves(other.summary, current.summary):
                config = candidate
                flag['extended'] = 'kept {}'.format(new_value)
            else:
                flag['extended'] = 'tried {}, not better'.format(new_value)
            flags.append(flag)
        return config, flags

    # ---- stage 5
    def influential_model_keys(self, algorithm, preset):
        """Stage-1 model keys ordered by the spread of their one-step neighbours
        around the best search candidate (required, then desired, then coverage)."""
        dims = STAGE1.searched(algorithm)
        try:
            result = json.loads((self.inputs / 'stage1_{}_{}.json'.format(algorithm, preset)).read_text(encoding='utf-8'))
            top = result['candidates'][0]['params']
            trials = [json.loads(l) for l in (RUNS / 'stage1_{}_{}'.format(algorithm, preset) / 'trials.jsonl')
                      .read_text(encoding='utf-8').splitlines() if l.strip()]
        except (OSError, KeyError, IndexError, json.JSONDecodeError) as error:
            LOG.warning('stage-1 influence unavailable for %s %s (%s); key order of the space', algorithm, preset, error)
            return list(dims)
        base = next((t['summary'] for t in trials if t.get('split') == 'tune' and _same(t['params'], top)), None)
        spread = {key: 0.0 for key in dims}
        for t in trials:
            if t.get('split') != 'tune' or base is None:
                continue
            diff = [k for k in dims if not _close(t['params'].get(k), top.get(k))]
            if len(diff) != 1:
                continue
            s = t['summary']
            value = (abs(s.get('required_detected', 0) - base.get('required_detected', 0)) * 1e6
                     + abs(s.get('desired_weighted', 0) - base.get('desired_weighted', 0)) * 1e3
                     + abs(s.get('coverage', 0) - base.get('coverage', 0)))
            spread[diff[0]] = max(spread[diff[0]], value)
        return sorted(dims, key=lambda k: (-spread[k], k))

    def model_neighbours(self, algorithm, config, key):
        dims = {key: STAGE1.searched(algorithm)[key]}
        params = dict(config['params'])
        if key not in params:
            params[key] = PARAM_SPECS[key].default
        return [n[key] for n in space_neighbours(params, dims)]

    def replay_neighbours(self, config, axis):
        values = REPLAY_AXES[axis]
        value = config['params'].get(axis)
        if value not in values:
            return []
        i = values.index(value)
        return [values[j] for j in (i - 1, i + 1) if 0 <= j < len(values)]

    def stage5(self, algorithm, preset, carried, deadline, record):
        log = record.setdefault('log', [])
        model_keys_order = self.influential_model_keys(algorithm, preset)
        record['model_key_influence'] = model_keys_order
        n_keys = MODEL_KEYS_PER_ROUND
        per_config_full = lambda n: 1 + 2 * n          # noqa: E731
        if carried and MODEL_KEYS_PER_ROUND:
            # timing sample: the full-pipeline run of the first carried config (needed anyway)
            first = carried[0]
            self.evaluate(algorithm, [dict(first, full=True, name=first['name'] + '|full')], 'tune', preset,
                          note='(timing sample)')
        estimate = self.estimate(algorithm, preset, n_replay=8 * len(carried),
                                 n_full=per_config_full(n_keys) * len(carried))
        # the final choice, the guard and HOLDOUT run after the refinement, inside the same share
        reserve = (self.estimate(algorithm, preset, n_full=2, splits=('holdout',))
                   + self.estimate(algorithm, preset, n_full=1, splits=('validation',)))
        available = deadline.left() - reserve
        LOG.info('%s %s stage 5: estimate %.0f s, left %.0f s (after %.0f s reserved for the final checks)',
                 algorithm, preset, estimate, available, reserve)
        while estimate > available and (n_keys > 0 or len(carried) > 1):
            if n_keys > 1:
                n_keys -= 1
                log.append('stage 5: model keys per round reduced to {} (estimate)'.format(n_keys))
            elif len(carried) > 1:
                carried = carried[:1]
                log.append('stage 5: one carried config refined (estimate)')
            else:
                n_keys = 0
                log.append('stage 5: model keys skipped (estimate)')
            estimate = self.estimate(algorithm, preset, n_replay=8 * len(carried),
                                     n_full=per_config_full(n_keys) * len(carried))
        record['stage5_model_keys'] = model_keys_order[:n_keys]
        refined = []
        for config in carried:
            current = config
            for axis in REPLAY_AXES:
                values = self.replay_neighbours(current, axis)
                current = self.try_changes(algorithm, preset, current, axis, values, record)
            if n_keys:
                base = dict(current, full=True, name=current['name'] + '|full')
                current_full = base
                for key in model_keys_order[:n_keys]:
                    if deadline.left() <= reserve:
                        log.append('stage 5: time budget reached before model key {}'.format(key))
                        break
                    values = self.model_neighbours(algorithm, current_full, key)
                    current_full = self.try_changes(algorithm, preset, current_full, key, values, record)
                if current_full is not base:
                    current = current_full
            refined.append(current)
        return refined

    def try_changes(self, algorithm, preset, config, axis, values, record):
        if not values:
            return config
        candidates = [self.set_axis(config, axis, v) for v in values]
        options = self.options(algorithm, preset, [config] + candidates)
        incumbent = next((o for o in options if o.payload is config), None)
        best = event_rule.best([o for o in options if o.payload is not config], algorithm)
        if incumbent is None or best is None:
            return config
        if improves(best.summary, incumbent.summary):
            if self.within_limit(algorithm, preset, best.payload, config, 'stage 5 ' + axis,
                                 record.setdefault('log', [])) is config:
                return config
            record.setdefault('stage5_changes', []).append({'config': config['name'].split('|')[0], 'axis': axis,
                                                            'from': config['params'].get(axis),
                                                            'to': best.payload['params'][axis]})
            return best.payload
        return config

    # ---- final choice, guard, holdout
    def final(self, algorithm, preset, refined, record):
        log = record.setdefault('log', [])
        budget = budget_for(algorithm)
        combined = []
        for config in refined:
            tune = self.evaluate(algorithm, [config], 'tune', preset).get(config_key(config))
            val = self.evaluate(algorithm, [config], 'validation', preset).get(config_key(config))
            if tune is None or val is None:
                continue
            clips = self.clip_results(config, 'tune', preset) + self.clip_results(config, 'validation', preset)
            p95 = self.p95(algorithm, preset, config)
            combined.append(Option(config['name'], summarize(clips), p95, None, config))
        ranked = event_rule.rank(combined, algorithm)
        if not ranked:
            log.append('no refined config within the speed limit')
        chosen = ranked[0].payload if ranked else None
        reference = self.reference_config(algorithm)
        ref_val = self.evaluate(algorithm, [reference], 'validation', preset).get(config_key(reference))
        if ref_val is None:
            raise RuntimeError('pre-optimization reference could not be evaluated on VALIDATION')
        record['pre_optimization'] = {'validation': _short(ref_val)}
        if chosen is not None:
            # the guard compares the same pipeline: both run in full (model included)
            full = dict(chosen, full=True, name=chosen['name'] + '|guard')
            val = self.evaluate(algorithm, [full], 'validation', preset).get(config_key(full))
            record['guard_validation_full'] = _short(val)
            if val is None:
                log.append('SAFETY GUARD: {} could not be evaluated in full on VALIDATION -> fallback'
                           .format(chosen['name']))
                chosen = None
            elif event_rule.worse_on_required(val, ref_val):
                log.append('SAFETY GUARD: {} has {} GROUP misses on VALIDATION vs {} of pre-optimization -> fallback'
                           .format(chosen['name'], val['misses_group'], ref_val['misses_group']))
                chosen = None
        if chosen is None:
            chosen = self.fallback(algorithm, preset, record)
            record['fallback'] = True
        record['final'] = {'name': chosen['name'], 'params': chosen['params'], 'full': bool(chosen.get('full')),
                           'p95_ms': self.p95(algorithm, preset, chosen),
                           'budget_ms': budget.hard_ms}
        return chosen

    def reference_config(self, algorithm):
        values = pre_optimization(algorithm)
        # the member names the algorithm: pre_optimization.json holds one parameter set for every algorithm
        return {'name': 'pre_optimization', 'member': 'pre_optimization_' + algorithm, 'full': True, 'params': values}

    def fallback(self, algorithm, preset, record):
        """Best stage-3 carried combination with the pre-optimization tracker/alert values."""
        values = pre_optimization(algorithm)
        keys = [k for k in PARAM_SPECS if k.startswith(('tracker_', 'alert_'))]
        configs = []
        for config in self.stage3_configs(algorithm, preset):
            change = {k: values[k] for k in keys if k in values}
            configs.append(self.variant(config, change, config['name'] + '|pre_opt_tracking'))
        options = self.options(algorithm, preset, configs, with_p95=True)
        best = event_rule.best(options, algorithm)
        if best is None:
            raise RuntimeError('fallback: no stage-3 combination within the speed limit')
        record['log'].append('fallback chosen: {}'.format(best.name))
        return best.payload

    def clip_results(self, config, split, preset):
        key = config_key(config)
        return [self.store.clips[(key, split, r['clip'])] for r in self.rows(split, preset)
                if (key, split, r['clip']) in self.store.clips]

    def holdout(self, algorithm, preset, chosen, record):
        reference = self.reference_config(algorithm)
        out = self.evaluate(algorithm, [chosen, reference], 'holdout', preset)
        final, ref = out.get(config_key(chosen)), out.get(config_key(reference))
        record['holdout'] = {'final': _short(final) if final else None, 'pre_optimization': _short(ref) if ref else None}
        if final and ref and event_rule.worse_on_required(final, ref):
            record['holdout_regression'] = True
            record['log'].append('HOLDOUT REGRESSION: {} GROUP misses vs {} of pre-optimization (not changed)'
                                 .format(final['misses_group'], ref['misses_group']))

    def write_candidate(self, algorithm, preset, chosen, record):
        settings = settings_for(algorithm, chosen['params'])
        values = {k: settings[k] for k in PARAM_SPECS if k in settings}
        values['tracker_type'] = settings['tracker_type']
        ref = current_keys(pre_optimization(algorithm))
        for key in DISABLED:          # switched off for the evaluation only; the app keeps its own values
            if key in ref:
                values[key] = ref[key]
        changed = {k: {'pre_optimization': ref.get(k), 'final': values[k]} for k in values
                   if k in ref and _norm(ref.get(k)) != _norm(values[k])}
        record['changed_vs_pre_optimization'] = changed
        meta = {'commit': _commit(), 'date': _now(), 'algorithm': algorithm, 'preset': preset,
                'source': 'tools/opt/run_stage45.py', 'p95_ms': record['final']['p95_ms'],
                'metrics': {s: record.get('metrics', {}).get(s) for s in ('tune', 'validation', 'holdout')},
                'fallback': bool(record.get('fallback')), 'holdout_regression': bool(record.get('holdout_regression')),
                'evaluated_with': {k: v for k, v in DISABLED.items()},
                'note': 'candidate only; params.py defaults unchanged; evaluation-only switches '
                        '(evaluated_with) are stored with the pre-optimization values'}
        from tools.presets import write_preset
        path = self.presets / 'candidate_{}_{}.json'.format(algorithm, preset)
        write_preset(path, values, meta)
        record['preset_file'] = str(path)

    # ---- driver
    def run(self, only=None):
        combos = [c for c in COMBOS if only is None or c in only]
        started = self.store.started()
        stage4 = Deadline(self.budgets[0] - (time.time() - started))
        carried = {}
        for index, (algorithm, preset) in enumerate(combos):
            record = self.summary['combos'].setdefault('{}_{}'.format(algorithm, preset), {})
            share = Deadline(stage4.left() / max(1, len(combos) - index))
            carried[(algorithm, preset)] = self.guard(record, 'stage 4', self.stage4, algorithm, preset, share, record)
            self.save()
        stage5 = Deadline(min(self.budgets[1], TOTAL_BUDGET_S - (time.time() - started)))
        todo = combos               # a combination whose stage 4 crashed still gets the fallback
        for index, (algorithm, preset) in enumerate(todo):
            record = self.summary['combos']['{}_{}'.format(algorithm, preset)]
            share = Deadline(stage5.left() / max(1, len(todo) - index))
            refined = None
            if carried.get((algorithm, preset)):
                refined = self.guard(record, 'stage 5', self.stage5, algorithm, preset,
                                     carried[(algorithm, preset)], share, record)
            if refined is None:
                refined = carried.get((algorithm, preset)) or []
            chosen = self.guard(record, 'final', self.final, algorithm, preset, refined, record)
            if chosen is None:
                continue
            self.guard(record, 'holdout', self.holdout, algorithm, preset, chosen, record)
            self.guard(record, 'metrics', self.metrics, algorithm, preset, chosen, record)
            self.guard(record, 'preset', self.write_candidate, algorithm, preset, chosen, record)
            self.save()
        self.summary['finished'] = _now()
        self.summary['seconds'] = time.time() - started
        self.save()
        return self.summary

    def metrics(self, algorithm, preset, chosen, record):
        out = {}
        for split in ('tune', 'validation', 'holdout'):
            summary = self.evaluate(algorithm, [chosen], split, preset).get(config_key(chosen))
            out[split] = _short(summary) if summary else None
        record['metrics'] = out
        reference = self.reference_config(algorithm)
        record['pre_optimization'] = {split: _short(self.evaluate(algorithm, [reference], split, preset)
                                                    .get(config_key(reference)) or {})
                                      for split in ('tune', 'validation', 'holdout')}

    def guard(self, record, label, function, *args):
        for attempt in (1, 2):
            try:
                return function(*args)
            except BrokenProcessPool:
                LOG.error('%s: worker pool broke (attempt %d): %s', label, attempt, traceback.format_exc(limit=2))
                record.setdefault('crashes', []).append({'step': label, 'error': 'BrokenProcessPool', 'attempt': attempt})
            except Exception as error:            # isolation: one algorithm x preset must not stop the others
                LOG.error('%s failed: %s', label, traceback.format_exc())
                record.setdefault('crashes', []).append({'step': label, 'error': repr(error)})
                return None
        return None

    def save(self):
        self.results.mkdir(parents=True, exist_ok=True)
        (self.results / 'stage45_summary.json').write_text(json.dumps(self.summary, indent=1, default=str),
                                                           encoding='utf-8')
        (self.results / 'stage45_report.txt').write_text(report(self.summary), encoding='utf-8')


# ------------------------------------------------------------------ rule helpers

def improves(new, old):
    """new beats old beyond the tolerance on the first criterion where they differ."""
    for (a, higher, tolerance), (b, _, _) in zip(event_rule.criteria(new), event_rule.criteria(old)):
        if math.isinf(a) and math.isinf(b) and a == b:
            continue
        if abs(a - b) <= tolerance:
            continue
        return a > b if higher else a < b
    return False


def _short(summary):
    if not summary:
        return summary
    keys = ('required_total', 'misses_strict', 'misses_group', 'misses_short', 'short_total', 'dontcare_short',
            'desired_weighted', 'desired_weighted_max', 'birds_approaching', 'bird_tta_ms_p50', 'bird_tta_ms_max',
            'false_alarms', 'hours', 'fa_per_hour', 'duplicates_per_event', 'tta_ms_p50', 'tta_ms_p90',
            'track_ms_p95', 'frame_ms_p95', 'clips')
    return {k: summary.get(k) for k in keys}


def _norm(value):
    if isinstance(value, (list, tuple)):
        return tuple(_norm(v) for v in value)
    if isinstance(value, float):
        return round(value, 9)
    return value


def _as_tuple(value):
    return tuple(value) if isinstance(value, (list, tuple)) else (value,)


def _plain(value):
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    if isinstance(value, float):
        return round(value, 6)
    return value


def _in_range(axis, values):
    keys = ('tracker_stat_window_min', 'tracker_stat_window_max') if axis == 'tracker_stat_window' else (axis,)
    for key, value in zip(keys, values):
        spec = PARAM_SPECS[key]
        if value < spec.min - 1e-12 or value > spec.max + 1e-12:
            return False
    if axis == 'tracker_stat_window' and values[0] > values[1]:
        return False
    return True


def _close(a, b):
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))
        except (TypeError, ValueError):
            return False
    return a == b


def _same(a, b):
    return all(_close(a.get(k), b.get(k)) for k in set(a) | set(b))


def _now():
    return datetime.datetime.now().isoformat(timespec='seconds')


# ------------------------------------------------------------------ report

def _fmt(value, digits=1):
    if value is None:
        return '-'
    if isinstance(value, float):
        if math.isnan(value):
            return '-'
        return '{:.{}f}'.format(value, digits)
    return str(value)


def report(summary):
    lines = ['Stages 4-5 report ({} -> {})'.format(summary.get('started'), summary.get('finished', 'running')), '']
    header = ('split', 'req', 'miss strict', 'miss group', 'miss short', 'birds w', 'appr. birds', 'bird TTA p50',
              'FA/h', 'dup/event', 'TTA p50', 'TTA p90')
    for name, record in summary.get('combos', {}).items():
        lines.append('=' * 100)
        lines.append(name)
        final = record.get('final') or {}
        lines.append('final: {}  p95 {} ms (limit {} ms, remaining {} ms){}{}'.format(
            final.get('name', '-'), _fmt(final.get('p95_ms')), final.get('budget_ms', '-'),
            _fmt(final['budget_ms'] - final['p95_ms']) if final.get('p95_ms') is not None else '-',
            '  FALLBACK' if record.get('fallback') else '',
            '  HOLDOUT REGRESSION' if record.get('holdout_regression') else ''))
        rows = []
        for split, data in (record.get('metrics') or {}).items():
            rows.append(_metric_row(split, data))
        for split, data in (record.get('pre_optimization') or {}).items():
            rows.append(_metric_row('pre-opt ' + split, data))
        if rows:
            lines.extend(_table(header, rows))
        if record.get('stage3'):
            lines.append('stage-3 combinations, measured whole-pipeline p95:')
            lines.extend(_table(('combination', 'p95 ms'), [(s['name'], _fmt(s['p95_ms'])) for s in record['stage3']]))
        changed = record.get('changed_vs_pre_optimization') or {}
        if changed:
            lines.append('chosen values vs pre_optimization:')
            lines.extend(_table(('key', 'pre_optimization', 'final'),
                                [(k, _fmt(v['pre_optimization'], 4), _fmt(v['final'], 4)) for k, v in sorted(changed.items())]))
        for item in record.get('edges', []):
            lines.append('edge: {config} {axis}={value} ({side}) -> {extended}'.format(**item))
        for item in record.get('stage5_changes', []):
            lines.append('stage 5 change: {config} {axis}: {from} -> {to}'.format(**item))
        for item in record.get('log', []):
            lines.append('note: ' + item)
        for item in record.get('crashes', []):
            lines.append('CRASH: {}'.format(item))
        lines.append('')
    return '\n'.join(lines) + '\n'


def _metric_row(split, d):
    if not d:
        return (split,) + ('-',) * 11
    return (split, _fmt(d.get('required_total')), _fmt(d.get('misses_strict')), _fmt(d.get('misses_group')),
            '{}/{}'.format(_fmt(d.get('misses_short')), _fmt(d.get('short_total'))),
            '{}/{}'.format(_fmt(d.get('desired_weighted')), _fmt(d.get('desired_weighted_max'))),
            _fmt(d.get('birds_approaching')), _fmt(d.get('bird_tta_ms_p50'), 0), _fmt(d.get('fa_per_hour')),
            _fmt(d.get('duplicates_per_event'), 2), _fmt(d.get('tta_ms_p50'), 0), _fmt(d.get('tta_ms_p90'), 0))


def _table(header, rows):
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows)]
    out = ['  '.join(str(h).ljust(w) for h, w in zip(header, widths)), '  '.join('-' * w for w in widths)]
    out.extend('  '.join(str(c).ljust(w) for c, w in zip(row, widths)) for row in rows)
    return out


# ------------------------------------------------------------------ main

def setup_logging(path=LOG_FILE):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(path, encoding='utf-8'), logging.StreamHandler()]
    for handler in handlers:
        handler.addFilter(MaskCredentials())
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s', handlers=handlers)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--only', action='append', help='algorithm:preset (repeatable)')
    parser.add_argument('--tiny', action='store_true', help='2 shortest clips per split, short probes (smoke test)')
    parser.add_argument('--run-dir', default=str(RUN_DIR))
    parser.add_argument('--results', default=str(RESULTS))
    parser.add_argument('--presets', default=str(PRESETS_DIR))
    parser.add_argument('--log', default=str(LOG_FILE))
    args = parser.parse_args(argv)
    setup_logging(args.log)
    only = [tuple(item.split(':')) for item in args.only] if args.only else None
    runner = Runner(workers=args.workers, run_dir=args.run_dir, results=args.results, presets=args.presets,
                    tiny=args.tiny)
    LOG.info('stage 4-5 run: workers %d, tiny %s, only %s, commit %s', args.workers, args.tiny, only, _commit())
    summary = runner.run(only)
    LOG.info('finished in %.0f s; report %s', summary['seconds'], Path(args.results) / 'stage45_report.txt')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
