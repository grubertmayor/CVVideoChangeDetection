import itertools
import time
import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock

import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import GSOCFrameProcessor, MOG2FrameProcessor


WARMUP_FRAMES = 6
FIRST_VISIBLE_FRAME = WARMUP_FRAMES + 3 + 4
TOTAL_FRAMES = FIRST_VISIBLE_FRAME + 30


def synthetic_frames():
    rng = np.random.default_rng(20261128)
    background = rng.integers(40, 60, size=(120, 160), dtype=np.uint8)
    for frame_number in range(1, TOTAL_FRAMES + 1):
        noise = rng.integers(-2, 3, size=background.shape).astype(np.int16)
        gray = np.clip(background.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        frame = np.dstack((gray, gray, gray))
        x = -12 + (frame_number - (WARMUP_FRAMES + 4)) * 4
        if 0 <= x < 148:
            frame[54:70, x:x + 12] = 220
        yield frame


def contained_object_frames():
    rng = np.random.default_rng(20261129)
    background = rng.integers(40, 60, size=(120, 160), dtype=np.uint8)
    for frame_number in range(1, 40):
        noise = rng.integers(-2, 3, size=background.shape).astype(np.int16)
        gray = np.clip(background.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        frame = np.dstack((gray, gray, gray))
        x = 20 + ((frame_number - 1) * 3) % 110
        frame[54:70, x:x + 12] = 220
        yield frame


def static_frames(count):
    rng = np.random.default_rng(20261130)
    background = rng.integers(40, 60, size=(120, 160), dtype=np.uint8)
    for _ in range(count):
        noise = rng.integers(-1, 2, size=background.shape).astype(np.int16)
        gray = np.clip(background.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        yield np.dstack((gray, gray, gray))


class AlertIntegrationTests(WatchdogTestCase):
    def _settings(self, tracker_type):
        return dict(
            DEFAULT_SETTINGS,
            warmup_frames=WARMUP_FRAMES,
            tracker_type=tracker_type,
            preprocessing_blur_size=0,
            mog2_detect_shadows=False,
            morph_open_size=1,
            morph_close_size=3,
            min_area_px=20,
            signal_frames=2,
            tracker_confirm_n=2,
            tracker_confirm_m=3,
            tracker_displacement_pct=0.5,
            ocsort_min_hits=2,
            tracker_max_age=10,
            ocsort_max_age=10,
            alert_cooldown_s=2.0,
        )

    def test_synthetic_video_alerts_once_per_object(self):
        combinations = itertools.product(
            (MOG2FrameProcessor, GSOCFrameProcessor),
            ('simple', 'ocsort'),
        )
        for processor_class, tracker_type in combinations:
            with self.subTest(processor=processor_class.__name__, tracker=tracker_type):
                processor = processor_class(self._settings(tracker_type))
                processor.start_detection()
                processor.mask_pipe = Mock(side_effect=lambda image: image)
                alerts = []
                started = time.perf_counter()

                for frame_number, frame in enumerate(synthetic_frames(), start=1):
                    result = processor.process_frame(frame, frame_idx=frame_number)
                    for track_id in result['new_tracks']:
                        alerts.append((frame_number, track_id))
                    if frame_number < FIRST_VISIBLE_FRAME:
                        self.assertEqual(result['new_tracks'], [])
                        self.assertFalse(result['alert_confirmed'])

                elapsed = time.perf_counter() - started
                self.assertEqual(len(alerts), 1, 'alerts: {}'.format(alerts))
                alert_frame, alert_id = alerts[0]
                time_to_alert = alert_frame - FIRST_VISIBLE_FRAME + 1
                self.assertGreaterEqual(time_to_alert, 1)
                self.assertLessEqual(time_to_alert, 6)
                self.assertIsInstance(alert_id, int)
                self.assertGreater(alert_id, 0)
                print(
                    '{} {}: alert frame {}, time-to-alert {} frames, {:.3f}s'.format(
                        processor_class.__name__,
                        tracker_type,
                        alert_frame,
                        time_to_alert,
                        elapsed,
                    )
                )

    def test_object_moving_only_inside_applied_zone_produces_no_alert(self):
        zone = (0.0, 45.0 / 120.0, 1.0, 80.0 / 120.0)
        combinations = itertools.product(
            (MOG2FrameProcessor, GSOCFrameProcessor),
            ('simple', 'ocsort'),
        )
        for processor_class, tracker_type in combinations:
            with self.subTest(processor=processor_class.__name__, tracker=tracker_type):
                processor = processor_class(self._settings(tracker_type))
                processor.start_detection()
                processor.mask_pipe = Mock(side_effect=lambda image: image)
                processor.set_roi_zones([zone])
                for frame_number, frame in enumerate(contained_object_frames(), start=1):
                    result = processor.process_frame(frame, frame_idx=frame_number)
                    self.assertEqual(result['new_tracks'], [])
                    self.assertFalse(result['alert_confirmed'])

    def test_applying_zone_over_static_scene_produces_no_alert(self):
        zone = (0.25, 0.25, 0.75, 0.75)
        combinations = itertools.product(
            (MOG2FrameProcessor, GSOCFrameProcessor),
            ('simple', 'ocsort'),
        )
        for processor_class, tracker_type in combinations:
            with self.subTest(processor=processor_class.__name__, tracker=tracker_type):
                processor = processor_class(self._settings(tracker_type))
                processor.start_detection()
                processor.mask_pipe = Mock(side_effect=lambda image: image)
                frames = list(static_frames(20))
                for frame_number, frame in enumerate(frames[:10], start=1):
                    processor.process_frame(frame, frame_idx=frame_number)

                warmup_count = processor.warmup_count
                model = getattr(processor, '_model', None)
                processor.set_roi_zones([zone])
                self.assertEqual(processor.warmup_count, warmup_count)
                self.assertIs(getattr(processor, '_model', None), model)

                for frame_number, frame in enumerate(frames[10:], start=11):
                    result = processor.process_frame(frame, frame_idx=frame_number)
                    self.assertEqual(result['new_tracks'], [])
                    self.assertFalse(result['alert_confirmed'])


if __name__ == '__main__':
    unittest.main()
