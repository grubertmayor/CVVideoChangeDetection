import re
import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from frame_processor import (
    DEFAULT_GSOC_SETTINGS,
    DEFAULT_MOG2_SETTINGS,
    FrameProcessor,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
)


def settings():
    return {
        'background_frames': 3,
        'signal_frames': 2,
        'artifact_sensitivity': 50,
        'artifact_stable_frames': 3,
        'threshold': 40,
        'min_area_px': 10,
        'background_adaptation': 100,
    }


class FrameProcessorTests(WatchdogTestCase):
    def test_calibration_enables_detection_after_requested_frames(self):
        processor = FrameProcessor(settings())
        processor.start_calibration(2)
        frame = np.full((48, 64, 3), 100, dtype=np.uint8)

        first = processor.process_frame(frame)
        second = processor.process_frame(frame)

        self.assertTrue(first['calibrating'])
        self.assertFalse(first['detection_enabled'])
        self.assertFalse(second['calibrating'])
        self.assertTrue(second['detection_enabled'])
        self.assertEqual(second['frame'].shape, frame.shape)

    def test_suspicious_frame_is_detected_but_not_adapted_into_background(self):
        processor = FrameProcessor(settings())
        background = np.full((48, 64), 100, dtype=np.uint8)
        processor.set_background([background])

        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        result = processor.process_frame(frame, use_artifact_filter=True)

        self.assertTrue(result['artifact_suspicious'])
        np.testing.assert_array_equal(processor.background, background)
        self.assertEqual(result['frame'].shape, frame.shape)

    def test_artifact_alert_waits_for_stable_frame_count(self):
        processor = FrameProcessor(settings())

        self.assertFalse(processor._update_alert_state(True, True))
        self.assertFalse(processor._update_alert_state(True, True))
        self.assertTrue(processor._update_alert_state(True, True))
        self.assertFalse(processor._update_alert_state(True, True))

        processor._update_alert_state(False, False)
        self.assertFalse(processor.artifact_notification_pending)
        self.assertEqual(processor.artifact_detection_frames, 0)

    def test_mog2_starts_immediately_and_uses_area_and_signal_thresholds(self):
        settings = dict(
            DEFAULT_MOG2_SETTINGS,
            warmup_frames=0,
            signal_frames=2,
            min_area_px=10,
            tracker_confirm_n=1,
            tracker_confirm_m=1,
            tracker_stat_window_min=2,
            tracker_stat_window_max=2,
            tracker_t_stat_min=0.0,
            tracker_straightness_min=0.0,
            tracker_sigma_floor_px=0.0,
            tracker_min_displacement_bodies=0.05,
        )
        processor = MOG2FrameProcessor(settings)
        processor.start_detection()
        processor._model = Mock()
        small_region = np.zeros((48, 64), dtype=np.uint8)
        small_region[10:13, 20:23] = 255
        large_region_a = np.zeros((48, 64), dtype=np.uint8)
        large_region_a[10:15, 20:25] = 255
        large_region_b = np.zeros((48, 64), dtype=np.uint8)
        large_region_b[10:15, 22:27] = 255
        processor._model.apply.side_effect = [
            small_region,
            large_region_a,
            large_region_b,
        ]
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        ignored = processor.process_frame(frame)
        first_detection = processor.process_frame(frame)
        confirmed = processor.process_frame(frame)

        self.assertTrue(ignored['detection_enabled'])
        self.assertFalse(ignored['calibrating'])
        self.assertFalse(ignored['detected'])
        self.assertFalse(ignored['new_alert'])
        self.assertEqual(first_detection['nblobs'], 1)
        self.assertFalse(first_detection['new_alert'])
        self.assertEqual(confirmed['nblobs'], 1)
        self.assertTrue(confirmed['new_alert'])

    def test_mog2_live_parameter_updates_reach_model(self):
        settings = dict(DEFAULT_MOG2_SETTINGS, signal_frames=2)
        processor = MOG2FrameProcessor(settings)
        updates = dict(
            settings,
            mog2_history=120,
            mog2_mixtures=3,
            mog2_background_ratio=0.75,
            mog2_var_threshold=20.0,
            mog2_var_threshold_gen=8.0,
            mog2_var_init=10.0,
            mog2_var_min=2.0,
            mog2_var_max=90.0,
            mog2_complexity_reduction=0.1,
            mog2_detect_shadows=False,
            mog2_shadow_value=100,
            mog2_shadow_threshold=0.6,
        )

        processor.update_settings(updates)

        self.assertEqual(processor._model.getHistory(), 120)
        self.assertEqual(processor._model.getNMixtures(), 3)
        self.assertAlmostEqual(processor._model.getBackgroundRatio(), 0.75)
        self.assertAlmostEqual(processor._model.getVarThreshold(), 20.0)
        self.assertAlmostEqual(processor._model.getVarThresholdGen(), 8.0)
        self.assertAlmostEqual(processor._model.getVarInit(), 10.0)
        self.assertAlmostEqual(processor._model.getVarMin(), 2.0)
        self.assertAlmostEqual(processor._model.getVarMax(), 90.0)
        self.assertAlmostEqual(
            processor._model.getComplexityReductionThreshold(),
            0.1,
            places=5,
        )
        self.assertFalse(processor._model.getDetectShadows())
        self.assertEqual(processor._model.getShadowValue(), 100)
        self.assertAlmostEqual(processor._model.getShadowThreshold(), 0.6)

    def test_gsoc_passes_all_configurable_parameters_to_opencv(self):
        settings = dict(DEFAULT_GSOC_SETTINGS, signal_frames=2, min_area_px=10)
        expected = (
            1,
            24,
            0.02,
            0.03,
            48,
            0.04,
            0.05,
            0.06,
            0.07,
            0.0005,
            0.0009,
        )
        settings.update(
            gsoc_motion_compensation=expected[0],
            gsoc_samples=expected[1],
            gsoc_replace_rate=expected[2],
            gsoc_propagation_rate=expected[3],
            gsoc_hits_threshold=expected[4],
            gsoc_alpha=expected[5],
            gsoc_beta=expected[6],
            gsoc_blinking_suppression_decay=expected[7],
            gsoc_blinking_suppression_multiplier=expected[8],
            gsoc_noise_removal_background=expected[9],
            gsoc_noise_removal_foreground=expected[10],
        )
        model = Mock()

        with patch(
            'frame_processor.cv2.bgsegm.createBackgroundSubtractorGSOC',
            return_value=model,
        ) as create_model:
            processor = GSOCFrameProcessor(settings)
            create_model.assert_called_once_with(*expected)

            updated = dict(settings, gsoc_samples=30)
            processor.update_settings(updated)

        self.assertEqual(create_model.call_count, 2)
        self.assertEqual(create_model.call_args.args[1], 30)

    def test_gsoc_positional_argument_order_matches_opencv_docstring(self):
        # Check the order against the OpenCV build in use (4.13 in the app
        # environment, 5.1 in .venv) instead of only our own hard-coded tuple.
        docstring = cv2.bgsegm.createBackgroundSubtractorGSOC.__doc__ or ''
        signature = docstring.splitlines()[0] if docstring else ''
        expected_names = (
            'mc',
            'nSamples',
            'replaceRate',
            'propagationRate',
            'hitsThreshold',
            'alpha',
            'beta',
            'blinkingSupressionDecay',
            'blinkingSupressionMultiplier',
            'noiseRemovalThresholdFacBG',
            'noiseRemovalThresholdFacFG',
        )
        expected_keys = (
            'gsoc_motion_compensation',
            'gsoc_samples',
            'gsoc_replace_rate',
            'gsoc_propagation_rate',
            'gsoc_hits_threshold',
            'gsoc_alpha',
            'gsoc_beta',
            'gsoc_blinking_suppression_decay',
            'gsoc_blinking_suppression_multiplier',
            'gsoc_noise_removal_background',
            'gsoc_noise_removal_foreground',
        )
        self.assertEqual(re.findall(r'\[, (\w+)', signature), list(expected_names))

        values = {
            key: index for index, key in enumerate(expected_keys, start=101)
        }
        settings = dict(
            DEFAULT_GSOC_SETTINGS,
            signal_frames=2,
            min_area_px=10,
            **values,
        )
        with patch(
            'frame_processor.cv2.bgsegm.createBackgroundSubtractorGSOC',
            return_value=Mock(),
        ) as create_model:
            GSOCFrameProcessor(settings)

        create_model.assert_called_once_with(
            *(values[key] for key in expected_keys)
        )

    def test_gsoc_uses_shared_minimum_area_and_signal_frames(self):
        settings = dict(
            DEFAULT_GSOC_SETTINGS,
            signal_frames=2,
            min_area_px=10,
            warmup_frames=0,
            tracker_confirm_n=1,
            tracker_confirm_m=1,
            tracker_stat_window_min=2,
            tracker_stat_window_max=2,
            tracker_t_stat_min=0.0,
            tracker_straightness_min=0.0,
            tracker_sigma_floor_px=0.0,
            tracker_min_displacement_bodies=0.05,
        )
        processor = GSOCFrameProcessor(settings)
        processor.start_detection()
        processor._model = Mock()
        small_region = np.zeros((48, 64), dtype=np.uint8)
        small_region[10:13, 20:23] = 255
        large_region_a = np.zeros((48, 64), dtype=np.uint8)
        large_region_a[10:15, 20:25] = 255
        large_region_b = np.zeros((48, 64), dtype=np.uint8)
        large_region_b[10:15, 22:27] = 255
        processor._model.apply.side_effect = [
            small_region,
            large_region_a,
            large_region_b,
        ]
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        ignored = processor.process_frame(frame)
        first_detection = processor.process_frame(frame)
        confirmed = processor.process_frame(frame)

        self.assertFalse(ignored['detected'])
        self.assertEqual(first_detection['nblobs'], 1)
        self.assertFalse(first_detection['new_alert'])
        self.assertEqual(confirmed['nblobs'], 1)
        self.assertTrue(confirmed['new_alert'])


if __name__ == '__main__':
    unittest.main()
