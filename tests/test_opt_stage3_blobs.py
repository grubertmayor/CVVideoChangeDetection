"""tools.opt.stage3_blobs: blob merge and filters replayed on the stage-2 masks."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

from tests.test_opt_stage1_beam import write_stage1
from tests.test_opt_stage_search import tiny_dataset
from tools.eval_events import configure_determinism
from tools.opt import stage2_morph, stage3_blobs
from tools.opt.blob_metrics import Point
from tools.opt.spaces import defaults_for
from tools.opt.stage1_beam import Beam
from tools.opt.stages import STAGE1, morph_params


class GridTests(WatchdogTestCase):
    def test_neighbours_and_edges(self):
        point = Point(16, 10, 0.2)
        self.assertEqual(sorted(stage3_blobs.neighbours(point)),
                         sorted([Point(16, 5, 0.2), Point(16, 20, 0.2), Point(16, 10, 0.0), Point(16, 10, 0.3),
                                 Point(12, 10, 0.2), Point(20, 10, 0.2)]))
        self.assertEqual(stage3_blobs.grid_edges(point), [])
        self.assertEqual(stage3_blobs.grid_edges(Point(20, 80, 0.4)),
                         ['min_area=80', 'fill_ratio=0.4', 'blob_merge_distance=20'])
        self.assertEqual(stage3_blobs.grid_edges(Point(16, 5, 0.0)), ['min_area=5'])


class Stage3RunTests(WatchdogTestCase):
    def test_stage3_selects_blob_settings_and_reproduces_stage2_without_filters(self):
        configure_determinism(True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'data'
            labels = tiny_dataset(root)
            defaults = defaults_for(STAGE1.searched('gsoc'))
            results = Path(folder) / 'results'
            write_stage1(results, 'gsoc', defaults, dict(defaults, gsoc_alpha=0.02))
            beam = Beam('gsoc', 'day', Path(folder) / 'beam', root, labels, results)
            beam.record(workers=1)
            full = stage2_morph.GRID
            stage2_morph.GRID = [(0, 0), (0, 3), (0, 11), (0, 13)]
            try:
                stage2_morph.Stage2('gsoc', 'day', Path(folder) / 'stage2', beam.folder, root, labels,
                                    results).run(workers=1, require_cost=False)
            finally:
                stage2_morph.GRID = full
            stage2_file = results / 'stage2_gsoc_day.json'
            stage2 = json.loads(stage2_file.read_text(encoding='utf-8'))
            wide = next(g for g in stage2['grid'] if g['member'] == 'defaults' and g['morph_open_size'] == 0 and g['morph_close_size'] == 13)
            member = next(m for m in stage2['members'] if m['name'] == 'defaults')
            stage2['candidates'] = [dict(c, p95_ms=10.0) for c in stage2['candidates'] if c['morph_close_size'] != 0] + [{
                'member': 'defaults', 'params': dict(member['params'], **morph_params(0, 13)),
                'morph_open_size': 0, 'morph_close_size': 13, 'p95_ms': 11.0, 'carried': 'origin',
                'tune': wide['tune'], 'validation': wide['validation']}]
            stage2_file.write_text(json.dumps(stage2), encoding='utf-8')

            stage = stage3_blobs.Stage3('gsoc', 'day', Path(folder) / 'stage3', beam.folder, root, labels, results)
            self.assertIn('defaults_open0_close0', stage.combos)             # reference for the wide closing
            self.assertTrue(stage.combos['defaults_open0_close0']['reference'])
            out = stage.run(workers=1)
            lines = len(stage.clips_path.read_text(encoding='utf-8').splitlines())
            again = stage3_blobs.Stage3('gsoc', 'day', stage.folder, beam.folder, root, labels, results)
            again.run(workers=1)                                             # resumable: nothing replayed
            self.assertEqual(len(again.clips_path.read_text(encoding='utf-8').splitlines()), lines)

            self.assertGreaterEqual(len(out['candidates']), 2)
            self.assertEqual(len(out['grid_a_best']), 2)
            self.assertEqual(len(out['grid_b']), 6)
            for candidate in out['candidates']:
                self.assertIn(candidate['carried'], ('rule', 'origin'))
                self.assertNotEqual(candidate['combo'], 'defaults_open0_close0')     # references never win
                self.assertIn(candidate['blob_merge_distance'], (8, 12, 16, 20))
                self.assertIn('p95', candidate['blob_ms'])
                self.assertGreater(candidate['p95_ms'], candidate['stage2_p95_ms'])
                self.assertIsNotNone(candidate['worst_neighbour'])
                self.assertIn('merge_rate', candidate['validation'])
            for item in out['merge_check']:
                self.assertEqual(item['check_matches_stage2'], {'tune': True, 'validation': True}, item['combo'])

            from tools.opt.stage_report import _load, stage3_report
            text = stage3_report(_load(results, 'stage3_*.json'))
            for needle in ('before', 'merge', 'split', 'carried to stage 4', 'worst one-step neighbour'):
                self.assertIn(needle, text)


if __name__ == '__main__':
    unittest.main()
