"""Stage 2: morphology on the recorded stage-1 masks (replay only, no model runs).

  python -m tools.opt.stage2_morph --algorithm gsoc --preset day [--workers 4]

Grid morph_open_size x morph_close_size (stages.MORPH_OPEN x MORPH_CLOSE) for
every kept member of the stage-1 beam, on TUNE and VALIDATION.  Per clip and
member the recorded model masks are loaded once and each label map is
prepared once; one replay processor per grid point runs in lockstep on
stand-in frames (the replayed model ignores its input; blur, morphology and
mask capture run for real).  Metric: the stage-1 mask metric after
morphology.  Open 1 is a 1x1 kernel, i.e. open 0: it is evaluated once and
reported as a copy of open 0.

Morphology cost: isolated, default OpenCV threading, the processor's 'morph'
timing over COST_FRAMES frames after warm-up of each TUNE composite clip,
per member (the cost depends on the mask content).

Selection per algorithm x preset over (member, grid point) on TUNE: the
stage rule with tolerances and the algorithm's speed budget (speed = member
model + blur p95 + morphology p95); ties prefer the best worst one-step grid
neighbour of the same member, then speed.  Carried to stage 3: the best
TOP_K, plus the best grid point of every other beam member whose required
detections are within the tolerance on TUNE or VALIDATION (carry()).
Result: tools/opt/results/stage2_<alg>_<preset>.json.  Resumable per clip.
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

from tools import eval_events
from tools.eval_events import configure_determinism
from tools.opt.mask_metrics import ClipScorer, aggregate, prepare
from tools.opt.object_masks import MaskReader
from tools.opt.replay import replay_processor
from tools.opt.search import _init_worker, load_masks
from tools.opt.stage1_beam import BEAM_RUNS, mask_path, trails
from tools.opt.stage1_data import LABELS, ROOT
from tools.opt.stage_rule import Candidate, budget_for, rank
from tools.opt.stage_search import RUNS, _commit, _dataset_version, select_rows
from tools.opt.stages import MORPH_CLOSE, MORPH_OPEN, RESULTS, STAGE2, capture_masks, morph_params, stage_settings

LOG = logging.getLogger('stage2_morph')
TOP_K = 2
COST_FRAMES = 300
SPLITS = ('tune', 'validation')
EFFECTIVE_OPEN = tuple(v for v in MORPH_OPEN if v != 1)       # open 1 == open 0 (1x1 kernel)
GRID = [(o, c) for o in EFFECTIVE_OPEN for c in MORPH_CLOSE]


def combo_name(combo):
    return 'open{}_close{}'.format(*combo)


def grid_neighbours(combo):
    """One-step neighbours in the effective grid (open 1 is open 0)."""
    o, c = EFFECTIVE_OPEN.index(combo[0]), MORPH_CLOSE.index(combo[1])
    out = []
    for oi, ci in ((o - 1, c), (o + 1, c), (o, c - 1), (o, c + 1)):
        if 0 <= oi < len(EFFECTIVE_OPEN) and 0 <= ci < len(MORPH_CLOSE):
            out.append((EFFECTIVE_OPEN[oi], MORPH_CLOSE[ci]))
    return out


def grid_edges(combo):
    """Keys whose chosen value is the largest of the grid (the optimum may lie beyond)."""
    edges = []
    if combo[1] == MORPH_CLOSE[-1]:
        edges.append('morph_close_size')
    if combo[0] == EFFECTIVE_OPEN[-1]:
        edges.append('morph_open_size')
    return edges


def carry(top, member_best, validation, member_of):
    """[(candidate, 'rule' | 'origin')] carried to stage 3: the ranked ``top``,
    plus the best candidate of every beam member (origin) not in it whose
    required detections are within the tolerance of the best of ``top`` on
    TUNE or VALIDATION (not trailing on both).  validation: {name: summary};
    member_of: {candidate name: beam member}."""
    carried = [(c, 'rule') for c in top]
    represented = {member_of[c.name] for c in top}
    best_tune = max(c.summary['required_detected'] for c in top)
    best_validation = max(validation[c.name]['required_detected'] for c in top)
    for member, candidate in member_best.items():
        if member in represented:
            continue
        behind_tune, _ = trails(candidate.summary, best_tune)
        behind_validation, _ = trails(validation[candidate.name], best_validation)
        if not (behind_tune and behind_validation):
            carried.append((candidate, 'origin'))
    return carried


def stage2_settings(algorithm, params, combo):
    return stage_settings(STAGE2, algorithm, dict(params, **morph_params(*combo)))


def replay_clip(algorithm, params, combos, masks, row, root):
    """{combo: clip result} of the stage-1 metric after each morphology."""
    reader = MaskReader(Path(root) / row['masks'])
    try:
        shape = next(m.shape for m in masks if m is not None)
        stand_in = np.zeros(shape[:2] + (3,), np.uint8)
        runs = []
        for combo in combos:
            settings = stage2_settings(algorithm, params, combo)
            processor, check = replay_processor(algorithm, settings, masks)
            first = max(int(row['eval_first']), int(settings['warmup_frames']) + 1)
            scorer = ClipScorer(reader.instances, row['fps'], first, int(row['eval_last']))
            runs.append((combo, check, scorer, capture_masks(processor, repeat(stand_in, len(masks)))))
        empty = np.zeros(shape[:2], bool)
        for number in range(1, len(masks) + 1):
            prepared = prepare(reader.frame(number))
            for _, _, scorer, stream in runs:
                frame_number, mask, _ = next(stream)
                scorer.add(frame_number, empty if mask is None else mask > 0, prepared=prepared)
        out = {}
        for combo, check, scorer, stream in runs:
            stream.close()
            check()
            out[combo] = scorer.result()
        return out
    finally:
        for run in locals().get('runs', []):
            run[3].close()
        reader.close()


def _replay_task(task):
    algorithm, member, params, split, row, root, path, combos = task
    started = time.time()
    results = replay_clip(algorithm, params, combos, load_masks(Path(path)), row, root)
    return member, split, row['clip'], {combo_name(c): r for c, r in results.items()}, time.time() - started


def morph_cost(algorithm, params, rows, folder, member, root=ROOT, frames=COST_FRAMES):
    """{combo name: {'p50': ms, 'p95': ms}} of the processor's morphology step."""
    previous_threads, previous_mode = cv2.getNumThreads(), eval_events._deterministic
    configure_determinism(False)
    cv2.setNumThreads(-1)
    out = {}
    try:
        composites = [r for r in rows if r['source'] != 'procedural'] or rows
        limit = int(stage2_settings(algorithm, params, (0, 0))['warmup_frames']) + frames
        loaded = [load_masks(mask_path(folder, member, 'tune', row))[:limit] for row in composites]
        for combo in GRID:
            times = []
            settings = stage2_settings(algorithm, params, combo)
            for masks in loaded:
                limit = len(masks)
                processor, check = replay_processor(algorithm, settings, masks)
                stand_in = np.zeros(next(m.shape for m in masks if m is not None)[:2] + (3,), np.uint8)
                for _, mask, timings in capture_masks(processor, repeat(stand_in, limit)):
                    if mask is not None:
                        times.append(float(timings.get('morph', 0.0)))
                check()
            if not times:
                raise RuntimeError('{}: no post-warm-up masks to time'.format(combo_name(combo)))
            out[combo_name(combo)] = {'p50': float(np.percentile(times, 50)), 'p95': float(np.percentile(times, 95))}
    finally:
        configure_determinism(previous_mode)
        cv2.setNumThreads(previous_threads)
    return out


class Stage2:
    def __init__(self, algorithm, preset, folder=None, beam_folder=None, root=ROOT, labels=LABELS,
                 results=RESULTS):
        self.algorithm, self.preset = algorithm, preset
        self.folder = Path(folder or RUNS / 'stage2_{}_{}'.format(algorithm, preset))
        self.beam_folder = Path(beam_folder or BEAM_RUNS / '{}_{}'.format(algorithm, preset))
        self.root, self.labels, self.results = Path(root), Path(labels), Path(results)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.clips_path = self.folder / 'clips.jsonl'
        self.clips = {}
        if self.clips_path.is_file():
            for line in self.clips_path.read_text(encoding='utf-8').splitlines():
                if line.strip():
                    record = json.loads(line)
                    self.clips[(record['member'], record['split'], record['clip'])] = record
        beam_file = self.results / 'stage1_beam_{}_{}.json'.format(algorithm, preset)
        self.beam = json.loads(beam_file.read_text(encoding='utf-8'))
        self.members = [m for m in self.beam['members'] if m.get('kept', True)]

    @property
    def result_file(self):
        return self.results / 'stage2_{}_{}.json'.format(self.algorithm, self.preset)

    def replay(self, workers=4):
        tasks = []
        for member in self.members:
            for split in SPLITS:
                for row in select_rows(split, self.preset, self.labels):
                    done = self.clips.get((member['name'], split, row['clip']), {}).get('combos', {})
                    missing = [c for c in GRID if combo_name(c) not in done]
                    if not missing:
                        continue
                    path = mask_path(self.beam_folder, member['name'], split, row)
                    tasks.append((self.algorithm, member['name'], member['params'], split, row, str(self.root),
                                  str(path), missing))
        tasks.sort(key=lambda t: -int(t[4]['frames']))
        started = time.time()
        if workers <= 1:
            for task in tasks:
                self._store(*_replay_task(task))
        else:
            with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(True,)) as pool:
                for future in as_completed([pool.submit(_replay_task, t) for t in tasks]):
                    self._store(*future.result())
        LOG.info('%s %s: %d clip replays in %.0f s', self.algorithm, self.preset, len(tasks), time.time() - started)
        return time.time() - started if tasks else 0.0

    def _store(self, member, split, clip, combos, seconds):
        """Append the clip's record with the new grid points merged into the earlier ones."""
        old = self.clips.get((member, split, clip), {})
        record = {'member': member, 'split': split, 'clip': clip, 'combos': dict(old.get('combos', {}), **combos),
                  'seconds': old.get('seconds', 0.0) + seconds}
        self.clips[(member, split, clip)] = record
        with self.clips_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, default=float) + '\n')

    def summaries(self):
        """{(member, combo name, split): summary}."""
        out = {}
        for member in self.members:
            for split in SPLITS:
                rows = select_rows(split, self.preset, self.labels)
                records = [self.clips[(member['name'], split, r['clip'])] for r in rows]
                for combo in GRID:
                    name = combo_name(combo)
                    out[(member['name'], name, split)] = aggregate([r['combos'][name] for r in records])
        return out

    def run(self, workers=4, require_cost=True):
        """require_cost: refuse to select when a member's model p95 is missing
        (the rule would otherwise treat it as free)."""
        missing = [m['name'] for m in self.members if m.get('p95_ms') is None]
        if missing and require_cost:
            raise RuntimeError('{} {}: no model p95 for {}; run stage1_beam --phase cost first'.format(
                self.algorithm, self.preset, missing))
        replay_seconds = self.replay(workers)
        started = time.time()
        tune_rows = select_rows('tune', self.preset, self.labels)
        cost = {m['name']: morph_cost(self.algorithm, m['params'], tune_rows, self.beam_folder, m['name'], self.root)
                for m in self.members}
        cost_seconds = time.time() - started
        return self.write(cost, replay_seconds, cost_seconds)

    def write(self, costs, replay_seconds, cost_seconds):
        """costs: {member: {combo name: {'p50', 'p95'}}}."""
        summaries = self.summaries()
        model_p95 = {m['name']: m.get('p95_ms') for m in self.members}
        candidates, origin = [], {}
        for member in self.members:
            cost = costs[member['name']]
            for combo in GRID:
                name = combo_name(combo)
                p95 = None if model_p95[member['name']] is None else model_p95[member['name']] + cost[name]['p95']
                worst = self._worst(member['name'], combo, summaries)
                candidate = Candidate('{} {}'.format(member['name'], name), summaries[(member['name'], name, 'tune')],
                                      p95, worst['tune'])
                origin[candidate.name] = (member, combo, worst)
                candidates.append(candidate)
        budget = budget_for(self.algorithm)
        chosen = rank(candidates, TOP_K, budget)
        member_best = {}
        for member in self.members:
            own = rank([c for c in candidates if origin[c.name][0]['name'] == member['name']], 1, budget)
            if own:
                member_best[member['name']] = own[0]
        validation = {c.name: summaries[(origin[c.name][0]['name'], combo_name(origin[c.name][1]), 'validation')]
                      for c in candidates}
        member_of = {name: entry[0]['name'] for name, entry in origin.items()}
        carried = carry(chosen, member_best, validation, member_of) if chosen else []
        grid = [{'member': m['name'], 'morph_open_size': c[0], 'morph_close_size': c[1],
                 'tune': summaries[(m['name'], combo_name(c), 'tune')],
                 'validation': summaries[(m['name'], combo_name(c), 'validation')],
                 'morph_ms': costs[m['name']][combo_name(c)]} for m in self.members for c in GRID]
        out = {
            'stage': STAGE2.name, 'algorithm': self.algorithm, 'preset': self.preset,
            'dataset_version': _dataset_version(self.labels), 'commit': _commit(),
            'date': datetime.datetime.now().isoformat(timespec='seconds'),
            'grid_open': list(MORPH_OPEN), 'grid_close': list(MORPH_CLOSE),
            'note': 'open 1 is a 1x1 kernel: identical to open 0, evaluated once',
            'members': [{'name': m['name'], 'params': m['params'], 'p95_ms': m.get('p95_ms')} for m in self.members],
            'merged': self.beam.get('merged', []),
            'budget_ms': {'preferred': budget.preferred_ms, 'hard': budget.hard_ms},
            'carry_rule': 'best {} by the stage rule, plus the best grid point of every other beam member '
                          'within the required tolerance on TUNE or VALIDATION'.format(TOP_K),
            'candidates': [dict(self._entry(c, *origin[c.name], summaries, costs), carried=why,
                                remaining_ms=None if c.p95 is None else round(budget.hard_ms - c.p95, 2),
                                remaining_to_target_ms=None if c.p95 is None else round(budget.preferred_ms - c.p95, 2))
                           for c, why in carried],
            'grid': grid,
            'seconds': {'replay': round(replay_seconds, 1), 'cost': round(cost_seconds, 1),
                        'replay_total_cpu': round(sum(r['seconds'] for r in self.clips.values()), 1)},
        }
        self.result_file.parent.mkdir(parents=True, exist_ok=True)
        self.result_file.write_text(json.dumps(out, indent=1, default=float), encoding='utf-8')
        return out

    @staticmethod
    def _entry(candidate, member, combo, worst, summaries, costs):
        return {
            'member': member['name'], 'params': dict(member['params'], **morph_params(*combo)),
            'morph_open_size': combo[0], 'morph_close_size': combo[1],
            'tune': candidate.summary, 'validation': summaries[(member['name'], combo_name(combo), 'validation')],
            'before': {s: summaries[(member['name'], combo_name((0, 0)), s)] for s in SPLITS},
            'p95_ms': candidate.p95, 'morph_ms': costs[member['name']][combo_name(combo)], 'worst_neighbour': worst,
            'grid_edges': grid_edges(combo),
        }

    @staticmethod
    def _worst(member, combo, summaries):
        items = [(Candidate(combo_name(n), summaries[(member, combo_name(n), 'tune')]), n) for n in grid_neighbours(combo)
                 if (member, combo_name(n), 'tune') in summaries]
        worst = rank([c for c, _ in items], len(items))[-1]
        n = next(n for c, n in items if c is worst)
        return {'morph_open_size': n[0], 'morph_close_size': n[1], 'tune': worst.summary, 'neighbours': len(items)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--algorithm', required=True, choices=('gsoc', 'subsense'))
    parser.add_argument('--preset', required=True, choices=('day', 'night'))
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    configure_determinism(True)
    result = Stage2(args.algorithm, args.preset).run(args.workers)
    print(json.dumps({'chosen': [(c['member'], c['morph_open_size'], c['morph_close_size']) for c in result['candidates']],
                      'seconds': result['seconds']}))


if __name__ == '__main__':
    main()
