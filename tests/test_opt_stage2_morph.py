"""tools.opt.stage2_morph: morphology replayed on recorded stage-1 masks."""

import tempfile
import unittest
from itertools import repeat
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from tests.test_opt_stage1_beam import write_stage1
from tests.test_opt_stage_search import tiny_dataset
from tests.test_opt_stages import moving_frames
from tools.eval_events import configure_determinism
from tools.opt import stage2_morph
from tools.opt.replay import recording, replay_processor
from tools.opt.spaces import defaults_for
from tools.opt.stage1_beam import Beam
from tools.opt.stage_search import evaluate_clip, select_rows
from tools.opt import stages
from tools.opt.stage_rule import Candidate
from tools.opt.stages import STAGE1, capture_masks, mask_frames, stage_settings


def direct_masks(algorithm, settings, count=40):
    return [m for _, m, _ in mask_frames(moving_frames(count), algorithm, settings)]


class ReplayMorphologyTests(WatchdogTestCase):
    def test_replayed_morphology_equals_a_direct_run_and_open_1_equals_open_0(self):
        configure_determinism(True)
        for algorithm in ('gsoc', 'subsense'):
            raw = []
            with recording(algorithm, raw):
                direct_masks(algorithm, stage_settings(STAGE1, algorithm, {}))
            for combo in ((3, 7), (5, 0), (0, 9), (1, 5), (0, 5)):
                with self.subTest(algorithm=algorithm, combo=combo):
                    settings = stage2_morph.stage2_settings(algorithm, {}, combo)
                    direct = direct_masks(algorithm, settings)
                    processor, check = replay_processor(algorithm, settings, raw)
                    stand_in = np.zeros(raw[0].shape[:2] + (3,), np.uint8)
                    replayed = [m for _, m, _ in capture_masks(processor, repeat(stand_in, len(raw)))]
                    check()
                    self.assertEqual(len(replayed), len(direct))
                    for a, b in zip(direct, replayed):
                        self.assertTrue((a is None and b is None) or np.array_equal(a, b))
                    if combo == (1, 5):
                        open0 = direct_masks(algorithm, stage2_morph.stage2_settings(algorithm, {}, (0, 5)))
                        self.assertTrue(all((a is None and b is None) or np.array_equal(a, b)
                                            for a, b in zip(direct, open0)))

    def test_grid_neighbours_skip_open_1(self):
        self.assertEqual(stage2_morph.grid_neighbours((0, 0)), [(3, 0), (0, 3)])
        self.assertEqual(sorted(stage2_morph.grid_neighbours((3, 5))), [(0, 5), (3, 3), (3, 7), (5, 5)])


def cand(name, required, total=100):
    return Candidate(name, {'required_detected': required, 'required_total': total}, 10.0)


class CarryRuleTests(WatchdogTestCase):
    def test_every_origin_within_tolerance_on_either_split_is_carried(self):
        top = [cand('search a', 50), cand('search b', 50)]
        best = {'search': top[0], 'defaults': cand('defaults a', 49), 'logical': cand('logical a', 45),
                'weak': cand('weak a', 45)}
        validation = {'search a': {'required_detected': 30, 'required_total': 40},
                      'search b': {'required_detected': 30, 'required_total': 40},
                      'defaults a': {'required_detected': 20, 'required_total': 40},
                      'logical a': {'required_detected': 31, 'required_total': 40},
                      'weak a': {'required_detected': 20, 'required_total': 40}}
        member_of = {c.name: c.name.split(' ')[0] for c in list(top) + list(best.values())}
        carried = stage2_morph.carry(top, best, validation, member_of)
        self.assertEqual([(c.name, why) for c, why in carried],
                         [('search a', 'rule'), ('search b', 'rule'), ('defaults a', 'origin'),
                          ('logical a', 'origin')])

    def test_grid_is_extended_to_open_7_and_close_13(self):
        self.assertEqual(stage2_morph.EFFECTIVE_OPEN, (0, 3, 5, 7))
        self.assertEqual(stages.MORPH_CLOSE, (0, 3, 5, 7, 9, 11, 13))
        self.assertEqual(stage2_morph.grid_edges((7, 13)), ['morph_close_size', 'morph_open_size'])
        self.assertEqual(stage2_morph.grid_edges((5, 9)), [])


class Stage2RunTests(WatchdogTestCase):
    def test_stage2_scores_the_grid_and_no_morphology_equals_stage1(self):
        configure_determinism(True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'data'
            labels = tiny_dataset(root)
            dims = STAGE1.searched('gsoc')
            defaults = defaults_for(dims)
            results = Path(folder) / 'results'
            write_stage1(results, 'gsoc', defaults, dict(defaults, gsoc_alpha=0.02))
            beam = Beam('gsoc', 'day', Path(folder) / 'beam', root, labels, results)
            beam.record(workers=1)
            stage = stage2_morph.Stage2('gsoc', 'day', Path(folder) / 'stage2', beam.folder, root, labels, results)
            with self.assertRaises(RuntimeError):                     # no model p95 measured yet
                stage.run(workers=1)
            full = stage2_morph.GRID
            stage2_morph.GRID = [c for c in full if c[1] <= 3]
            try:
                stage.run(workers=1, require_cost=False)
            finally:
                stage2_morph.GRID = full
            first = len(stage.clips_path.read_text(encoding='utf-8').splitlines())
            out = stage.run(workers=1, require_cost=False)                   # adds only the missing grid points
            lines = stage.clips_path.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 2 * first)
            again = stage2_morph.Stage2('gsoc', 'day', stage.folder, beam.folder, root, labels, results)
            again.run(workers=1, require_cost=False)
            self.assertEqual(len(again.clips_path.read_text(encoding='utf-8').splitlines()), len(lines))
            self.assertGreaterEqual(len(out['candidates']), 2)
            for candidate in out['candidates']:
                self.assertIn(candidate['carried'], ('rule', 'origin'))
                self.assertIn('grid_edges', candidate)
            self.assertEqual(len(out['grid']), 3 * len(stage2_morph.GRID))
            for candidate in out['candidates']:
                self.assertIsNotNone(candidate['worst_neighbour'])
                self.assertIn('p95', candidate['morph_ms'])
            row = select_rows('tune', 'day', labels)[0]
            settings = stage_settings(STAGE1, 'gsoc', defaults)
            expected = evaluate_clip((row, root, 'gsoc', settings))
            record = stage.clips[('defaults', 'tune', row['clip'])]
            self.assertEqual(record['combos']['open0_close0'], expected)
            self.assertTrue(stage.result_file.is_file())
            from tools.opt.stage_report import _load, beam_report, load_results, stage2_report
            self.assertEqual(len(load_results(results)), 1)                 # beam files are not stage-1 results
            beam_text = beam_report(_load(results, 'stage1_beam_*.json'))
            self.assertIn('gsoc      day    logical     valid', beam_text)
            text = stage2_report(_load(results, 'stage2_*.json'))
            self.assertIn('before', text)
            self.assertIn('worst one-step grid neighbour', text)
            self.assertIn('carried to stage 3', text)


if __name__ == '__main__':
    unittest.main()
