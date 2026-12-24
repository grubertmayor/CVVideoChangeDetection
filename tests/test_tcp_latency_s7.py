"""S7 V4: on TCP the app catches up (PyAV skips to the newest key frame) before it reopens; a PMTU hint."""
import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

import app
from params import PARAM_SPECS
from tests import WatchdogTestCase
from tests.test_reconnect import URL, LiveRun, ScriptedCapture


class SettingsTest(WatchdogTestCase):
    def test_guard_and_catch_up_time(self):
        guard = PARAM_SPECS['rtsp_latency_guard_ms']
        self.assertEqual(guard.default, 600)
        catchup = PARAM_SPECS['rtsp_catchup_timeout_s']
        self.assertEqual((catchup.default, catchup.min, catchup.max, catchup.unit), (5.0, 1.0, 30.0, 'с'))
        self.assertTrue(catchup.new and catchup.guessed)
        self.assertIn('ключов', catchup.what)

    def test_pyav_gets_the_guard(self):
        capture = Mock()
        capture.isOpened.return_value = True
        import video_pairs                      # S12 P1: the guard is a value of the PyAV · TCP pair
        values = video_pairs.set_own(dict(capture_backend='pyav'), 'pyav', 'tcp', 'rtsp_latency_guard_ms', 700)
        with patch.object(app, 'PyAvRtspCapture', return_value=capture) as make:
            app.CaptureWorker('rtsp', URL, '', values, rtsp_transport='tcp')._open_rtsp_capture()
        self.assertEqual(make.call_args.kwargs['latency_guard_ms'], 700)


class CatchingCapture(ScriptedCapture):
    """Stream time stops after frame 20 (lag grows); like PyAV it says it catches up itself."""
    latency_guard_s = 0.2


class AppTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_catching_capture_gets_time_before_a_reopen(self):
        import video_pairs                      # S12 P1: guard and catch-up are values of the backend's TCP pair
        backend = app.DEFAULT_SETTINGS['capture_backend']
        own = video_pairs.set_own({}, backend, 'tcp', 'rtsp_latency_guard_ms', 200)
        if 'rtsp_catchup_timeout_s' in video_pairs.recommended(backend, 'tcp'):
            own = video_pairs.set_own(own, backend, 'tcp', 'rtsp_catchup_timeout_s', 2.0)
        run = LiveRun([CatchingCapture(slow_after=20), ScriptedCapture()], rtsp_catchup_timeout_s=2.0, **own)
        with run:
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('stream_lag_ms', 0) > 300, 5))
            over_at = time.perf_counter()
            self.assertFalse(run.wait_for(lambda: len(run.open_times) > 1, 1.2))      # was 0.5 s
            self.assertTrue(run.wait_for(lambda: len(run.open_times) > 1, 3), 'no reopen after the catch-up time')
            self.assertGreater(run.open_times[1] - over_at, 1.3)

    def test_tcp_sessions_without_a_frame_get_the_mtu_hint(self):
        run = LiveRun([ScriptedCapture(frames=0, stall_s=0.3), ScriptedCapture(frames=0, stall_s=0.3),
                       ScriptedCapture(frames=0, stall_s=0.3), ScriptedCapture()], rtsp_reconnect_backoff_max_s=0.5)
        status = Mock()                    # the worker runs on a plain thread here: no Qt event loop for signals
        run.worker.statusChanged = status
        with app._last_logged_lock:
            app._last_logged.clear()
        with run, self.assertLogs('app', 'WARNING') as logged:
            self.assertTrue(run.wait_for(lambda: any('MTU' in str(c) for c in status.emit.call_args_list), 10),
                            status.emit.call_args_list)
        statuses = [c.args[0] for c in status.emit.call_args_list]
        self.assertTrue(any('black hole' in line for line in logged.output))
        # the hint rides on the attempt status itself, so the next status does not wipe it
        self.assertTrue(any('спроба' in s and 'MTU' in s for s in statuses), statuses)
        hint = [s for s in statuses if 'MTU' in s][0]
        self.assertIn('path_mtu_check', hint)
        self.assertIn('weak_link_setup.md', hint)


class FormTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_catch_up_time_has_a_row_with_its_tooltip(self):
        import tempfile
        from pathlib import Path
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QDoubleSpinBox, QLabel
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = QSettings(str(Path(folder.name) / 'settings.ini'), QSettings.Format.IniFormat)
        with patch.object(app.MainWindow, '_start_gstreamer_probe'), patch.object(app, 'QSettings',
                                                                                  return_value=store):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        field = window.findChild(QDoubleSpinBox, 'sourceRtspCatchup')
        self.assertEqual(field.value(), 5.0)
        self.assertIn('[NEW]', field.toolTip())
        label = window.findChild(QLabel, 'sourceLabel:rtsp_catchup_timeout_s')
        self.assertIn('NEW', label.text())
        field.setValue(8.0)
        self.assertEqual(window._settings_snapshot()['rtsp_catchup_timeout_s'], 8.0)


class CatchUpLimitsTest(WatchdogTestCase):
    def make(self, **kw):
        from pyav_capture import PyAvRtspCapture
        from tests.test_pyav_capture import FakeContainer
        container = FakeContainer([])                     # the gate holds the reader: nothing is demuxed
        cap = PyAvRtspCapture('rtsp://cam/1', 'tcp', opener=lambda *a: container, latency_guard_ms=600,
                              clock=lambda: self.now, **kw)
        self.addCleanup(lambda: (cap._stop.set(), container.gate.release(), cap.release()))
        cap._stream = Mock()
        return cap

    def test_a_pts_jump_back_resets_the_floor(self):
        self.now = 0.0
        cap = self.make()
        for i in range(10):
            self.now = 10 + i * 0.1
            self.assertFalse(cap._skip_for_catch_up(self.now, 10 + i * 0.1, i == 0))
        self.now = 11.1                                       # the camera restarted its clock at pts 0
        self.assertFalse(cap._skip_for_catch_up(self.now, 0.0, True))
        self.now = 11.2
        self.assertFalse(cap._skip_for_catch_up(self.now, 0.1, False))

    def test_catch_up_that_lasts_too_long_is_a_stall_and_flushes_the_decoder(self):
        self.now = 0.0
        cap = self.make(catchup_timeout_ms=2000)
        cap._skip_for_catch_up(0.0, 0.0, True)
        self.now = 1.0
        self.assertTrue(cap._skip_for_catch_up(1.0, 0.1, False))     # 0.9 s behind
        cap._stream.codec_context.flush_buffers.assert_called_once_with()
        self.assertIsNone(cap.stall_reason())
        self.now = 3.1
        self.assertEqual(cap.stall_reason(), 'catchup')
        self.assertTrue(app._rtsp_stalled(cap, 0.0, 2.0))
