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


class RealisticShapeClipTests(unittest.TestCase):
    """The added true-event clips must have the advertised blob geometry."""

    @staticmethod
    def _largest_blob_stats(spec, frames_to_check=30, merge_distance=4):
        import cv2
        import numpy as np
        from library.Blob import extract_blobs
        from tools.make_eval_clips import iter_spec_frames

        fills, areas = [], []
        start = spec['first_frame'] + 5
        for index, frame in enumerate(iter_spec_frames(spec), start=1):
            if index < start:
                continue
            if index >= start + frames_to_check:
                break
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            mask = ((gray > 150) * 255).astype(np.uint8)
            blobs = extract_blobs(mask, min_distance=merge_distance, min_area=1)
            largest = max(blobs, key=lambda blob: blob.area)
            fills.append(largest.fill)
            areas.append(largest.area)
        return sorted(fills)[len(fills) // 2], sorted(areas)[len(areas) // 2]

    def _spec(self, name):
        from tools.make_eval_clips import build_specs
        return next(spec for spec in build_specs() if spec['name'] == name)

    def test_silhouette_walkers_have_person_like_fill_ratio(self):
        for name in ('silhouette_walk_15fps.avi', 'silhouette_walk_25fps.avi'):
            with self.subTest(name=name):
                fill, _ = self._largest_blob_stats(self._spec(name))
                self.assertGreaterEqual(fill, 0.45)
                self.assertLessEqual(fill, 0.65)

    def test_small_movers_have_requested_areas(self):
        for name, target in (
            ('small_mover_60px.avi', 60),
            ('small_mover_120px.avi', 120),
            ('small_mover_250px.avi', 250),
        ):
            with self.subTest(name=name):
                _, area = self._largest_blob_stats(self._spec(name))
                self.assertLessEqual(abs(area - target), target * 0.1)

    def test_vehicle_shape_fill_ratio_is_about_point_eight(self):
        fill, _ = self._largest_blob_stats(self._spec('vehicle_shape_25fps.avi'))
        self.assertGreaterEqual(fill, 0.75)
        self.assertLessEqual(fill, 0.85)
