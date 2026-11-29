import unittest

from tests import WatchdogTestCase
from pathlib import Path

import params
from tools.make_eval_clips import (
    DEFAULT_OUTPUT_DIR,
    NEGATIVE_KINDS,
    build_labels,
    build_specs,
    negative_minutes,
)


class MakeEvalClipsTests(WatchdogTestCase):
    def test_default_output_directory_is_stable_and_gitignored(self):
        repository = Path(__file__).resolve().parents[1]

        self.assertEqual(DEFAULT_OUTPUT_DIR, repository / 'eval_clips')
        self.assertIn('eval_clips/', (repository / '.gitignore').read_text(
            encoding='utf-8'
        ))

    def test_specs_include_both_person_frame_rates_and_vehicles(self):
        specs = build_specs()

        fps_values = {spec['fps'] for spec in specs if not spec['negative']}
        kinds = {spec['kind'] for spec in specs if not spec['negative']}
        self.assertIn(15.0, fps_values)
        self.assertIn(25.0, fps_values)
        self.assertIn('person_walker', kinds)
        self.assertIn('vehicle', kinds)

    def test_negative_specs_cover_all_requested_artifacts_and_ten_minutes(self):
        specs = build_specs()
        negatives = [spec for spec in specs if spec['negative']]

        self.assertEqual({spec['kind'] for spec in negatives}, NEGATIVE_KINDS)
        self.assertGreaterEqual(negative_minutes(specs), 10.0)

    def test_labels_mark_still_first_clips_and_negative_clips(self):
        specs = build_specs()
        labels = build_labels(specs)
        by_name = {label.clip: label for label in labels}

        still_first = by_name['static_then_slow.avi']
        self.assertEqual(still_first.first_frame, 1)
        self.assertEqual(still_first.motion_start_frame, 61)

        negative = by_name['rigid_sway.avi']
        self.assertTrue(negative.negative)
        self.assertEqual(negative.first_frame, 1)
        self.assertEqual(negative.fps, 10.0)

        walker = by_name['person_walk_15fps.avi']
        self.assertFalse(walker.negative)
        self.assertEqual(walker.motion_start_frame, walker.first_frame)

    def test_registry_defaults_are_used_by_evaluator(self):
        self.assertEqual(params.PARAM_SPECS['tracker_min_displacement_bodies'].default, 0.25)
        self.assertEqual(params.PARAM_SPECS['tracker_t_stat_min'].default, 5.0)
        self.assertEqual(params.PARAM_SPECS['tracker_straightness_min'].default, 0.7)


if __name__ == '__main__':
    unittest.main()
