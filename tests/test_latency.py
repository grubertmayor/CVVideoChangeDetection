import os
import threading
import time
import unittest

from tests import WatchdogTestCase
from collections import deque
from unittest.mock import Mock

import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from app import CaptureWorker, LatestFrameReader, MainWindow, VideoCanvas


class GatedCapture:
    """Capture fake that only exposes frames explicitly added by the test."""

    def __init__(self):
        self._frames = deque()
        self._current = None
        self.consumed = 0
        self._condition = threading.Condition()
        self._stopped = False

    def add(self, frame):
        with self._condition:
            self._frames.append(frame)
            self._condition.notify_all()

    def isOpened(self):
        return True

    def grab(self):
        with self._condition:
            self._condition.wait_for(
                lambda: self._frames or self._stopped,
                timeout=2,
            )
            if not self._frames:
                return False
            self._current = self._frames.popleft()
            self.consumed += 1
            return True

    def retrieve(self):
        return True, self._current

    def release(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()


class LatencyTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_reader_records_capture_time_and_dropped_frames(self):
        frames = [
            np.full((16, 16, 3), value, dtype=np.uint8)
            for value in (10, 20, 30, 40)
        ]
        capture = GatedCapture()
        reader = LatestFrameReader(capture)
        try:
            capture.add(frames[0])
            first = reader.read_latest_detailed(0, 0, 1)
            self.assertTrue(first['ret'])
            self.assertEqual(first['sequence'], 1)
            self.assertGreater(first['captured_at'], 0)

            for frame in frames[1:]:
                capture.add(frame)
            deadline = time.monotonic() + 2
            while capture.consumed < len(frames) and time.monotonic() < deadline:
                time.sleep(0.001)
            self.assertEqual(capture.consumed, len(frames))

            latest = reader.read_latest_detailed(
                first['sequence'], first['generation'], 0
            )
            display = reader.read_display(0)
            self.assertTrue(latest['ret'])
            self.assertEqual(latest['sequence'], len(frames))
            self.assertEqual(latest['captured_at'], display['captured_at'])
            self.assertGreaterEqual(latest['dropped_frames'], 1)
            self.assertEqual(display['frame'].shape, (16, 16, 3))
        finally:
            self.assertTrue(reader.stop())

    def test_a_new_arrival_cannot_change_the_timestamp_of_the_frame_being_returned(self):
        capture = GatedCapture()
        reader = LatestFrameReader(capture)
        self.addCleanup(reader.stop)
        self.addCleanup(capture.release)
        capture.add(np.zeros((16, 16, 3), np.uint8))
        condition = reader._condition
        with condition:
            self.assertTrue(condition.wait_for(lambda: reader.read_display() is not None, 2))
        first = reader.read_display()

        class YieldToNextFrame:
            """Schedule one arrival the instant the consumer releases its lock."""
            def __enter__(self):
                return condition.__enter__()

            def __exit__(self, *args):
                reader._condition = condition
                condition.__exit__(*args)
                capture.add(np.ones((16, 16, 3), np.uint8))
                with condition:
                    condition.wait_for(lambda: reader.read_display(1) is not None, 2)

        reader._condition = YieldToNextFrame()
        result = reader.read_latest_detailed(0, 0, 0)
        second = reader.read_display(1)
        self.assertGreater(second['captured_at'], first['captured_at'])
        self.assertIs(result['frame'], first['frame'])
        self.assertEqual(result['sequence'], first['sequence'])
        self.assertEqual(result['captured_at'], first['captured_at'])

    def test_worker_publishes_display_frame_overlay_and_metrics(self):
        worker = CaptureWorker('rtsp', 'rtsp://example', '', {})
        display = {
            'sequence': 7,
            'frame': np.zeros((16, 16, 3), dtype=np.uint8),
            'captured_at': 123.0,
            'generation': 9,
            'dropped_frames': 4,
        }
        reader = Mock()
        reader.read_display.return_value = display
        worker._reader = reader

        self.assertIs(worker.take_display_frame(), display)
        reader.read_display.assert_called_once()

        worker.publish_processing_result(
            {
                'confirmed_boxes': [(1, 2, 11, 12)],
                'timings': {'blur': 1.5, 'track': 2.5},
            },
            display,
            processing_fps=24.0,
            alert_latency_ms=33.0,
        )

        overlay = worker.take_overlay()
        self.assertEqual(overlay['boxes'], [(1, 2, 11, 12, None)])     # no track id in this result
        self.assertEqual(overlay['sequence'], 7)

        metrics = worker.take_metrics()
        self.assertEqual(metrics['processing_fps'], 24.0)
        self.assertEqual(metrics['dropped_frames'], 4)
        self.assertEqual(metrics['alert_latency_ms'], 33.0)
        self.assertEqual(metrics['stage_timings'], {'blur': 1.5, 'track': 2.5})

    def test_canvas_stores_overlay_boxes_and_age(self):
        canvas = VideoCanvas()
        frame = np.zeros((32, 48, 3), dtype=np.uint8)
        canvas.set_frame(
            frame,
            overlay_boxes=[(2, 3, 10, 12)],
            overlay_age=4,
        )
        self.assertEqual(canvas._overlay_boxes, [(2, 3, 10, 12)])
        self.assertEqual(canvas._overlay_age, 4)

    def test_ui_refresh_uses_reader_frame_independently_of_processing(self):
        window = MainWindow(None, None)
        frame = np.full((32, 48, 3), 90, dtype=np.uint8)
        display = {
            'sequence': 3,
            'frame': frame,
            'captured_at': time.perf_counter() - 0.05,
            'generation': 3,
            'dropped_frames': 2,
        }
        worker = Mock()
        worker.link_numbers.return_value = None
        worker.isRunning.return_value = True
        worker.take_display_frame.return_value = display
        worker.take_latest_frame.return_value = None
        worker.take_overlay.return_value = {'boxes': [(1, 2, 9, 10)], 'sequence': 2}
        worker.take_metrics.return_value = {
            'processing_fps': 11.0,
            'dropped_frames': 2,
            'alert_latency_ms': 44.0,
            'stage_timings': {'blur': 1.0, 'track': 3.0},
        }
        window.worker = worker
        window.worker_source_type = 'rtsp'
        try:
            window._refresh_frame()
            self.assertIs(window.canvas._frame_reference, frame)
            self.assertGreaterEqual(float(window.display_latency_label.text().split()[0]), 40)
            self.assertEqual(window.processing_fps_label.text(), '11.0 к/с')
            self.assertEqual(window.dropped_frames_label.text(), '2')
            self.assertIn('track=3.00', window.stage_timing_label.text())
            self.assertEqual(window.latency_label.text(), '44 мс')
            self.assertEqual(window.canvas._overlay_age, 1)
        finally:
            window.refresh_timer.stop()
            window.close()


if __name__ == '__main__':
    unittest.main()
