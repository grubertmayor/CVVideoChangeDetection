import unittest

from tests import WatchdogTestCase

from app import DEFAULT_SETTINGS
from frame_processor import (
    BaseProcessor,
    GSOCFrameProcessor,
    SimpleTracker,
)
import params


NEW_SETTINGS = {
    'tracker_center_gate': 2.5,
    'alert_dedup_iou': 0.3,
    'tracker_motion_window': 3,
    'tracker_net_displacement_pct': 10.0,
    'tracker_path_efficiency': 0.0,
    'tracker_direction_consistency': 0.0,
    'tracker_size_change_weight': 1.0,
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

    def test_tracking_keys_are_classified_and_visible_with_simple_tracker(self):
        visible = params.visible_tracker_keys('simple')
        for key in NEW_SETTINGS:
            if key.startswith('tracker_'):
                with self.subTest(key=key):
                    self.assertIn(key, visible)
                    self.assertEqual(
                        dict(
                            (key, tracker_class)
                            for key, tracker_class, _ in params.tracker_classification()
                        )[key],
                        params.TRACKER_SIMPLE,
                    )

    def test_simple_tracker_reads_new_settings(self):
        settings = dict(DEFAULT_SETTINGS)
        settings.update(
            tracker_center_gate=0.1,
            tracker_motion_window=2,
            tracker_net_displacement_pct=7.5,
            tracker_path_efficiency=0.4,
            tracker_direction_consistency=0.5,
            tracker_size_change_weight=1.5,
            tracker_gating_factor=4.0,
        )
        tracker = SimpleTracker()
        tracker.update_settings(settings)

        self.assertEqual(tracker.center_gate, 0.1)
        self.assertEqual(tracker.motion_window, 2)
        self.assertEqual(tracker.net_displacement_pct, 7.5)
        self.assertEqual(tracker.path_efficiency, 0.4)
        self.assertEqual(tracker.direction_consistency, 0.5)
        self.assertEqual(tracker.size_change_weight, 1.5)
        self.assertEqual(tracker.gating_factor, 4.0)

    def test_legacy_overrides_stay_effective_when_new_keys_are_default(self):
        settings = dict(
            DEFAULT_SETTINGS,
            tracker_confirm_n=1,
            tracker_displacement_pct=0.0,
        )
        tracker = SimpleTracker()
        tracker.update_settings(settings)

        self.assertEqual(tracker.motion_window, 1)
        self.assertEqual(tracker.net_displacement_pct, 0.0)

        settings['tracker_motion_window'] = 2
        settings['tracker_net_displacement_pct'] = 7.5
        tracker.update_settings(settings)
        self.assertEqual(tracker.motion_window, 2)
        self.assertEqual(tracker.net_displacement_pct, 7.5)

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
