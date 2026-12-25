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
    'tracker_sigma_floor_px': 0.4,
    'tracker_max_step_bodies': 0.45,
    'tracker_max_age': 5,
    'tracker_box_memory_s': 3.0,
    'ocsort_center_gate_bodies': 2.5,
    'ocsort_ioumin_threshold': 0.2,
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
    'ocsort_min_hits',
    'ocsort_iou_threshold',
    'ocsort_delta_t',
    'ocsort_asso_func',
    'ocsort_inertia',
    'ocsort_center_gate_bodies',
    'ocsort_ioumin_threshold',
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

    def test_ocsort_center_gate_fallback_is_configurable(self):
        settings = dict(DEFAULT_SETTINGS, tracker_type='ocsort')
        tracker = OCSortTracker(settings)

        self.assertEqual(tracker.tracker.center_gate_bodies, 2.5)

        tracker.update_settings(dict(settings, ocsort_center_gate_bodies=0.0))
        self.assertEqual(tracker.tracker.center_gate_bodies, 0.0)

    def test_the_centre_gate_of_the_simple_tracker(self):
        for gate, tracks in ((2.5, 1), (0.01, 2)):
            with self.subTest(gate=gate):
                tracker = SimpleTracker()
                tracker.update_settings(dict(DEFAULT_SETTINGS, tracker_center_gate=gate))
                tracker.set_frame_size(640, 480)
                tracker.update([(100, 100, 120, 120)], 1, 0.0)
                tracker.update([(130, 100, 150, 120)], 2, 0.04)          # no overlap, 1.5 bodies away
                self.assertEqual(len(tracker.tracks), tracks)

    def test_processor_reads_alert_dedup_iou(self):
        settings = dict(DEFAULT_SETTINGS, alert_dedup_iou=0.75)
        processor = GSOCFrameProcessor(settings)
        self.assertEqual(processor.alert_dedup_iou, 0.75)


if __name__ == '__main__':
    unittest.main()
