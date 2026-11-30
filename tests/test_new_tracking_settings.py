import unittest

from tests import WatchdogTestCase

from app import DEFAULT_SETTINGS
from frame_processor import (
    BaseProcessor,
    GSOCFrameProcessor,
    SimpleTracker,
    OCSortTracker,
)
import params


CURRENT_NEW_SETTINGS = {
    'tracker_center_gate': 2.5,
    'alert_dedup_iou': 0.3,
    'tracker_min_displacement_bodies': 0.25,
    'tracker_t_stat_min': 5.0,
    'tracker_straightness_min': 0.7,
    'tracker_stat_window_min': 4,
    'tracker_stat_window_max': 24,
    'tracker_sigma_floor_px': 0.4,
    'tracker_min_size_growth': 1.5,
    'tracker_size_growth_cv': 0.8,
    'tracker_stillness_bodies': 0.2,
    'tracker_max_step_bodies': 0.6,
    'tracker_max_age': 15,
    'ocsort_center_gate_bodies': 2.5,
}
NEUTRALIZED_KEYS = (
    'tracker_motion_window',
    'tracker_path_efficiency',
    'tracker_direction_consistency',
    'tracker_gating_factor',
    'tracker_displacement_pct',
    'tracker_net_displacement_pct',
    'tracker_size_change_weight',
)
COMMON_KEYS = frozenset(
    key for key in CURRENT_NEW_SETTINGS
    if key.startswith('tracker_') and key != 'tracker_center_gate'
)
SIMPLE_KEYS = frozenset({
    'tracker_iou_threshold',
    'tracker_ioumin_threshold',
    'tracker_confirm_n',
    'tracker_confirm_m',
    'tracker_center_gate',
})
OCSORT_KEYS = frozenset({
    'ocsort_det_thresh',
    'ocsort_min_hits',
    'ocsort_iou_threshold',
    'ocsort_delta_t',
    'ocsort_asso_func',
    'ocsort_inertia',
    'ocsort_use_byte',
    'ocsort_center_gate_bodies',
})


class NewTrackingSettingsTests(WatchdogTestCase):
    def test_all_current_settings_are_registered_with_expected_defaults(self):
        for key, default in CURRENT_NEW_SETTINGS.items():
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertTrue(spec.ui)
                self.assertTrue(spec.new)
                self.assertTrue(spec.what)
                self.assertEqual(spec.default, default)
                self.assertEqual(DEFAULT_SETTINGS[key], default)

    def test_tracking_keys_are_classified_and_visible(self):
        classification = dict(
            (key, tracker_class)
            for key, tracker_class, _ in params.tracker_classification()
        )
        for tracker_type in ('simple', 'ocsort'):
            visible = params.visible_tracker_keys(tracker_type)
            with self.subTest(tracker=tracker_type):
                for key in COMMON_KEYS:
                    self.assertEqual(classification[key], params.TRACKER_COMMON)
                    self.assertIn(key, visible)
                for key in SIMPLE_KEYS:
                    if key == 'tracker_center_gate':
                        self.assertEqual(classification[key], params.TRACKER_SIMPLE)
                    if tracker_type == 'simple' or key in COMMON_KEYS:
                        self.assertIn(key, visible)
                    else:
                        self.assertNotIn(key, visible)
                for key in OCSORT_KEYS:
                    self.assertEqual(classification[key], params.TRACKER_OCSORT)
                    if tracker_type == 'ocsort':
                        self.assertIn(key, visible)
                    else:
                        self.assertNotIn(key, visible)
                for key in NEUTRALIZED_KEYS:
                    self.assertNotIn(key, visible)

    def test_both_trackers_read_the_shared_statistical_settings(self):
        overrides = dict(
            tracker_min_displacement_bodies=0.3,
            tracker_t_stat_min=7.0,
            tracker_straightness_min=0.85,
            tracker_stat_window_min=5,
            tracker_stat_window_max=30,
            tracker_sigma_floor_px=0.8,
            tracker_min_size_growth=1.2,
            tracker_size_growth_cv=0.5,
            tracker_stillness_bodies=0.3,
            tracker_max_step_bodies=1.25,
        )
        simple = SimpleTracker()
        simple.update_settings(dict(DEFAULT_SETTINGS, **overrides))
        ocsort = OCSortTracker(dict(DEFAULT_SETTINGS, tracker_type='ocsort', **overrides))

        for confirmer in (simple.motion_confirmer, ocsort.motion_confirmer):
            with self.subTest(confirmer=confirmer):
                self.assertEqual(confirmer.min_displacement_bodies, 0.3)
                self.assertEqual(confirmer.t_min, 7.0)
                self.assertEqual(confirmer.straightness_min, 0.85)
                self.assertEqual(confirmer.stat_window_min_base, 5)
                self.assertEqual(confirmer.stat_window_max_base, 30)
                self.assertEqual(confirmer.sigma_floor_px, 0.8)
                self.assertEqual(confirmer.min_size_growth, 1.2)
                self.assertEqual(confirmer.size_growth_cv, 0.5)
                self.assertEqual(confirmer.stillness_bodies, 0.3)
                self.assertEqual(confirmer.max_step_bodies, 1.25)

    def test_ocsort_center_gate_fallback_is_configurable(self):
        settings = dict(DEFAULT_SETTINGS, tracker_type='ocsort')
        tracker = OCSortTracker(settings)

        self.assertEqual(tracker.tracker.center_gate_bodies, 2.5)

        tracker.update_settings(dict(settings, ocsort_center_gate_bodies=0.0))
        self.assertEqual(tracker.tracker.center_gate_bodies, 0.0)

    def test_legacy_heuristic_keys_are_present_but_ignored(self):
        settings = dict(
            DEFAULT_SETTINGS,
            tracker_motion_window=2,
            tracker_path_efficiency=0.0,
            tracker_direction_consistency=-1.0,
            tracker_gating_factor=9.0,
            tracker_displacement_pct=0.0,
            tracker_net_displacement_pct=0.0,
            tracker_size_change_weight=0.0,
        )
        tracker = SimpleTracker()
        tracker.update_settings(settings)

        confirmer = tracker.motion_confirmer
        self.assertEqual(confirmer.stat_window_min_base, DEFAULT_SETTINGS[
            'tracker_stat_window_min'
        ])
        self.assertEqual(confirmer.stat_window_max_base, DEFAULT_SETTINGS[
            'tracker_stat_window_max'
        ])
        self.assertEqual(confirmer.t_min, DEFAULT_SETTINGS['tracker_t_stat_min'])
        self.assertEqual(confirmer.straightness_min, DEFAULT_SETTINGS[
            'tracker_straightness_min'
        ])
        for key in NEUTRALIZED_KEYS:
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertFalse(spec.ui)
                self.assertIn('не впливає', spec.tooltip.lower())

    def test_default_center_gate_keeps_existing_match_behavior(self):
        settings = dict(DEFAULT_SETTINGS)
        tracker = SimpleTracker()
        tracker.update_settings(settings)
        tracker.set_frame_size(640, 480)
        box = (100.0, 100.0, 120.0, 120.0)
        track = tracker._new_track(box, 1)
        moved = (130.0, 100.0, 150.0, 120.0)

        self.assertIsNotNone(tracker._match_score(track, moved, 2))

        tracker.center_gate = 0.01
        self.assertIsNone(tracker._match_score(track, moved, 2))

    def test_processor_reads_alert_dedup_iou(self):
        settings = dict(DEFAULT_SETTINGS, alert_dedup_iou=0.75)
        processor = GSOCFrameProcessor(settings)
        self.assertEqual(processor.alert_dedup_iou, 0.75)


if __name__ == '__main__':
    unittest.main()
