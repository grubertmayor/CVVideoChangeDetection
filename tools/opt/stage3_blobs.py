"""Stage 3: blob merge and filters on the stage-2 masks (replay only, no model runs).

  python -m tools.opt.stage3_blobs --algorithm gsoc --preset day [--workers 4]

Inputs: the stage-2 combinations carried to stage 3 (beam member + morphology)
of tools/opt/results/stage2_<alg>_<preset>.json, replayed from the recorded
stage-1 masks (morphology runs for real, the mask is captured at blob
extraction).  Reference combinations (the same member and opening with
closing 0) are replayed for every carried combination with closing >=
CLOSE_CHECK: they are never selected, they show what the large closing adds
to the merge rate.

Points (blob_metrics.Point): blob_merge_distance in GRID_B_DISTANCES x
min_area in MIN_AREA (processing pixels) x fill_ratio in FILL, max_area off,
plus two references at distance 0 (no grouping beyond 8-connectivity):
CHECK (no filters) must reproduce the stage-2 detections and coverage, and
CLOSING_ONLY shows the merges made by the mask alone.  Every point is scored
in one pass per clip.

Selection per algorithm x preset, on TUNE, with the algorithm's budget
(speed = stage-2 p95 + blob p95; blob p95 = extract_blobs + filter_blobs,
isolated, over COST_FRAMES frames after warm-up of each TUNE composite clip):
grid A = every combination x MIN_AREA x FILL at distance GRID_A_DISTANCE:
the best 2 by the stage rule; grid B = GRID_B_DISTANCES on those 2 points;
final = the stage rule over A and B.  Ties: the best worst one-step neighbour
(min_area, fill, distance over GRID_B_DISTANCES: the stability of a grid-A
point includes its distances 12 and 20), then the lowest merge
rate, then speed.  Carried to stage 4: the best TOP_K plus the best point of
every other beam member within the required tolerance on TUNE or VALIDATION
(stage2_morph.carry).  Result: tools/opt/results/stage3_<alg>_<preset>.json.
Resumable per clip.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import datetime
import json
import logging
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from itertools import repeat
from pathlib import Path

import cv2
import numpy as np

from library.Blob import extract_blobs
from library.utils import filter_blobs
from tools import eval_events
from tools.eval_events import configure_determinism
from tools.opt.blob_metrics import BlobClipScorer, Point, aggregate
from tools.opt.mask_metrics import prepare
from tools.opt.object_masks import MaskReader
from tools.opt.replay import replay_processor
from tools.opt.search import _init_worker, load_masks
from tools.opt.stage1_beam import BEAM_RUNS, mask_path
from tools.opt.stage1_data import LABELS, ROOT
from tools.opt.stage2_morph import COST_FRAMES, SPLITS, carry
from tools.opt.stage_rule import Candidate, budget_for, rank
from tools.opt.stage_search import RUNS, _commit, _dataset_version, select_rows
from tools.opt.stages import (BLOB_DISTANCES, BLOB_FILL, BLOB_MIN_AREA, RESULTS, STAGE3, capture_masks,
                             morph_params, stage_settings)

LOG = logging.getLogger('stage3_blobs')
TOP_K = 2
MIN_AREA = BLOB_MIN_AREA
FILL = BLOB_FILL
GRID_A_DISTANCE = 16
GRID_B_DISTANCES = BLOB_DISTANCES
CHECK = Point(0, 0, 0.0)
CLOSING_ONLY = Point(0, MIN_AREA[0], 0.0)      # no blob merging: merges come from the mask (closing)
CLOSE_CHECK = 11
POINTS = [CHECK, CLOSING_ONLY] + [Point(d, a, f) for d in GRID_B_DISTANCES for a in MIN_AREA for f in FILL]
DETECTION_KEYS = ('required_detected', 'required_total', 'desired_weighted', 'coverage')


def point_name(point):
    return 'd{}_a{}_f{}'.format(point.distance, point.min_area, point.fill)


def combo_key(member, open_size, close_size):
    return '{}_open{}_close{}'.format(member, open_size, close_size)


def neighbours(point):
    """One-step neighbours along min_area, fill and the grid-B distances."""
    out = []
    for axis, values in ((1, MIN_AREA), (2, FILL), (0, GRID_B_DISTANCES)):
        if point[axis] not in values:
            continue
        index = values.index(point[axis])
        for step in (-1, 1):
            if 0 <= index + step < len(values):
                out.append(point._replace(**{point._fields[axis]: values[index + step]}))
    return out


def grid_edges(point):
    """Values at either end of their grid (fill 0.0 is 'off', its natural lower end)."""
    edges = []
    if point.min_area in (MIN_AREA[0], MIN_AREA[-1]):
        edges.append('min_area={}'.format(point.min_area))
    if point.fill == FILL[-1]:
        edges.append('fill_ratio={}'.format(point.fill))
    if point.distance in (GRID_B_DISTANCES[0], GRID_B_DISTANCES[-1]):
        edges.append('blob_merge_distance={}'.format(point.distance))
    return edges


def blob_params(point):
    return {'blob_merge_distance': point.distance, 'min_area_px': point.min_area, 'fill_ratio': point.fill,
            'max_area': 0}


def _masks_after_morphology(algorithm, params, raw):
    """Post-morphology masks (None during warm-up) replayed from the raw model masks."""
    settings = stage_settings(STAGE3, algorithm, params)
    processor, check = replay_processor(algorithm, settings, raw)
    stand_in = np.zeros(next(m.shape for m in raw if m is not None)[:2] + (3,), np.uint8)
    stream = capture_masks(processor, repeat(stand_in, len(raw)))
    try:
        for number, mask, _ in stream:
            yield number, mask
    finally:
        stream.close()
    check()


def score_clip(algorithm, params, raw, row, root, points=POINTS):
    """{point: clip result} of the blob metric."""
    reader = MaskReader(Path(root) / row['masks'])
    try:
        settings = stage_settings(STAGE3, algorithm, params)
        first = max(int(row['eval_first']), int(settings['warmup_frames']) + 1)
        scorer = BlobClipScorer(reader.instances, row['fps'], first, int(row['eval_last']), points)
        for number, mask in _masks_after_morphology(algorithm, params, raw):
            scorer.add(number, mask, prepare(reader.frame(number)))
        return scorer.results()
    finally:
        reader.close()


def _score_task(task):
    algorithm, combo, params, split, row, root, path = task
    started = time.time()
    results = score_clip(algorithm, params, load_masks(Path(path)), row, root)
    return combo, split, row['clip'], {point_name(p): r for p, r in results.items()}, time.time() - started


def blob_cost(algorithm, params, raw_by_clip, points, frames=COST_FRAMES):
    """{point name: {'p50', 'p95'}} ms of extract_blobs + filter_blobs (the processor's blobs + filter laps)."""
    previous_threads, previous_mode = cv2.getNumThreads(), eval_events._deterministic
    configure_determinism(False)
    cv2.setNumThreads(-1)
    try:
        masks = []
        for raw in raw_by_clip:
            clip = [m for _, m in _masks_after_morphology(algorithm, params, raw) if m is not None]
            masks.extend(clip[:frames])
        if not masks:
            raise RuntimeError('no post-warm-up masks to time')
        out = {}
        for point in points:
            times = []
            for mask in masks:
                started = time.perf_counter()
                blobs = extract_blobs(mask, min_distance=point.distance, min_area=point.min_area)
                filter_blobs(blobs, 0, point.fill)
                times.append((time.perf_counter() - started) * 1000.0)
            out[point_name(point)] = {'p50': float(np.percentile(times, 50)), 'p95': float(np.percentile(times, 95))}
        return out
    finally:
        configure_determinism(previous_mode)
        cv2.setNumThreads(previous_threads)


class Stage3:
    def __init__(self, algorithm, preset, folder=None, beam_folder=None, root=ROOT, labels=LABELS,
                 results=RESULTS):
        self.algorithm, self.preset = algorithm, preset
        self.folder = Path(folder or RUNS / 'stage3_{}_{}'.format(algorithm, preset))
        self.beam_folder = Path(beam_folder or BEAM_RUNS / '{}_{}'.format(algorithm, preset))
        self.root, self.labels, self.results = Path(root), Path(labels), Path(results)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.clips_path = self.folder / 'clips.jsonl'
        self.clips = {}
        if self.clips_path.is_file():
            for line in self.clips_path.read_text(encoding='utf-8').splitlines():
                if line.strip():
                    record = json.loads(line)
                    self.clips[(record['combo'], record['split'], record['clip'])] = record
        stage2_file = self.results / 'stage2_{}_{}.json'.format(algorithm, preset)
        self.stage2 = json.loads(stage2_file.read_text(encoding='utf-8'))
        self.combos = {}            # key -> {'member', 'params', 'open', 'close', 'p95_ms', 'stage2', 'reference'}
        members = {m['name']: m for m in self.stage2['members']}
        for candidate in self.stage2['candidates']:
            key = combo_key(candidate['member'], candidate['morph_open_size'], candidate['morph_close_size'])
            self.combos[key] = {'member': candidate['member'], 'params': candidate['params'],
                                'open': candidate['morph_open_size'], 'close': candidate['morph_close_size'],
                                'p95_ms': candidate['p95_ms'], 'carried': candidate.get('carried', 'rule'),
                                'stage2': {s: candidate[s] for s in SPLITS}, 'reference': False}
        for key, combo in list(self.combos.items()):
            if combo['close'] < CLOSE_CHECK:
                continue
            ref = combo_key(combo['member'], combo['open'], 0)
            if ref in self.combos:
                continue
            grid = next((g for g in self.stage2['grid'] if g['member'] == combo['member']
                         and g['morph_open_size'] == combo['open'] and g['morph_close_size'] == 0), None)
            if grid is None:
                raise ValueError('{}: stage 2 has no closing-0 point for the reference {}'.format(stage2_file, ref))
            self.combos[ref] = {'member': combo['member'],
                                'params': dict(members[combo['member']]['params'], **morph_params(combo['open'], 0)),
                                'open': combo['open'], 'close': 0, 'p95_ms': None, 'carried': None,
                                'stage2': {s: grid[s] for s in SPLITS}, 'reference': True}

    @property
    def result_file(self):
        return self.results / 'stage3_{}_{}.json'.format(self.algorithm, self.preset)

    def replay(self, workers=4):
        tasks = []
        for key, combo in self.combos.items():
            for split in SPLITS:
                for row in select_rows(split, self.preset, self.labels):
                    if (key, split, row['clip']) in self.clips:
                        continue
                    path = mask_path(self.beam_folder, combo['member'], split, row)
                    tasks.append((self.algorithm, key, combo['params'], split, row, str(self.root), str(path)))
        tasks.sort(key=lambda t: -int(t[4]['frames']))
        started = time.time()
        if workers <= 1:
            for task in tasks:
                self._store(*_score_task(task))
        else:
            with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(True,)) as pool:
                for future in as_completed([pool.submit(_score_task, t) for t in tasks]):
                    self._store(*future.result())
        LOG.info('%s %s: %d clip replays in %.0f s', self.algorithm, self.preset, len(tasks), time.time() - started)
        return time.time() - started if tasks else 0.0

    def _store(self, combo, split, clip, points, seconds):
        record = {'combo': combo, 'split': split, 'clip': clip, 'points': points, 'seconds': seconds}
        self.clips[(combo, split, clip)] = record
        with self.clips_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, default=float) + '\n')

    def summaries(self):
        """{(combo key, point, split): summary}."""
        out = {}
        for key in self.combos:
            for split in SPLITS:
                records = [self.clips[(key, split, r['clip'])] for r in select_rows(split, self.preset, self.labels)]
                for point in POINTS:
                    out[(key, point, split)] = aggregate([r['points'][point_name(point)] for r in records])
        return out

    def _cost(self, key, points, cache):
        missing = [p for p in points if (key, p) not in cache]
        if missing:
            combo = self.combos[key]
            rows = select_rows('tune', self.preset, self.labels)
            composites = [r for r in rows if r['source'] != 'procedural'] or rows
            raw = [load_masks(mask_path(self.beam_folder, combo['member'], 'tune', row)) for row in composites]
            for name, value in blob_cost(self.algorithm, combo['params'], raw, missing).items():
                cache[(key, next(p for p in missing if point_name(p) == name))] = value
        return cache

    def run(self, workers=4, require_cost=True):
        selectable = [k for k, c in self.combos.items() if not c['reference']]
        missing = [k for k in selectable if self.combos[k]['p95_ms'] is None]
        if missing and require_cost:
            raise RuntimeError('{} {}: no stage-2 p95 for {}'.format(self.algorithm, self.preset, missing))
        replay_seconds = self.replay(workers)
        started = time.time()
        summaries = self.summaries()
        budget = budget_for(self.algorithm)
        cost = {}
        grid_a = [Point(GRID_A_DISTANCE, a, f) for a in MIN_AREA for f in FILL]
        for key in selectable:
            self._cost(key, grid_a, cost)
        candidates = {}

        def candidate(key, point):
            if (key, point) not in candidates:
                combo = self.combos[key]
                p95 = None if combo['p95_ms'] is None else combo['p95_ms'] + cost[(key, point)]['p95']
                tune = summaries[(key, point, 'tune')]
                worst = self._worst(key, point, summaries)
                candidates[(key, point)] = Candidate('{} {}'.format(key, point_name(point)), tune, p95,
                                                     worst['tune'], tune['merge_rate'])
            return candidates[(key, point)]

        origin = {}
        for key in selectable:
            for point in grid_a:
                origin[candidate(key, point).name] = (key, point)
        best_a = rank([candidates[(k, p)] for k in selectable for p in grid_a], TOP_K, budget)
        grid_b = []
        for best in best_a:
            key, point = origin[best.name]
            extra = [point._replace(distance=d) for d in GRID_B_DISTANCES if d != GRID_A_DISTANCE]
            self._cost(key, extra, cost)
            for p in extra:
                origin[candidate(key, p).name] = (key, p)
                grid_b.append((key, p))
        cost_seconds = time.time() - started
        pool = list(candidates.values())
        chosen = rank(pool, TOP_K, budget)
        member_of = {c.name: self.combos[origin[c.name][0]]['member'] for c in pool}
        member_best = {}
        for member in sorted(set(member_of.values())):
            own = rank([c for c in pool if member_of[c.name] == member], 1, budget)
            if own:
                member_best[member] = own[0]
        validation = {c.name: summaries[origin[c.name] + ('validation',)] for c in pool}
        carried = carry(chosen, member_best, validation, member_of) if chosen else []
        return self.write(summaries, cost, origin, best_a, grid_b, carried, budget, replay_seconds, cost_seconds)

    def write(self, summaries, cost, origin, best_a, grid_b, carried, budget, replay_seconds, cost_seconds):
        def entry(candidate, why):
            key, point = origin[candidate.name]
            combo = self.combos[key]
            return {
                'combo': key, 'member': combo['member'], 'morph_open_size': combo['open'],
                'morph_close_size': combo['close'], 'stage2_carried': combo['carried'],
                'params': dict(combo['params'], **blob_params(point)), **blob_params(point),
                'min_area_units': 'processing pixels (= source pixels of the 320 px clips); '
                                  'x36 for a 1920x1080 camera processed at 320x180',
                'tune': candidate.summary, 'validation': summaries[(key, point, 'validation')],
                'before': combo['stage2'], 'p95_ms': candidate.p95, 'stage2_p95_ms': combo['p95_ms'],
                'blob_ms': cost[(key, point)], 'worst_neighbour': self._worst(key, point, summaries),
                'grid_edges': grid_edges(point), 'carried': why,
                'remaining_ms': None if candidate.p95 is None else round(budget.hard_ms - candidate.p95, 2),
                'remaining_to_target_ms': None if candidate.p95 is None else round(budget.preferred_ms - candidate.p95, 2),
            }

        merge_check = []
        for key, combo in self.combos.items():
            item = {'combo': key, 'reference': combo['reference'], 'close': combo['close'], 'points': {}}
            for point in (CLOSING_ONLY, Point(GRID_A_DISTANCE, MIN_AREA[0], 0.0),
                          Point(GRID_A_DISTANCE, MIN_AREA[1], 0.0)):
                item['points'][point_name(point)] = {
                    s: {k: summaries[(key, point, s)][k] for k in ('merge_rate', 'merged_blobs', 'object_blobs',
                                                                   'split_rate', 'split_objects', 'covered_objects',
                                                                   'multi_object_frames')} for s in SPLITS}
            item['check_matches_stage2'] = {
                s: all(_same(summaries[(key, CHECK, s)][k], combo['stage2'][s][k]) for k in DETECTION_KEYS)
                for s in SPLITS}
            merge_check.append(item)
        out = {
            'stage': STAGE3.name, 'algorithm': self.algorithm, 'preset': self.preset,
            'dataset_version': _dataset_version(self.labels), 'commit': _commit(),
            'date': datetime.datetime.now().isoformat(timespec='seconds'),
            'grid_a': {'min_area_px': list(MIN_AREA), 'fill_ratio': list(FILL), 'blob_merge_distance': GRID_A_DISTANCE},
            'grid_b_distances': list(GRID_B_DISTANCES),
            'grid_a_best': [origin[c.name][0] + ' ' + point_name(origin[c.name][1]) for c in best_a],
            'grid_b': [k + ' ' + point_name(p) for k, p in grid_b],
            'budget_ms': {'preferred': budget.preferred_ms, 'hard': budget.hard_ms},
            'carry_rule': 'best {} by the stage rule, plus the best point of every other beam member '
                          'within the required tolerance on TUNE or VALIDATION'.format(TOP_K),
            'candidates': [entry(c, why) for c, why in carried],
            'merge_check': merge_check,
            'grid': [{'combo': k, 'point': point_name(p), **blob_params(p),
                      'tune': summaries[(k, p, 'tune')], 'validation': summaries[(k, p, 'validation')],
                      'blob_ms': cost.get((k, p))}
                     for k in self.combos for p in POINTS],
            'seconds': {'replay': round(replay_seconds, 1), 'cost': round(cost_seconds, 1),
                        'replay_total_cpu': round(sum(r['seconds'] for r in self.clips.values()), 1)},
        }
        self.result_file.parent.mkdir(parents=True, exist_ok=True)
        self.result_file.write_text(json.dumps(out, indent=1, default=float), encoding='utf-8')
        return out

    @staticmethod
    def _worst(key, point, summaries):
        items = [(Candidate(point_name(n), summaries[(key, n, 'tune')]), n) for n in neighbours(point)]
        worst = rank([c for c, _ in items], len(items))[-1]
        n = next(n for c, n in items if c is worst)
        return dict(blob_params(n), tune=worst.summary, neighbours=len(items))


def _same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        return (a != a and b != b) or abs(float(a) - float(b)) <= 1e-9
    return a == b


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--algorithm', required=True, choices=('gsoc', 'subsense'))
    parser.add_argument('--preset', required=True, choices=('day', 'night'))
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    configure_determinism(True)
    result = Stage3(args.algorithm, args.preset).run(args.workers)
    print(json.dumps({'chosen': [(c['combo'], c['blob_merge_distance'], c['min_area_px'], c['fill_ratio'])
                                 for c in result['candidates']], 'seconds': result['seconds']}))


if __name__ == '__main__':
    main()
