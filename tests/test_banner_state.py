import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock, patch

import numpy as np

from app import DEFAULT_SETTINGS, CaptureWorker
from frame_processor import (
    DEFAULT_MOG2_SETTINGS,
    FrameProcessor,
    MOG2FrameProcessor,
    OCSortTracker,
    SimpleTracker,
)


MAX_AGE = 6
BOX = (10, 10, 30, 30)
BOX2 = (14, 10, 34, 30)
BOX3 = (18, 10, 38, 30)


def _settings(tracker_type, max_age=MAX_AGE):
    settings = dict(DEFAULT_SETTINGS)
    settings.update(DEFAULT_MOG2_SETTINGS)
    settings.update(
        warmup_frames=0,
        preprocessing_blur_size=0,
        mog2_detect_shadows=False,
        morph_open_size=1,
        morph_close_size=1,
        min_area_px=5,
        signal_frames=2,
        tracker_type=tracker_type,
        tracker_confirm_n=1,
        tracker_confirm_m=5,
        tracker_stat_window_min=2,
        tracker_stat_window_max=2,
        tracker_t_stat_min=0.0,
        tracker_straightness_min=0.0,
        tracker_sigma_floor_px=0.0,
        tracker_min_displacement_bodies=0.05,
        ocsort_min_hits=1,
        tracker_max_age=max_age,
        ocsort_max_age=max_age,
    )
    return settings


def _mask(box=None):
    mask = np.zeros((48, 64), dtype=np.uint8)
    if box is not None:
        x1, y1, x2, y2 = box
        mask[y1:y2, x1:x2] = 255
    return mask


class BannerStateTests(WatchdogTestCase):
    def _processor(self, tracker_type, masks):
        processor = MOG2FrameProcessor(_settings(tracker_type))
        processor.start_detection()
        model = Mock()
        model.apply.side_effect = masks
        processor._model = model
        return processor

    def _run(self, tracker_type, masks):
        processor = self._processor(tracker_type, masks)
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)
        results = [
            processor.process_frame(frame, frame_idx=index)
            for index in range(1, len(masks) + 1)
        ]
        return processor, results

    def test_trackers_expose_coasting_confirmed_tracks(self):
        for tracker_type, tracker_class in (
            ('simple', SimpleTracker),
            ('ocsort', OCSortTracker),
        ):
            with self.subTest(tracker_type=tracker_type):
                settings = _settings(tracker_type)
                if tracker_class is SimpleTracker:
                    tracker = SimpleTracker()
                    tracker.update_settings(settings)
                else:
                    tracker = tracker_class(settings)
                tracker.set_frame_size(64, 48)
                box1 = (10, 10, 30, 30)
                box2 = (14, 10, 34, 30)
                tracker.update([box1], 1)
                tracker.update([box2], 2)

                alive = tracker.get_alive_confirmed_tracks()
                self.assertEqual(len(alive), 1)
                track_id = next(iter(alive))
                self.assertFalse(alive[track_id]['coasting'])

                tracker.update([], 3)
                alive = tracker.get_alive_confirmed_tracks()
                self.assertEqual(sorted(alive), [track_id])
                self.assertTrue(alive[track_id]['coasting'])
                self.assertEqual(tracker.get_confirmed_count(), 1)

    def test_banner_id_survives_gaps_then_retires_after_max_age(self):
        for tracker_type in ('simple', 'ocsort'):
            for gap in (1, 3):
                with self.subTest(tracker_type=tracker_type, gap=gap):
                    moving = (14, 10, 34, 30)
                    masks = [_mask(BOX), _mask(moving)] + [_mask(None)] * (MAX_AGE + 1)
                    processor, results = self._run(tracker_type, masks)
                    track_id = results[1]['active_ids'][0]

                    self.assertEqual(len(results[1]['active_ids']), 1)
                    self.assertTrue(results[1]['alert_confirmed'])
                    self.assertEqual(len(results[1]['confirmed_boxes']), 1)

                    for offset in range(2, 2 + gap):
                        self.assertEqual(results[offset]['active_ids'], [track_id])
                        self.assertTrue(results[offset]['alert_confirmed'])
                        self.assertEqual(results[offset]['confirmed_boxes'], [])

                    self.assertEqual(results[MAX_AGE]['active_ids'], [track_id])
                    self.assertEqual(results[MAX_AGE + 1]['active_ids'], [])
                    self.assertFalse(results[MAX_AGE + 1]['alert_confirmed'])
                    self.assertEqual(
                        processor.tracker.get_alive_confirmed_tracks(), {}
                    )

    def test_same_id_returns_after_detection_gap(self):
        for tracker_type in ('simple', 'ocsort'):
            with self.subTest(tracker_type=tracker_type):
                moving = (14, 10, 34, 30)
                masks = [
                    _mask(BOX),
                    _mask(moving),
                    _mask(None),
                    _mask(None),
                    _mask(None),
                    _mask((18, 10, 38, 30)),
                ]
                _, results = self._run(tracker_type, masks)
                track_id = results[1]['active_ids'][0]

                self.assertEqual(results[4]['active_ids'], [track_id])
                self.assertEqual(results[5]['active_ids'], [track_id])
                self.assertEqual(len(results[5]['confirmed_boxes']), 1)
                self.assertEqual(results[5]['new_tracks'], [])

    def test_corrupted_frame_carries_previous_active_ids(self):
        settings = _settings('simple')
        processor = FrameProcessor(settings)
        background = np.full((48, 64), 100, dtype=np.uint8)
        processor.set_background([background])
        processor.blobs.append(Mock(minX=10, minY=10, maxX=30, maxY=30))
        processor._update_tracking(
            np.full((48, 64, 3), 50, dtype=np.uint8), 1, Mock()
        )
        processor.blobs = [Mock(minX=14, minY=10, maxX=34, maxY=30)]
        processor._update_tracking(
            np.full((48, 64, 3), 50, dtype=np.uint8), 2, Mock()
        )

        frame = np.full((48, 64, 3), 50, dtype=np.uint8)
        with patch.object(processor, '_is_frame_corrupted', return_value=True):
            result = processor.process_frame(frame, use_artifact_filter=True, frame_idx=2)

        self.assertTrue(result['artifact_suspicious'])
        self.assertEqual(result['active_ids'], [1])
        self.assertTrue(result['alert_confirmed'])

    def test_warmup_and_model_reset_clear_active_ids(self):
        processor, results = self._run('simple', [_mask(BOX), _mask((14, 10, 34, 30))])
        self.assertEqual(results[1]['active_ids'], [1])

        processor.start_warmup(2)
        self.assertEqual(processor.active_ids, [])

        processor.active_ids = [1]
        processor.restart_warmup()
        self.assertEqual(processor.active_ids, [])

    def test_frame_info_exposes_sorted_active_ids(self):
        result = {
            'calibrating': False,
            'calibration_count': 0,
            'calibration_target': 0,
            'detection_enabled': True,
            'nblobs': 0,
            'alert_confirmed': True,
            'artifact_suspicious': False,
            'active_ids': [2, 1],
        }

        info = CaptureWorker._frame_info(result, 1, None, 30.0)

        self.assertEqual(info['active_ids'], [1, 2])

    def test_confirmed_boxes_are_converted_for_drawing(self):
        blobs = CaptureWorker._boxes_as_blobs([BOX])

        self.assertEqual(
            (blobs[0].minX, blobs[0].minY, blobs[0].maxX, blobs[0].maxY),
            BOX,
        )


if __name__ == '__main__':
    unittest.main()
