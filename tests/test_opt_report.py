"""tools.opt.baseline.selection, tools.opt.report tables, tools.opt.cost_table.ends."""

import unittest

from tests import WatchdogTestCase

from tools.opt.baseline import live_rows, selection
from tools.opt.cost_table import ends
from tools.opt.report import baseline_tables, time_table


def summary(misses, desired, p95, fa=1.0):
    return {
        'required_misses': misses, 'required_total': 10, 'desired_weighted': desired,
        'desired_weighted_max': 6, 'fa_per_hour_real': fa, 'fa_per_hour_synthetic': 0.0,
        'fa_per_hour_composite_day': 0.0, 'tta_first_ms_p50': 400.0, 'tta_first_ms_p90': 900.0,
        'tta_motion_ms_p50': 300.0, 'tta_motion_ms_p90': 800.0, 'duplicates': 0,
        'frame_ms_p95_isolated': p95, 'required_misses_by_class': {}, 'desired_detected_by_kind': {},
        'other_detected': 0, 'other_total': 0, 'stage_ms_p95': {'apply': 9.0},
    }


class SelectionTests(WatchdogTestCase):
    def test_best_per_preset_and_split_follows_the_rule(self):
        records = [
            {'algorithm': 'subsense', 'tracker': 'simple', 'preset': 'day', 'split': 'validation',
             'summary': summary(1, 4, 28.0)},
            {'algorithm': 'gsoc', 'tracker': 'simple', 'preset': 'day', 'split': 'validation',
             'summary': summary(0, 2, 12.0)},
            {'algorithm': 'mog2', 'tracker': 'simple', 'preset': 'day', 'split': 'validation',
             'summary': summary(0, 2, 45.0)},
        ]
        result = selection(records)
        self.assertEqual(result['day/validation'], 'gsoc:simple')
        self.assertIsNone(result['night/validation'])
        self.assertIn('gsoc/simple', baseline_tables(records))


class LiveRowsTests(WatchdogTestCase):
    def test_live_runs_the_slowest_clip_and_one_real_clip(self):
        rows = [{'clip': 'cdnet/a.mp4', 'source': 'cdnet', 'fps': 15.0},
                {'clip': 'cdnet/b.mp4', 'source': 'cdnet', 'fps': 15.0},
                {'clip': 'composite/n.mp4', 'source': 'composite_nightneg', 'fps': 15.0},
                {'clip': 'cdnet/native.mp4', 'source': 'cdnet', 'fps': 30.0},
                {'clip': 'p.avi', 'source': 'procedural', 'fps': 15.0}]
        by_clip = {'cdnet/a.mp4': 10.0, 'cdnet/b.mp4': 12.0, 'composite/n.mp4': 47.0, 'p.avi': 60.0,
                   'cdnet/native.mp4': 90.0}
        # procedural and non-15 FPS clips are not live-simulated; the slowest other clip and the
        # first CDnet clip are
        self.assertEqual([r['clip'] for r in live_rows(rows, by_clip)], ['composite/n.mp4', 'cdnet/a.mp4'])
        by_clip['cdnet/a.mp4'] = 99.0
        self.assertEqual([r['clip'] for r in live_rows(rows, by_clip)], ['cdnet/a.mp4'])


class TableTests(WatchdogTestCase):
    def test_time_table_extrapolates_outer_and_inner(self):
        estimates = {'mog2': {'tune_frames': 1000, 'probe_s': 5.0, 'trackers': {
            'simple': {'record_s_per_frame': 0.01, 'replay_s_per_frame': 0.001},
            'ocsort': {'record_s_per_frame': 0.02, 'replay_s_per_frame': 0.002}}}}
        lines = time_table(estimates, outer=2, inner=3, workers=4).splitlines()
        # simple: outer 10 s + 5 s probe, inner 1 s: 2 * 15 + 2 * 3 * 1 = 36 s = 0.01 h
        self.assertEqual(lines[1].split()[3:6], ['15', '1', '0.0'])
        # ocsort: outer 25 s, inner 2 s: 2 * 25 + 2 * 3 * 2 = 62 s; all = 98 s
        self.assertEqual(lines[2].split()[3:5], ['25', '2'])
        self.assertEqual(lines[3].split()[-2:], ['0.0', '0.0'])
        big = {'subsense': dict(estimates['mog2'], tune_frames=100000)}
        # simple: outer 1005 s, inner 100 s: 50 * 1005 + 15000 * 100 = 1550250 s = 430.6 h
        self.assertEqual(time_table(big).splitlines()[1].split()[-1], '430.6')

    def test_cost_ends(self):
        self.assertEqual(ends({'type': 'int', 'low': 1, 'high': 4, 'step': 1}), (1, 4))
        self.assertEqual(ends({'type': 'choice', 'values': [0, 3, 5, 7]}), (0, 7))
        self.assertEqual(ends({'type': 'choice', 'values': [-1.0, 0.002, 0.02]}), (-1.0, 0.02))
        self.assertEqual(ends({'type': 'choice', 'values': [True, False]}), (True, False))


if __name__ == '__main__':
    unittest.main()
