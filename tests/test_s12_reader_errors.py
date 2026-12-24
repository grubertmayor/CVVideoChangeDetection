"""S12 B1: an exception of the capture must not end the reader thread silently.

One bad frame is skipped (no reopen); a few in a row, or a reader thread that ended for any reason, make the worker
reopen at once instead of waiting NO_CLEAN_FRAME_FACTOR x the stall timeout with a standing picture."""
import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

import app
from tests import WatchdogTestCase
from tests.test_reconnect import LiveRun, ScriptedCapture


class PacketsKeepComing(ScriptedCapture):
    """PyAV-like: packets keep arriving (so the silence rule never fires); retrieve() raises after ``good`` frames."""

    def __init__(self, good, bad=10**6, error=None, **kw):
        super().__init__(**kw)
        self.good, self.bad = good, bad
        self.error = error or ValueError('decode failed for rtsp://admin:secret@10.20.30.40:8554/live')
        self.raised = 0
        self.first_raise_at = None

    def retrieve(self):
        if self.good < self.delivered <= self.good + self.bad:
            self.raised += 1
            if self.first_raise_at is None:
                self.first_raise_at = time.perf_counter()
            raise self.error
        return super().retrieve()

    def packet_age_s(self, now=None):
        return 0.05

    def state(self, now=None):
        return ('ok', '')

    def stall_reason(self):
        return None


class ThreadKiller(BaseException):
    """Not an Exception: ends the reader thread like an unexpected interpreter-level error would."""


class ReaderErrorTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_one_bad_frame_is_skipped_without_a_reopen(self):
        capture = PacketsKeepComing(good=5, bad=1)
        with LiveRun([capture]) as run:
            self.assertTrue(run.wait_for(lambda: capture.delivered >= 30, 5))
            self.assertTrue(run.worker._reader._thread.is_alive())
        self.assertEqual(capture.raised, 1)
        self.assertEqual(len(run.open_times), 1)
        self.assertEqual(run.errors, [])

    def test_repeated_exceptions_reopen_at_once(self):
        capture = PacketsKeepComing(good=5)
        with LiveRun([capture, ScriptedCapture()]) as run:      # stall timeout 0.5 s: the old rule waits 2.5 s
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5), 'no reopen')
            gap = run.open_times[1] - capture.first_raise_at
        self.assertLess(gap, 1.0)
        self.assertEqual(run.errors, [])

    def test_a_reader_thread_that_ended_reopens_at_once(self):
        capture = PacketsKeepComing(good=5, error=ThreadKiller('gone'))
        with LiveRun([capture, ScriptedCapture()]) as run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5), 'no reopen')
            gap = run.open_times[1] - capture.first_raise_at
        self.assertLess(gap, 1.0)

    def test_the_log_line_masks_addresses(self):
        capture = PacketsKeepComing(good=2, bad=1)
        app._last_logged.clear()
        with self.assertLogs(app.LOG, level='WARNING') as logs:
            reader = app.LatestFrameReader(capture)
            deadline = time.monotonic() + 5
            while capture.raised == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.1)
            reader.stop()
        text = '\n'.join(logs.output)
        self.assertIn('decode failed', text)
        self.assertNotIn('10.20.30.40', text)
        self.assertNotIn('secret', text)

    def test_an_extra_camera_reopens_at_once_too(self):
        capture = PacketsKeepComing(good=5)
        run = LiveRun([capture, ScriptedCapture()])
        run.worker.display_only = True                        # an extra camera: the same loop, no detector
        with run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5), 'no reopen')
            gap = run.open_times[1] - capture.first_raise_at
        self.assertLess(gap, 1.0)
