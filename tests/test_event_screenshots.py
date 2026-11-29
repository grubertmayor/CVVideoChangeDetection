import tempfile
import unittest

from tests import WatchdogTestCase
from pathlib import Path

import cv2
import numpy as np

from app import EventScreenshotCapture, ScreenshotWriter, create_session_directory


class FakeScreenshotWriter:
    def __init__(self):
        self.events = []
        self.frames = []

    def enqueue_event(self, frames):
        self.events.append(tuple(frames))
        return len(self.events)

    def enqueue_frame(self, frame, timestamp):
        self.frames.append((frame, timestamp))


class EventScreenshotTests(WatchdogTestCase):
    def test_screenshots_every_five_frames_while_confirmed(self):
        writer = FakeScreenshotWriter()
        capture = EventScreenshotCapture(writer, frame_interval=5)
        frames = [np.full((2, 2, 3), index, dtype=np.uint8) for index in range(12)]

        for index, frame in enumerate(frames):
            capture.update(
                frame,
                detected=True,
                alert_confirmed=True,
            )

        self.assertEqual(len(writer.frames), 2)
        np.testing.assert_array_equal(writer.frames[0][0], frames[4])
        np.testing.assert_array_equal(writer.frames[1][0], frames[9])
        self.assertIsNot(writer.frames[0][0], frames[4])

    def test_no_screenshots_when_not_confirmed(self):
        writer = FakeScreenshotWriter()
        capture = EventScreenshotCapture(writer, frame_interval=5)
        frames = [np.full((2, 2, 3), index, dtype=np.uint8) for index in range(10)]

        for frame in frames:
            capture.update(frame, detected=True, alert_confirmed=False)

        self.assertEqual(len(writer.frames), 0)

    def test_no_screenshots_when_object_disappears(self):
        writer = FakeScreenshotWriter()
        capture = EventScreenshotCapture(writer, frame_interval=5)
        frames = [np.full((2, 2, 3), index, dtype=np.uint8) for index in range(12)]

        for index, frame in enumerate(frames):
            detected = index < 7
            capture.update(
                frame,
                detected=detected,
                alert_confirmed=detected,
            )

        self.assertEqual(len(writer.frames), 1)
        np.testing.assert_array_equal(writer.frames[0][0], frames[4])
        self.assertIsNot(writer.frames[0][0], frames[4])

    def test_session_directories_increment(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / 'screenshots'

            first = create_session_directory(root)
            second = create_session_directory(root)

            self.assertEqual(first.name, 'session1')
            self.assertEqual(second.name, 'session2')

    def test_writer_saves_png_frames_off_the_capture_thread(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            frames = [
                np.full((8, 8, 3), index * 30, dtype=np.uint8)
                for index in range(5)
            ]
            writer = ScreenshotWriter(temporary_directory)
            writer.start()
            event_number = writer.enqueue_event(frames)

            self.assertEqual(event_number, 1)
            self.assertTrue(writer.stop_saving())
            output_paths = sorted(Path(temporary_directory).glob('*.png'))
            self.assertEqual(len(output_paths), 5)
            self.assertEqual(
                output_paths[0].name,
                'event_001_frame_01.png',
            )
            saved_frame = cv2.imread(str(output_paths[0]))
            self.assertTrue(np.array_equal(saved_frame, frames[0]))

    def test_writer_saves_single_frame_with_timestamp(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            frame = np.full((8, 8, 3), 42, dtype=np.uint8)
            writer = ScreenshotWriter(temporary_directory)
            writer.start()
            writer.enqueue_frame(frame, '20260101_120000_000000')

            self.assertTrue(writer.stop_saving())
            output_paths = list(Path(temporary_directory).glob('*.png'))
            self.assertEqual(len(output_paths), 1)
            self.assertEqual(output_paths[0].name, 'event_20260101_120000_000000.png')
            saved_frame = cv2.imread(str(output_paths[0]))
            self.assertTrue(np.array_equal(saved_frame, frame))


if __name__ == '__main__':
    unittest.main()
