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


NEW_SETTINGS = {
    'tracker_center_gate': 2.5,
    'alert_dedup_iou': 0.3,
    'tracker_motion_window': 6,
    'tracker_min_displacement_bodies': 0.4,
    'tracker_path_efficiency': 0.6,
    'tracker_direction_consistency': 0.3,
    'tracker_min_size_growth': 1.5,
    'tracker_size_growth_cv': 0.8,
    'tracker_stillness_bodies': 0.2,
    'tracker_gating_factor': 2.0,
}

class NewTrackingSettingsTests(WatchdogTestCase):
    def test_all_new_settings_are_registered_with_current_defaults(self):
        for key, default in NEW_SETTINGS.items():
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertTrue(spec.new)
                self.assertEqual(spec.default, default)
                self.assertEqual(DEFAULT_SETTINGS[key], default)
                self.assertTrue(spec.what)

    def test_tracking_keys_are_classified_and_visible(self):
        for tracker_type in ('simple', 'ocsort'):
            visible = params.visible_tracker_keys(tracker_type)
            for key in NEW_SETTINGS:
                if not key.startswith('tracker_'):
                    continue
                with self.subTest(tracker=tracker_type, key=key):
                    classification = dict(
                        (item, tracker_class)
                        for item, tracker_class, _ in params.tracker_classification()
                    )
                    if key == 'tracker_center_gate':
                        self.assertEqual(classification[key], params.TRACKER_SIMPLE)
                        if tracker_type == 'simple':
                            self.assertIn(key, visible)
                        else:
                            self.assertNotIn(key, visible)
                        continue
                    self.assertEqual(classification[key], params.TRACKER_COMMON)
                    self.assertIn(key, visible)
    def test_simple_tracker_reads_new_settings(self):
        settings = dict(DEFAULT_SETTINGS)
        settings.update(
            tracker_center_gate=0.1,
            tracker_motion_window=7,
            tracker_min_displacement_bodies=0.2,
            tracker_path_efficiency=0.4,
            tracker_direction_consistency=0.5,
            tracker_min_size_growth=1.2,
            tracker_size_growth_cv=0.5,
            tracker_stillness_bodies=0.3,
            tracker_gating_factor=4.0,
        )
        tracker = SimpleTracker()
        tracker.update_settings(settings)

        self.assertEqual(tracker.center_gate, 0.1)
        confirmer = tracker.motion_confirmer
        self.assertEqual(confirmer.window, 7)
        self.assertEqual(confirmer.min_displacement_bodies, 0.2)
        self.assertEqual(confirmer.path_efficiency, 0.4)
        self.assertEqual(confirmer.direction_consistency, 0.5)
        self.assertEqual(confirmer.min_size_growth, 1.2)
        self.assertEqual(confirmer.size_growth_cv, 0.5)
        self.assertEqual(confirmer.stillness_bodies, 0.3)
        self.assertEqual(confirmer.gating_factor, 4.0)

    def test_ocsort_tracker_reads_shared_motion_settings(self):
        settings = dict(DEFAULT_SETTINGS, tracker_type='ocsort')
        settings.update(
            tracker_motion_window=7,
            tracker_min_displacement_bodies=0.2,
            tracker_path_efficiency=0.4,
            tracker_direction_consistency=0.5,
            tracker_min_size_growth=1.2,
            tracker_size_growth_cv=0.5,
            tracker_stillness_bodies=0.3,
            tracker_gating_factor=4.0,
        )
        tracker = OCSortTracker(settings)
        confirmer = tracker.motion_confirmer
        self.assertEqual(confirmer.window, 7)
        self.assertEqual(confirmer.min_displacement_bodies, 0.2)
        self.assertEqual(confirmer.path_efficiency, 0.4)
        self.assertEqual(confirmer.direction_consistency, 0.5)
        self.assertEqual(confirmer.min_size_growth, 1.2)
        self.assertEqual(confirmer.size_growth_cv, 0.5)
        self.assertEqual(confirmer.stillness_bodies, 0.3)
        self.assertEqual(confirmer.gating_factor, 4.0)

    def test_legacy_percent_of_diagonal_keys_are_ignored(self):
        settings = dict(
            DEFAULT_SETTINGS,
            tracker_displacement_pct=0.0,
            tracker_net_displacement_pct=0.0,
        )
        tracker = SimpleTracker()
        tracker.update_settings(settings)

        self.assertEqual(
            tracker.motion_confirmer.min_displacement_bodies,
            DEFAULT_SETTINGS['tracker_min_displacement_bodies'],
        )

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
