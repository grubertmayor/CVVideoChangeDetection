import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock

import numpy as np

from app import DEFAULT_SETTINGS, CaptureWorker
from frame_processor import (
    DEFAULT_GSOC_SETTINGS,
    DEFAULT_MOG2_SETTINGS,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
)


class WarmupTests(WatchdogTestCase):
    def _processor(self, processor_class, base_settings, warmup_frames):
        settings = dict(base_settings)
        settings.update(
            signal_frames=2,
            min_area_px=10,
            tracker_confirm_n=1,
            tracker_confirm_m=1,
            tracker_displacement_pct=0.0,
            warmup_frames=warmup_frames,
        )
        processor = processor_class(settings)
        processor.start_detection()
        model = Mock()
        model.apply.return_value = np.zeros((48, 64), dtype=np.uint8)
        processor._model = model
        tracker = Mock()
        tracker.update.return_value = []
        tracker.get_confirmed_count.return_value = 0
        tracker.get_confirmed_tracks.return_value = {}
        tracker.get_newly_confirmed_ids.return_value = []
        processor.tracker = tracker
        processor.mask_pipe = Mock(side_effect=lambda image: image)
        return processor, model, tracker

    def test_warmup_feeds_model_without_tracking_or_alerts(self):
        processor, model, tracker = self._processor(
            MOG2FrameProcessor, DEFAULT_MOG2_SETTINGS, 3
        )
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        results = [
            processor.process_frame(frame, frame_idx=frame_idx)
            for frame_idx in range(1, 4)
        ]

        self.assertTrue(results[0]['calibrating'])
        self.assertTrue(results[1]['calibrating'])
        self.assertFalse(results[2]['calibrating'])
        self.assertEqual(results[1]['calibration_count'], 2)
        self.assertEqual(results[1]['calibration_target'], 3)
        for result in results:
            self.assertFalse(result['new_alert'])
            self.assertEqual(result['nblobs'], 0)
        self.assertEqual(model.apply.call_count, 3)
        tracker.update.assert_not_called()

    def test_detection_resumes_after_warmup(self):
        processor, model, tracker = self._processor(
            MOG2FrameProcessor, DEFAULT_MOG2_SETTINGS, 2
        )
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        processor.process_frame(frame, frame_idx=1)
        processor.process_frame(frame, frame_idx=2)
        result = processor.process_frame(frame, frame_idx=3)

        self.assertFalse(result['calibrating'])
        self.assertTrue(result['detection_enabled'])
        tracker.update.assert_called_once()                 # with the time of the frame, not its number (S13 T1)
        self.assertEqual(len(tracker.update.call_args.args[0]), 0)

    def test_warmup_restarts_after_model_reset(self):
        processor, model, tracker = self._processor(
            MOG2FrameProcessor, DEFAULT_MOG2_SETTINGS, 3
        )
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        processor.process_frame(frame, frame_idx=1)
        processor.process_frame(frame, frame_idx=2)
        processor._reset_model()
        processor._model = model

        self.assertEqual(processor.calibration_count, 0)
        self.assertTrue(processor.calibration_active)

        result = processor.process_frame(frame, frame_idx=3)

        self.assertTrue(result['calibrating'])
        self.assertEqual(result['calibration_count'], 1)
        tracker.update.assert_not_called()

    def test_gsoc_warmup_uses_shared_counter(self):
        processor, model, tracker = self._processor(
            GSOCFrameProcessor, DEFAULT_GSOC_SETTINGS, 2
        )
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        first = processor.process_frame(frame, frame_idx=1)
        second = processor.process_frame(frame, frame_idx=2)
        third = processor.process_frame(frame, frame_idx=3)

        self.assertTrue(first['calibrating'])
        self.assertFalse(second['calibrating'])
        self.assertEqual(first['calibration_count'], 1)
        self.assertEqual(first['calibration_target'], 2)
        self.assertFalse(third['new_alert'])
        tracker.update.assert_called_once()                 # with the time of the frame, not its number (S13 T1)
        self.assertEqual(len(tracker.update.call_args.args[0]), 0)
        self.assertEqual(model.apply.call_count, 3)

    def test_frame_info_reports_warmup_state(self):
        result = {
            'calibrating': True,
            'calibration_count': 2,
            'calibration_target': 3,
            'detection_enabled': True,
            'nblobs': 0,
            'alert_confirmed': False,
            'artifact_suspicious': False,
        }

        info = CaptureWorker._frame_info(result, 2, 0, 0.0)

        self.assertEqual(info['state'], 'ПРОГРІВАННЯ 2/3')

    def test_default_shared_warmup_target_is_thirty_frames(self):
        settings = dict(DEFAULT_SETTINGS)
        processor = GSOCFrameProcessor(settings)

        self.assertEqual(processor.warmup_target, settings['warmup_frames'])
        self.assertEqual(processor.warmup_target, 30)


if __name__ == '__main__':
    unittest.main()
