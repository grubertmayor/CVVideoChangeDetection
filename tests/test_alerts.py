import unittest

from tests import WatchdogTestCase
from tests.tracking_helpers import by_hits
from unittest.mock import Mock

import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import MOG2FrameProcessor


class AlertEventTests(WatchdogTestCase):
    def setUp(self):
        self.enterContext(by_hits())                 # the proof itself: test_motion_confirmation

    def _mask(self, box=None):
        mask = np.zeros((48, 64), dtype=np.uint8)
        if box is not None:
            x1, y1, x2, y2 = box
            mask[y1:y2, x1:x2] = 255
        return mask

    def _processor(self, masks):
        settings = dict(
            DEFAULT_SETTINGS,
            warmup_frames=0,
            preprocessing_blur_size=0,
            mog2_detect_shadows=False,
            morph_open_size=1,
            morph_close_size=1,
            min_area_px=5,
            signal_frames=2,
            tracker_confirm_n=1,
            tracker_confirm_m=3,
            tracker_stat_window_min=2,
            tracker_stat_window_max=2,
            tracker_t_stat_min=0.0,
            tracker_straightness_min=0.0,
            tracker_sigma_floor_px=0.0,
            tracker_min_displacement_bodies=0.05,
            ocsort_min_hits=1,
            alert_cooldown_s=0.1,
        )
        settings['clean_mask_enabled'] = False  # the masks are made up, the picture never changes
        processor = MOG2FrameProcessor(settings)
        processor.start_detection()
        model = Mock()
        model.apply.side_effect = masks
        processor._model = model
        processor.mask_pipe = Mock(side_effect=lambda image: image)
        return processor

    def test_two_objects_produce_exactly_two_alerts(self):
        processor = self._processor([
            self._mask((4, 8, 16, 20)),
            self._mask((6, 8, 18, 20)),
            self._mask((40, 8, 52, 20)),
            self._mask((42, 8, 54, 20)),
        ])
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        results = [
            processor.process_frame(frame, frame_idx=index)
            for index in range(1, 5)
        ]

        self.assertEqual(results[0]['new_tracks'], [])
        self.assertEqual(results[1]['new_tracks'], [1])
        self.assertEqual(results[2]['new_tracks'], [])
        self.assertEqual(results[3]['new_tracks'], [2])
        self.assertEqual(
            [track_id for result in results for track_id in result['new_tracks']],
            [1, 2],
        )

    def test_one_object_produces_exactly_one_alert(self):
        processor = self._processor([
            self._mask((4, 8, 16, 20)),
            self._mask((6, 8, 18, 20)),
            self._mask((8, 8, 20, 20)),
        ])
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        first = processor.process_frame(frame, frame_idx=1)
        second = processor.process_frame(frame, frame_idx=2)
        third = processor.process_frame(frame, frame_idx=3)

        self.assertEqual(first['new_tracks'], [])
        self.assertEqual(second['new_tracks'], [1])
        self.assertEqual(third['new_tracks'], [])
        self.assertTrue(second['new_alert'])
        self.assertFalse(third['new_alert'])

    def test_empty_frame_does_not_reset_track_or_repeat_alert(self):
        processor = self._processor([
            self._mask((4, 8, 16, 20)),
            self._mask((6, 8, 18, 20)),
            self._mask(None),
            self._mask((8, 8, 20, 20)),
        ])
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        first = processor.process_frame(frame, frame_idx=1)
        second = processor.process_frame(frame, frame_idx=2)
        empty = processor.process_frame(frame, frame_idx=3)
        resumed = processor.process_frame(frame, frame_idx=4)

        self.assertEqual(first['new_tracks'], [])
        self.assertEqual(second['new_tracks'], [1])
        self.assertEqual(empty['new_tracks'], [])
        self.assertEqual(resumed['new_tracks'], [])
        self.assertEqual(len(processor.tracker.tracks), 1)
        self.assertEqual(processor.tracker.tracks[0]['id'], 1)

    def test_result_exposes_confirmed_boxes_and_new_tracks(self):
        processor = self._processor([
            self._mask((4, 8, 16, 20)),
            self._mask((6, 8, 18, 20)),
        ])
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        first = processor.process_frame(frame, frame_idx=1)
        result = processor.process_frame(frame, frame_idx=2)

        self.assertEqual(first['new_tracks'], [])
        self.assertIn('confirmed_boxes', result)
        self.assertIn('new_tracks', result)
        self.assertEqual(result['new_tracks'], [1])
        self.assertEqual(len(result['confirmed_boxes']), 1)
        self.assertTrue(result['alert_confirmed'])


if __name__ == '__main__':
    unittest.main()
