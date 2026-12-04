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
            out = stage.run(workers=1, require_cost=False)
            self.assertEqual(len(out['candidates']), 2)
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


if __name__ == '__main__':
    unittest.main()
