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
        point = Point(16, 80, 0.2)
        self.assertEqual(stage3_blobs.SELECTED_MIN_AREA, 80)               # user decision after stage 3
        self.assertEqual(sorted(stage3_blobs.neighbours(point)),            # min_area fixed; distance 20 > 18
                         sorted([Point(16, 80, 0.0), Point(16, 80, 0.3), Point(12, 80, 0.2), Point(18, 80, 0.2)]))
        self.assertIn(Point(18, 80, 0.2), stage3_blobs.POINTS)                # 18 = the decision's limit
        self.assertEqual(stage3_blobs.grid_edges(point), [])
        self.assertEqual(stage3_blobs.grid_edges(Point(8, 80, 0.4)),
                         ['fill_ratio=0.4', 'blob_merge_distance=8'])

    def test_merge_limit_allows_at_most_5_points_above_distance_16_and_distance_18(self):
        merge = {16: 0.10, 12: 0.12, 8: 0.16, 18: 0.15, 20: 0.11}
        rate = lambda d: {'merge_rate': merge[d]}                                    # noqa: E731
        self.assertTrue(stage3_blobs.merge_allowed(12, rate(12), rate(16)))
        self.assertFalse(stage3_blobs.merge_allowed(8, rate(8), rate(16)))           # +6 points
        self.assertFalse(stage3_blobs.merge_allowed(20, rate(20), rate(16)))         # distance > 18
        self.assertTrue(stage3_blobs.merge_allowed(18, rate(18), rate(16)))          # +5 points
        self.assertFalse(stage3_blobs.merge_allowed(18, {'merge_rate': 0.151}, rate(16)))
        self.assertTrue(stage3_blobs.merge_allowed(12, {'merge_rate': float('nan')}, rate(16)))


class KeptChoiceTests(WatchdogTestCase):
    def test_day_keeps_the_stage3_choice_when_it_satisfies_the_merge_rule(self):
        kept = stage3_blobs.KEPT_CHOICES[('subsense', 'day')]
        self.assertEqual([(k, p, why) for k, p, why in kept][0],
                         ('search_open5_close11', Point(16, 80, 0.3), 'rule'))
        rate = {'merge_rate': 0.05}
        summaries = {(k, p, 'tune'): rate for k, p, _ in kept}
        summaries.update({(k, p._replace(distance=16), 'tune'): rate for k, p, _ in kept})
        self.assertEqual(stage3_blobs.kept_choices('subsense', 'day', summaries), kept)
        self.assertIsNone(stage3_blobs.kept_choices('gsoc', 'day', summaries))           # d20 broke the rule
        self.assertIsNone(stage3_blobs.kept_choices('subsense', 'night', summaries))
        broken = [('c', Point(20, 80, 0.3), 'rule')]
        stage3_blobs.KEPT_CHOICES[('x', 'day')] = broken
        try:
            self.assertIsNone(stage3_blobs.kept_choices('x', 'day', {}))
        finally:
            del stage3_blobs.KEPT_CHOICES[('x', 'day')]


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
            # a cache without some points (an older grid) is topped up, the other points are kept
            records = [json.loads(l) for l in again.clips_path.read_text(encoding='utf-8').splitlines()]
            name = stage3_blobs.point_name(Point(18, 80, 0.2))
            kept = records[0]['points'][stage3_blobs.point_name(Point(16, 80, 0.2))]
            for record in records:
                record['points'].pop(name)
            again.clips_path.write_text(''.join(json.dumps(r) + chr(10) for r in records), encoding='utf-8')
            topped = stage3_blobs.Stage3('gsoc', 'day', stage.folder, beam.folder, root, labels, results)
            topped.run(workers=1)
            first = topped.clips[(records[0]['combo'], records[0]['split'], records[0]['clip'])]
            self.assertIn(name, first['points'])
            self.assertEqual(first['points'][stage3_blobs.point_name(Point(16, 80, 0.2))], kept)

            self.assertGreaterEqual(len(out['candidates']), 2)
            self.assertEqual(len(out['grid_a_best']), 2)
            self.assertLessEqual(len(out['grid_b']), 6)                     # distances 8, 12 and 18
            for name in out['grid_b']:
                self.assertNotIn('d20_', name)
            for candidate in out['candidates']:
                self.assertIn(candidate['carried'], ('rule', 'origin'))
                self.assertNotEqual(candidate['combo'], 'defaults_open0_close0')     # references never win
                self.assertIn(candidate['blob_merge_distance'], (8, 12, 16, 18, 20))
                self.assertIn('p95', candidate['blob_ms'])
                self.assertGreater(candidate['p95_ms'], candidate['stage2_p95_ms'])
                self.assertIsNotNone(candidate['worst_neighbour'])
                self.assertIn('merge_rate', candidate['validation'])
                self.assertLessEqual(candidate['blob_merge_distance'], 18)
                self.assertEqual(candidate['min_area_px'], 80)
                for split in ('tune', 'validation'):
                    self.assertIn('strict', candidate['group_misses'][split])
                    self.assertIn('group', candidate['group_misses'][split])
                    self.assertLessEqual(candidate['group_misses'][split]['group'],
                                         candidate['group_misses'][split]['strict'])
                self.assertIn('birds', candidate)
            for item in out['merge_check']:
                self.assertEqual(item['check_matches_stage2'], {'tune': True, 'validation': True}, item['combo'])

            from tools.opt.stage_report import _load, stage3_report
            text = stage3_report(_load(results, 'stage3_*.json'))
            for needle in ('before', 'merge', 'split', 'carried to stage 4', 'worst one-step neighbour',
                           'strict / group misses', 'approaching birds'):
                self.assertIn(needle, text)


if __name__ == '__main__':
    unittest.main()
