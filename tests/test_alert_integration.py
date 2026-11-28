import itertools
import time
import unittest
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


class AlertIntegrationTests(unittest.TestCase):
    def _settings(self, tracker_type):
        return dict(
            DEFAULT_SETTINGS,
            warmup_frames=WARMUP_FRAMES,
            gsoc_warmup_frames=WARMUP_FRAMES,
            tracker_type=tracker_type,
            preprocessing_blur_size=0,
            mog2_detect_shadows=False,
            morph_open_size=1,
            morph_close_size=3,
            min_area=20,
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


if __name__ == '__main__':
    unittest.main()
