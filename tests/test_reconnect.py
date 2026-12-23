"""Weak-network resilience: stall watchdog, background reconnect with backoff, latency guard, stale overlay."""

import os
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

import app
from app import DEFAULT_SETTINGS, CaptureWorker
from params import PARAM_SPECS
from tests import WatchdogTestCase

URL = 'rtsp://camera.example/live'


class ScriptedCapture:
    """grab/retrieve like FFmpeg over RTSP.

    Delivers ``frames`` frames at ``fps``; then, like FFmpeg with a socket
    timeout, each grab() blocks ``stall_s`` and returns False. ``pts_step_ms``
    is how far CAP_PROP_POS_MSEC advances per frame (a smaller step than the
    frame period means the stream falls behind real time).
    """

    def __init__(self, frames=10**6, fps=15.0, stall_s=0.5, pts_step_ms=None, slow_after=None):
        self.frames, self.period, self.stall_s = frames, 1.0 / fps, stall_s
        self.pts_step_ms = 1000.0 / fps if pts_step_ms is None else pts_step_ms
        self.slow_after = slow_after
        self.delivered = 0
        self.pts_ms = 0.0
        self.released = threading.Event()
        self.last_frame_at = None
        self.started = None

    def isOpened(self):
        return True

    def grab(self):
        if self.delivered >= self.frames:
            self.released.wait(self.stall_s)
            return False
        if self.started is None:
            self.started = time.perf_counter()
        due = self.started + (self.delivered + 1) * self.period     # a camera's own clock, no drift
        if self.released.wait(max(0.0, due - time.perf_counter())):
            return False
        self.delivered += 1
        step = self.pts_step_ms
        if self.slow_after is not None and self.delivered > self.slow_after:
            step = 0.0                       # arrival keeps going, the stream time does not
        self.pts_ms += step
        self.last_frame_at = time.perf_counter()
        return True

    def retrieve(self):
        rng = np.random.default_rng(self.delivered)
        return True, rng.integers(0, 256, (48, 64, 3), dtype=np.uint8)

    def get(self, prop):
        if prop == cv2.CAP_PROP_POS_MSEC:
            return self.pts_ms
        if prop == cv2.CAP_PROP_FPS:
            return 1.0 / self.period
        return 0.0

    def set(self, *_args):
        return True

    def release(self):
        self.released.set()


class LiveRun:
    """Run CaptureWorker._run_live_source on a thread with scripted opens."""

    def __init__(self, opens, **settings):
        values = dict(DEFAULT_SETTINGS)
        values.update({'rtsp_stall_timeout_ms': 500, 'rtsp_reconnect_backoff_max_s': 4.0})
        values.update(settings)
        self.worker = CaptureWorker('rtsp', URL, None, values, algorithm='mog2', rtsp_transport='tcp')
        self.opens = list(opens)
        self.open_times = []
        self.errors = []
        self.worker.errorOccurred.connect(self.errors.append)
        self.worker._open_rtsp_capture = self._open
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _open(self, report=True):
        self.open_times.append(time.perf_counter())
        step = self.opens.pop(0) if self.opens else ScriptedCapture()
        if callable(step) and not isinstance(step, ScriptedCapture):
            return step()
        if isinstance(step, Exception):
            raise step
        return step

    def _run(self):
        try:
            self.worker._run_live_source()
        except Exception as error:      # the worker's run() reports it the same way
            self.errors.append(str(error))

    def __enter__(self):
        self.thread.start()
        return self

    def wait_for(self, condition, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return condition()

    def __exit__(self, *exc):
        self.worker.request('stop')
        self.thread.join(10)


class ResilienceSettingsTests(WatchdogTestCase):
    def test_backoff_cap_and_latency_guard_are_registered(self):
        backoff = PARAM_SPECS['rtsp_reconnect_backoff_max_s']
        guard = PARAM_SPECS['rtsp_latency_guard_ms']
        self.assertEqual((backoff.default, guard.default), (4.0, 600))      # S7 V4: the guard was 1000 ms
        for spec in (backoff, guard):
            self.assertTrue(spec.new and spec.guessed)


class StallReconnectTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_stall_reconnects_after_the_stall_timeout_and_keeps_tracks_until_then(self):
        first = ScriptedCapture(frames=15, stall_s=0.5)
        with LiveRun([first, ScriptedCapture()]) as run:
            self.assertTrue(run.wait_for(lambda: run.worker._reader is not None, 5))
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5), 'no reconnect')
            stalled_for = run.open_times[1] - first.last_frame_at
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('last_recover_s', 0) > 0, 5))
            metrics = run.worker.take_metrics()
        self.assertGreaterEqual(stalled_for, 0.45)
        self.assertLess(stalled_for, 1.5)                 # was ~5 s (watchdog) before
        self.assertEqual(metrics['reconnects'], 1)
        self.assertLess(metrics['last_recover_s'], 2.0)
        self.assertEqual(run.errors, [])

    def test_failed_reopens_back_off_and_never_end_the_worker(self):
        failure = RuntimeError('Не вдалося підключитися по TCP. Спробуйте UDP.')
        opens = [ScriptedCapture(frames=10, stall_s=0.5), failure, failure, failure, ScriptedCapture()]
        with LiveRun(opens, rtsp_reconnect_backoff_max_s=1.0) as run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 5, 10), run.open_times)
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('reconnects', 0) == 1, 5))
        # S12 R1: opens are staggered ATTEMPT_STAGGER_S apart; the back-off (0.5, 1.0, capped 1.0) is shorter here
        gaps = np.diff(run.open_times[1:])
        np.testing.assert_allclose(gaps, [1.2, 1.2, 1.2], atol=0.25)
        self.assertEqual(run.errors, [])

    def test_stop_during_a_blocking_reopen_is_fast(self):
        blocked = threading.Event()

        def slow_open():
            blocked.set()
            time.sleep(5.0)                               # an open waiting for its timeout
            return ScriptedCapture()
        with LiveRun([ScriptedCapture(frames=5, stall_s=0.5), slow_open]) as run:
            self.assertTrue(blocked.wait(5))
            started = time.perf_counter()
            run.worker.request('stop')
            run.thread.join(10)
            elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 1.0)
        self.assertEqual(run.errors, [])                  # a stop during a reopen is a normal stop


class LatencyGuardTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_stream_falling_behind_is_reopened(self):
        behind = ScriptedCapture(slow_after=15)           # arrival continues, stream time stops
        with LiveRun([behind, ScriptedCapture()], rtsp_latency_guard_ms=300) as run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5), 'no reopen')
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics()['reconnects'] == 1, 5))
        # >= 300 ms of frames without stream time, held for LATENCY_GUARD_HOLD_S
        self.assertGreaterEqual(behind.delivered, 15 + 4 + int(app.LATENCY_GUARD_HOLD_S * 15))
        self.assertLess(behind.delivered, 15 + 20)

    def test_a_short_catch_up_burst_does_not_reopen(self):
        burst = ScriptedCapture(slow_after=15)
        original_grab = burst.grab

        def grab():
            ok = original_grab()
            if burst.delivered == 15 + 8:             # 3 frames above 300 ms (~0.13 s), then it catches up
                burst.slow_after = None
                burst.pts_ms += 8 * 1000.0 / 15
            return ok
        burst.grab = grab
        with LiveRun([burst], rtsp_latency_guard_ms=300) as run:
            self.assertTrue(run.wait_for(lambda: burst.delivered > 15 + 30, 5))
        self.assertEqual(len(run.open_times), 1)

    def test_stream_lag_is_reported(self):
        with LiveRun([ScriptedCapture()]) as run:
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('capture_sequence', 0) > 10, 5))
            metrics = run.worker.take_metrics()
        self.assertIn('stream_lag_ms', metrics)
        self.assertLess(metrics['stream_lag_ms'], 100.0)


class ReaderWithoutPositionTests(WatchdogTestCase):
    def test_a_backend_without_get_still_delivers_frames(self):
        class Minimal:
            def __init__(self):
                self.n = 0

            def grab(self):
                time.sleep(0.01)
                self.n += 1
                return True

            def retrieve(self):
                return True, np.zeros((4, 4, 3), np.uint8)

            def release(self):
                pass
        reader = app.LatestFrameReader(Minimal())
        try:
            result = reader.read_latest_detailed(0, 0, 2.0)
            deadline = time.monotonic() + 2
            while not result['ret'] and time.monotonic() < deadline:
                result = reader.read_latest_detailed(0, result['generation'], 0.2)
        finally:
            reader.stop()
        self.assertTrue(result['ret'])
        self.assertIsNone(result['stream_lag_ms'])


class StaleIndicatorTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_text_appears_after_the_stall_timeout_with_whole_seconds(self):
        self.assertEqual(app.stale_signal_text(0.4, 0.5), '')
        self.assertEqual(app.stale_signal_text(3.7, 0.5), 'немає сигналу 3 с')

    def test_canvas_paints_the_stale_text_over_the_last_frame(self):
        canvas = app.VideoCanvas()
        canvas.resize(320, 180)
        canvas.set_frame(np.full((90, 160, 3), 200, dtype=np.uint8))
        canvas.set_stale_text('немає сигналу 3 с')
        self.assertEqual(canvas.stale_text, 'немає сигналу 3 с')
        image = canvas.grab().toImage()
        plate = [(x, y) for x in range(320) for y in range(180) if image.pixelColor(x, y).red() < 60]
        self.assertTrue(plate)                            # S10 U3: a small dark plate over the bright frame
        self.assertLess(len(plate), 320 * 180 // 4)       # small, not a darkened frame
        canvas.set_stale_text('')
        self.assertEqual(canvas.stale_text, '')


class WindowStaleWiringTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_live_window_shows_and_clears_the_stale_text_and_network_metric(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QWidget
        with tempfile.TemporaryDirectory() as folder:
            store = QSettings(str(Path(folder) / 's.ini'), QSettings.IniFormat)
            with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                    patch.object(app, 'QSettings', return_value=store):
                window = app.MainWindow(None, None)
            try:
                for key in ('rtsp_reconnect_backoff_max_s', 'rtsp_latency_guard_ms'):
                    self.assertIsNotNone(window.findChild(QWidget, 'sourceWidget:{}'.format(key)), key)
                window.settings_values['rtsp_stall_timeout_ms'] = 500
                window.worker_source_type = 'rtsp'
                window._last_new_frame_at = 100.0
                window._update_stale_indicator(100.3)
                self.assertEqual(window.canvas.stale_text, '')
                window._update_stale_indicator(102.6)
                self.assertEqual(window.canvas.stale_text, 'немає сигналу 2 с')
                window._last_new_frame_at = 102.7
                window._update_stale_indicator(102.8)
                self.assertEqual(window.canvas.stale_text, '')
                window._set_network_metric({'stream_lag_ms': 120.4, 'reconnects': 3, 'last_recover_s': 1.26})
                self.assertEqual(window.network_label.text(), 'Мережа: відставання 120 мс · перепідключень 3')
                self.assertIn('1.3 с', window.network_label.toolTip())
            finally:
                window.close()
