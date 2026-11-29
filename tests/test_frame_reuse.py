import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock

import numpy as np

from app import CaptureWorker, EventScreenshotCapture


class FrameReuseTests(WatchdogTestCase):
    def test_processing_frame_uses_reusable_buffer_when_no_resize(self):
        worker = CaptureWorker('rtsp', 'rtsp://example', '', {})
        first = np.full((32, 48, 3), 10, dtype=np.uint8)
        second = np.full((32, 48, 3), 20, dtype=np.uint8)

        processing = worker._processing_frame_for(first, 0)
        self.assertIsNot(processing, first)
        np.testing.assert_array_equal(processing, first)

        reused = worker._processing_frame_for(second, 0)
        self.assertIs(reused, processing)
        np.testing.assert_array_equal(reused, second)

        processing[0, 0] = 0
        self.assertEqual(int(first[0, 0, 0]), 10)
        self.assertEqual(int(second[0, 0, 0]), 20)

    def test_processing_frame_resizes_without_touching_source(self):
        worker = CaptureWorker('rtsp', 'rtsp://example', '', {})
        source = np.full((64, 96, 3), 30, dtype=np.uint8)

        processing = worker._processing_frame_for(source, 32)

        self.assertEqual(processing.shape, (21, 32, 3))
        self.assertEqual(source.shape, (64, 96, 3))
        np.testing.assert_array_equal(source, np.full((64, 96, 3), 30, dtype=np.uint8))

    def test_display_frame_uses_reusable_buffer(self):
        worker = CaptureWorker('rtsp', 'rtsp://example', '', {})
        first = np.full((32, 48, 3), 40, dtype=np.uint8)
        second = np.full((32, 48, 3), 50, dtype=np.uint8)

        display = worker._display_frame_for(first)
        self.assertIsNot(display, first)
        np.testing.assert_array_equal(display, first)

        reused = worker._display_frame_for(second)
        self.assertIs(reused, display)
        np.testing.assert_array_equal(reused, second)

    def test_screenshot_capture_copies_frame_before_queueing(self):
        writer = Mock()
        capture = EventScreenshotCapture(writer, frame_interval=1)
        frame = np.full((16, 16, 3), 60, dtype=np.uint8)

        capture.update(frame, detected=True, alert_confirmed=True)

        queued = writer.enqueue_frame.call_args[0][0]
        self.assertIsNot(queued, frame)
        np.testing.assert_array_equal(queued, frame)


if __name__ == '__main__':
    unittest.main()
