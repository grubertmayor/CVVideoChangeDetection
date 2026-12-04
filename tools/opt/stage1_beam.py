"""Stage-1 beam and raw-mask recording (the input of stage 2 and later).

Per algorithm x preset the beam holds the current defaults, the best search
candidate (stage-1 result #1) and a hand-picked logical candidate (LOGICAL).
A member is dropped only when its required detections trail the best
member's beyond the stage tolerance (max(1 object, 1 %)) on BOTH TUNE and
VALIDATION.  Members
with the same effective parameters are merged: the SuBSENSE processor
applies no blur, so preprocessing_blur_size does not change its masks.

  python -m tools.opt.stage1_beam --algorithm gsoc --preset day --phase record [--workers 4]
  python -m tools.opt.stage1_beam --algorithm gsoc --preset day --phase cost

record: every member on TUNE and VALIDATION, one model run per clip; the
raw model masks (replay.recording, Phase 0 storage) are written to
datasets/stage_runs/beam1/<alg>_<preset>/<member>/<split>/<clip>.masks and
the stage-1 metric is computed from the same run.  Resumable per clip.
cost: model + blur p95, median of COST_RUNS isolated probes.
Result: tools/opt/results/stage1_beam_<alg>_<preset>.json.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import datetime
import json
import logging
import statistics
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from tools.eval_events import configure_determinism
from tools.opt.mask_metrics import aggregate
from tools.opt.replay import recording
from tools.opt.search import _init_worker, save_masks
from tools.opt.spaces import defaults_for
from tools.opt.stage1_data import LABELS, ROOT
from tools.opt.stage_rule import TOLERANCE_SHARE
from tools.opt.stage_search import (RUNS, _commit, _dataset_version, cost_probe, evaluate_clip, params_key,
                                    select_rows)
from tools.opt.stages import RESULTS, STAGE1, result_path, stage_settings

LOG = logging.getLogger('stage1_beam')
BEAM_RUNS = RUNS / 'beam1'
COST_RUNS = 3
SPLITS = ('tune', 'validation')
MEMBERS = ('defaults', 'search', 'logical')
IGNORED_KEYS = {'subsense': ('preprocessing_blur_size',)}     # keys the processor never reads

LOGICAL = {
    'gsoc': {
        'preprocessing_blur_size': 3, 'gsoc_replace_rate': 0.005, 'gsoc_propagation_rate': 0.01,
        'gsoc_hits_threshold': 24, 'gsoc_alpha': 0.007, 'gsoc_beta': 0.0018,
        'gsoc_blinking_suppression_multiplier': 0.25, 'gsoc_blinking_suppression_decay': 0.1,
        'gsoc_noise_removal_background': 0.0002, 'gsoc_noise_removal_foreground': 0.0012,
        'gsoc_learning_rate': 0.01,
    },
    'subsense': {
        'preprocessing_blur_size': 3, 'subsense_min_color_dist_threshold': 25, 'subsense_required_bg_samples': 2,
        'subsense_samples_for_moving_avgs': 100, 'subsense_rel_lbsp_threshold': 0.333,
        'subsense_desc_dist_threshold_offset': 3,
    },
}


def effective(algorithm, params):
    return {k: v for k, v in params.items() if k not in IGNORED_KEYS.get(algorithm, ())}


def edge_keys(params, dims):
    """{key: 'low' | 'high' | 'outside'} for values one search step from
    leaving the range (for log ranges: within a factor of ``step``; for choices:
    the first or last value)."""
    out = {}
    for key, dim in dims.items():
        value = params.get(key)
        if dim['type'] == 'choice':
            values = dim['values']
            if value not in values:
                out[key] = 'outside'
            elif values.index(value) == 0:
                out[key] = 'low'
            elif values.index(value) == len(values) - 1:
                out[key] = 'high'
            continue
        low, high, step = dim['low'], dim['high'], dim['step']
        if not low - 1e-12 <= value <= high + 1e-12:
            out[key] = 'outside'
        elif dim.get('log'):
            if value / step < low:
                out[key] = 'low'
            elif value * step > high:
                out[key] = 'high'
        elif value - step < low - 1e-12:
            out[key] = 'low'
        elif value + step > high + 1e-12:
            out[key] = 'high'
    return out


def initial_members(algorithm, preset, results=RESULTS, merged=None):
    """[(name, params)]: defaults, best search candidate, logical; a member with
    the same effective parameters as an earlier one is merged into it (appended
    to ``merged`` as {'name', 'into'})."""
    result = json.loads(result_path(STAGE1.name, algorithm, preset, results).read_text(encoding='utf-8'))
    dims = STAGE1.searched(algorithm)
    logical = dict(defaults_for(dims), **LOGICAL[algorithm])
    members = []
    for name, params in (('defaults', result['defaults']['params']), ('search', result['candidates'][0]['params']),
                         ('logical', logical)):
        same = [n for n, p in members if effective(algorithm, params) == effective(algorithm, p)]
        if same:
            LOG.info('%s %s: %s has the same effective parameters as %s; merged', algorithm, preset, name, same[0])
            if merged is not None:
                merged.append({'name': name, 'into': same[0], 'params': params})
            continue
        members.append((name, params))
    return members


def trails(summary, best_required):
    """(trails beyond the tolerance, tolerance) on required detections."""
    tolerance = max(1.0, TOLERANCE_SHARE * summary['required_total'])
    return best_required - summary['required_detected'] > tolerance, tolerance


def drop_members(tune, validation):
    """{name: summary} per split -> {name: reason} for members whose required
    detections trail the best member beyond the tolerance on BOTH splits."""
    reasons = {}
    for label, summaries in (('TUNE', tune), ('VALIDATION', validation)):
        best = max(s['required_detected'] for s in summaries.values())
        for name, summary in summaries.items():
            behind, tolerance = trails(summary, best)
            reasons.setdefault(name, []).append(
                '{} {}/{} vs best {} (tolerance {:g})'.format(label, summary['required_detected'],
                                                             summary['required_total'], best, tolerance)
                if behind else None)
    return {name: '; '.join(parts) for name, parts in reasons.items() if all(parts)}


def _relative(path):
    try:
        return Path(path).resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _same(a, b):
    """Summary equality with NaN == NaN (json round trip, as stored)."""
    return json.dumps(a, sort_keys=True, default=float) == json.dumps(b, sort_keys=True, default=float)


# ------------------------------------------------------------------ recording

def mask_path(folder, member, split, row):
    return Path(folder) / member / split / (Path(row['clip']).stem + '.masks')


def _record_task(task):
    algorithm, settings, row, root, path = task
    masks = []
    started = time.time()
    with recording(algorithm, masks):
        result = evaluate_clip((row, root, algorithm, settings))
    if len(masks) != int(row['frames']):
        raise RuntimeError('{}: {} model masks for {} frames'.format(row['clip'], len(masks), row['frames']))
    save_masks(Path(path), masks)
    return row['clip'], result, time.time() - started, Path(path).stat().st_size


class Beam:
    def __init__(self, algorithm, preset, folder=None, root=ROOT, labels=LABELS, results=RESULTS):
        self.algorithm, self.preset = algorithm, preset
        self.folder = Path(folder or BEAM_RUNS / '{}_{}'.format(algorithm, preset))
        self.root, self.labels, self.results = Path(root), Path(labels), Path(results)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.clips_path = self.folder / 'clips.jsonl'
        self.clips = {}
        if self.clips_path.is_file():
            for line in self.clips_path.read_text(encoding='utf-8').splitlines():
                if line.strip():
                    record = json.loads(line)
                    self.clips[(record['key'], record['split'], record['clip'])] = record

    @property
    def result_file(self):
        return self.results / 'stage1_beam_{}_{}.json'.format(self.algorithm, self.preset)

    def record(self, workers=4):
        members = initial_members(self.algorithm, self.preset, self.results)
        tasks = []
        for name, params in members:
            settings = stage_settings(STAGE1, self.algorithm, params)
            for split in SPLITS:
                for row in select_rows(split, self.preset, self.labels):
                    path = mask_path(self.folder, name, split, row)
                    if (params_key(params), split, row['clip']) in self.clips and path.is_file():
                        continue
                    tasks.append(((name, params, split), (self.algorithm, settings, row, str(self.root), str(path))))
        tasks.sort(key=lambda t: -int(t[1][2]['frames']))
        started = time.time()
        if workers <= 1:
            for meta, task in tasks:
                self._store(meta, *_record_task(task))
        else:
            with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(True,)) as pool:
                futures = {pool.submit(_record_task, task): meta for meta, task in tasks}
                for future in as_completed(futures):
                    self._store(futures[future], *future.result())
        LOG.info('%s %s: %d clip recordings in %.0f s', self.algorithm, self.preset, len(tasks), time.time() - started)
        return self.write(members, record_wall=time.time() - started if tasks else None)

    def _store(self, meta, clip, result, seconds, size):
        name, params, split = meta
        record = {'member': name, 'key': params_key(params), 'split': split, 'clip': clip, 'result': result,
                  'seconds': seconds, 'bytes': size}
        self.clips[(record['key'], split, clip)] = record
        with self.clips_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, default=float) + '\n')

    def summary(self, params, split):
        rows = select_rows(split, self.preset, self.labels)
        records = [self.clips.get((params_key(params), split, r['clip'])) for r in rows]
        if any(r is None for r in records):
            return None, None
        info = {'clips': len(records), 'frames': sum(int(r['frames']) for r in rows),
                'bytes': sum(r['bytes'] for r in records), 'seconds': round(sum(r['seconds'] for r in records), 1)}
        return aggregate([r['result'] for r in records]), info

    def load(self):
        return json.loads(self.result_file.read_text(encoding='utf-8')) if self.result_file.is_file() else {}

    def write(self, members, record_wall=None):
        merged = []
        initial_members(self.algorithm, self.preset, self.results, merged)
        previous = self.load()
        old = {m['name']: m for m in previous.get('members', [])}
        stage1 = json.loads(result_path(STAGE1.name, self.algorithm, self.preset, self.results)
                            .read_text(encoding='utf-8'))
        stored = {'defaults': stage1['defaults'], 'search': stage1['candidates'][0]}
        dims = STAGE1.searched(self.algorithm)
        entries = []
        for name, params in members:
            ignored = IGNORED_KEYS.get(self.algorithm, ())
            entry = {'name': name, 'params': params,
                     'edges': {k: v for k, v in edge_keys(params, dims).items() if k not in ignored}}
            for split in SPLITS:
                entry[split], entry['recorded_' + split] = self.summary(params, split)
            compared = [s for s in SPLITS if name in stored and stored[name].get(s) is not None]
            if compared:            # recording run vs the search's own evaluation of the same parameters
                entry['matches_stage1'] = all(_same(entry[s], stored[name][s]) for s in compared)
            for key in ('p95_runs', 'p95_ms'):
                if key in old.get(name, {}):
                    entry[key] = old[name][key]
            entries.append(entry)
        complete = all(e['tune'] is not None and e['validation'] is not None for e in entries)
        dropped = drop_members({e['name']: e['tune'] for e in entries},
                               {e['name']: e['validation'] for e in entries}) if complete else {}
        for entry in entries:
            entry['kept'] = entry['name'] not in dropped
            if entry['name'] in dropped:
                entry['dropped'] = dropped[entry['name']]
        seconds = dict(previous.get('seconds', {}))
        if record_wall is not None:
            seconds['record_wall'] = round(seconds.get('record_wall', 0.0) + record_wall, 1)
        out = {'stage': 'stage1_beam', 'algorithm': self.algorithm, 'preset': self.preset,
               'dataset_version': _dataset_version(self.labels), 'commit': _commit(),
               'date': datetime.datetime.now().isoformat(timespec='seconds'),
               'masks_folder': _relative(self.folder), 'members': entries, 'merged': merged, 'seconds': seconds,
               'drop_rule': 'required detections trail the best member beyond max(1, 1 %) '
                            'on both TUNE and VALIDATION'}
        self.result_file.parent.mkdir(parents=True, exist_ok=True)
        self.result_file.write_text(json.dumps(out, indent=1, default=float), encoding='utf-8')
        return out

    def cost(self, runs=COST_RUNS):
        members = initial_members(self.algorithm, self.preset, self.results)
        tune = select_rows('tune', self.preset, self.labels)
        result = self.write(members)
        started = time.time()
        for entry in result['members']:
            entry['p95_runs'] = [round(cost_probe(tune, self.algorithm, entry['params'], self.root), 3)
                                 for _ in range(runs)]
            entry['p95_ms'] = statistics.median(entry['p95_runs'])
        result['seconds']['cost'] = round(time.time() - started, 1)
        self.result_file.write_text(json.dumps(result, indent=1, default=float), encoding='utf-8')
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--algorithm', required=True, choices=('gsoc', 'subsense'))
    parser.add_argument('--preset', required=True, choices=('day', 'night'))
    parser.add_argument('--phase', required=True, choices=('record', 'cost'))
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    configure_determinism(True)
    beam = Beam(args.algorithm, args.preset)
    result = beam.record(args.workers) if args.phase == 'record' else beam.cost()
    print(json.dumps({'members': [(m['name'], m.get('kept'), m.get('p95_ms')) for m in result['members']],
                      'seconds': result['seconds']}))


if __name__ == '__main__':
    main()
