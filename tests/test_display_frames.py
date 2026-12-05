"""Display frames: no full-res copy per live frame, screenshots use the reader frame, no tearing in video mode."""

import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

import app
from app import DEFAULT_SETTINGS, CaptureWorker
from tests import WatchdogTestCase


def write_clip(path, count=12, size=(64, 48)):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 15.0, size)
    for n in range(count):
        frame = np.full((size[1], size[0], 3), 10 * n, dtype=np.uint8)
        cv2.rectangle(frame, (n * 4, 10), (n * 4 + 8, 20), (255, 255, 255), -1)
        writer.write(frame)
    writer.release()


class FreshFrameCapture:
    """grab/retrieve like cv2.VideoCapture: every retrieve() returns a newly allocated frame."""

    def __init__(self, count=30, shape=(48, 64, 3)):
        self.count = count
        self.shape = shape
        self.made = []
        self._n = 0

    def isOpened(self):
        return True

    def grab(self):
        time.sleep(0.01)
        if self._n >= self.count:
            return False
        self._n += 1
        return True

    def retrieve(self):
        # textured like a camera picture (a flat frame is rejected by the corruption filter)
        frame = np.random.default_rng(self._n).integers(0, 256, self.shape, dtype=np.uint8)
        self.made.append(frame)
        return True, frame

    def get(self, _prop):
        return 0.0

    def set(self, *_args):
        return True

    def release(self):
        pass


class RetrieveAllocationTests(WatchdogTestCase):
    def test_retrieve_returns_a_new_array_every_time(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'clip.avi'
            write_clip(path)
            capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
            self.assertTrue(capture.grab())
            _, first = capture.retrieve()
            kept = first.copy()
            self.assertTrue(capture.grab())
            _, second = capture.retrieve()
            capture.release()
        self.assertFalse(np.shares_memory(first, second))
        self.assertTrue(np.array_equal(first, kept))     # the next retrieve did not overwrite it
        self.assertFalse(np.array_equal(first, second))


class LiveDisplayFrameTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_live_path_publishes_and_screenshots_the_reader_frame_without_copying(self):
        capture = FreshFrameCapture()
        screenshot_frames = []
        worker = CaptureWorker('camera', 0, None, dict(DEFAULT_SETTINGS), algorithm='mog2',
                               screenshot_writer=object())
        worker._screenshot_capture.update = lambda frame, *_a: screenshot_frames.append(frame)
        published = []
        original = worker._publish_frame
        worker._publish_frame = lambda frame, info: (published.append((frame, frame.copy())), original(frame, info))
        with patch.object(app.cv2, 'VideoCapture', return_value=capture):
            thread = threading.Thread(target=worker._run_live_source)
            thread.start()
            deadline = time.monotonic() + 20
            while len(published) < 5 and time.monotonic() < deadline:
                time.sleep(0.01)
            worker.request('stop')
            thread.join(20)
        self.assertGreaterEqual(len(published), 5)
        made = {id(frame) for frame in capture.made}
        for frame, snapshot in published:
            self.assertIn(id(frame), made)          # the reader frame itself, no full-res copy
            self.assertTrue(np.array_equal(frame, snapshot))   # and its pixels stay as published
        self.assertTrue(screenshot_frames)
        for frame in screenshot_frames:
            self.assertIn(id(frame), made)


class VideoTearingTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_published_video_frames_are_never_overwritten_by_later_frames(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'clip.avi'
            write_clip(source, count=20)
            worker = CaptureWorker('video', str(source), str(Path(folder) / 'out.avi'),
                                   dict(DEFAULT_SETTINGS), algorithm='mog2')
            published = []
            original = worker._publish_frame
            worker._publish_frame = lambda frame, info: (published.append((frame, frame.copy())),
                                                         original(frame, info))
            worker._run_video()
            if worker._writer is not None:
                worker._writer.release()
            worker._capture.release()
        self.assertGreaterEqual(len(published), 10)
        for number, (frame, snapshot) in enumerate(published):
            with self.subTest(frame=number):
                self.assertTrue(np.array_equal(frame, snapshot))
