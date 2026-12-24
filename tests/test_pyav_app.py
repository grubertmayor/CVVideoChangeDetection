"""S7 V2: the app reads RTSP through PyAV (pyav_capture) when the user chooses it (the default for new settings);
a damaged frame never reaches the screen or the detector; silence alone, not missing clean frames, reopens."""
import os
import threading
import time
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtWidgets import QApplication

import app
import video_pairs
from app import DEFAULT_SETTINGS, CaptureWorker
from params import PARAM_SPECS
from tests import WatchdogTestCase
from tests.test_reconnect import LiveRun, ScriptedCapture

URL = 'rtsp://camera.example/live'


class SettingsTest(WatchdogTestCase):
    def test_backend_choice_and_udp_buffer(self):
        backend = PARAM_SPECS['capture_backend']
        self.assertEqual(backend.options, ('pyav', 'ffmpeg', 'gstreamer'))
        self.assertEqual(backend.default, 'pyav')
        self.assertIn('PyAV', backend.what)
        buffer = PARAM_SPECS['rtsp_udp_buffer_kb']
        self.assertEqual((buffer.default, buffer.min, buffer.max, buffer.unit), (4096, 256, 32768, 'КБ'))
        self.assertTrue(buffer.new)
        self.assertIn('Збільшення', buffer.tooltip)
        self.assertEqual(DEFAULT_SETTINGS['capture_backend'], 'pyav')


class OpenTest(WatchdogTestCase):
    def _worker(self, transport='udp', **settings):
        values = {'capture_backend': 'pyav', 'rtsp_open_timeout_s': 4.0, 'rtsp_stall_timeout_ms': 1500}
        values = video_pairs.set_own(values, 'pyav', 'udp', 'rtsp_udp_buffer_kb', 2048)    # S12 P1: per pair
        values.update(settings)
        return CaptureWorker('rtsp', URL, '', values, rtsp_transport=transport)

    def test_pyav_gets_the_gui_transport_and_settings(self):
        capture = Mock()
        capture.isOpened.return_value = True
        with patch.object(app, 'PyAvRtspCapture', return_value=capture) as make, \
                patch('app.cv2.VideoCapture') as ffmpeg:
            opened = self._worker()._open_rtsp_capture()
        self.assertIs(opened, capture)
        ffmpeg.assert_not_called()
        make.assert_called_once_with(URL, transport='udp', open_timeout_ms=4000,
                                     silence_timeout_ms=20000,     # S12 R1: rtsp_old_session_keep_s
                                     udp_buffer_kb=2048, latency_guard_ms=600,
                                     catchup_timeout_ms=5000, gap_hold=True,
                                     reorder_queue=64, max_delay_ms=100)        # S12 P1: the PyAV · UDP pair

    def test_failure_never_falls_back(self):
        from pyav_capture import PyAvOpenError
        with patch.object(app, 'PyAvRtspCapture',
                          side_effect=PyAvOpenError('[Errno 10061] Connection refused')) as make, \
                patch('app.cv2.VideoCapture') as ffmpeg, patch.object(app, 'GstRtspCapture') as gst:
            with self.assertRaises(RuntimeError) as raised:
                self._worker('tcp')._open_rtsp_capture()
        ffmpeg.assert_not_called()
        gst.assert_not_called()
        self.assertTrue(all(call.kwargs['transport'] == 'tcp' for call in make.call_args_list))

    def test_missing_pyav_takes_the_usual_failure_path(self):
        statuses = []
        worker = self._worker()
        worker.statusChanged.connect(statuses.append)
        with patch.object(app, 'pyav_available', return_value=False):
            with self.assertRaises(RuntimeError) as raised:
                worker._open_rtsp_capture()
        self.assertIn('pixi run robot_deps', str(raised.exception))
        self.assertIn('RTSP · UDP · не вдалося підключитися', statuses)

    def test_missing_pyav_says_how_to_install(self):
        with patch.object(app, 'PyAvRtspCapture', None):
            with self.assertRaises(RuntimeError) as raised:
                self._worker()._open_rtsp_capture()
        self.assertIn('pixi run robot_deps', str(raised.exception))


class StateCapture(ScriptedCapture):
    """A PyAV-like capture: packets keep coming (packet_age_s small) while no clean frame is handed out."""

    def __init__(self, clean_frames, **kw):
        super().__init__(**kw)
        self.clean_frames = clean_frames
        self._state = ('ok', '')

    def grab(self):
        if self.delivered >= self.clean_frames:
            self._state = ('loss', 'втрата пакетів · чекаю ключовий кадр')
            self.released.wait(0.1)
            return False
        return super().grab()

    def packet_age_s(self, now=None):
        return 0.05

    def state(self, now=None):
        return self._state

    def stall_reason(self):
        return None


class SilenceRuleTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_waiting_for_a_key_frame_is_not_a_stall(self):
        capture = StateCapture(clean_frames=10)
        with LiveRun([capture]) as run:                     # stall timeout 500 ms
            self.assertTrue(run.wait_for(lambda: capture.delivered >= 10, 5))
            time.sleep(1.5)
            self.assertEqual(len(run.open_times), 1)
            self.assertEqual(run.worker.take_metrics()['video_state'], 'втрата пакетів · чекаю ключовий кадр')
        self.assertEqual(run.errors, [])

    def test_no_clean_frame_for_long_reopens(self):
        """Review: packets keep coming, no clean frame for 5 x the stall timeout (2.5 s here): a new session."""
        capture = StateCapture(clean_frames=10)
        with LiveRun([capture, ScriptedCapture()]) as run:
            self.assertTrue(run.wait_for(lambda: capture.delivered >= 10, 5))
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 6), 'no reopen')
            gap = run.open_times[1] - capture.last_frame_at
        self.assertGreaterEqual(gap, 2.4)

    def test_a_dead_session_reopens(self):
        capture = StateCapture(clean_frames=5)
        capture.stall_reason = lambda: 'dead'
        with LiveRun([capture, ScriptedCapture()]) as run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5), 'no reopen')


class OverlayTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_last_good_frame_is_not_darkened_under_the_text(self):
        # S10 U3: no darkening any more (the state text sits small in the top-right corner)
        canvas = app.VideoCanvas()
        canvas.resize(320, 180)
        canvas.set_frame(np.full((90, 160, 3), 200, dtype=np.uint8))
        canvas.show()
        target = canvas._image_geometry()
        x, y = target.left() + 4, target.top() + 4           # inside the image, away from the banner
        bright = canvas.grab().toImage().pixelColor(x, y).red()
        canvas.set_stale_text('втрата пакетів · чекаю ключовий кадр')
        dark = canvas.grab().toImage().pixelColor(x, y).red()
        canvas.close()
        self.assertGreater(bright, 150)
        self.assertEqual(dark, bright)

    def test_indicator_prefers_the_capture_state(self):
        self.assertEqual(app.video_overlay_text(0.2, 2.0, 'втрата пакетів · чекаю ключовий кадр'),
                         'втрата пакетів · чекаю ключовий кадр')
        self.assertEqual(app.video_overlay_text(3.4, 2.0, ''), 'немає сигналу 3 с')
        self.assertEqual(app.video_overlay_text(3.4, 2.0, 'немає сигналу 4 с'), 'немає сигналу 4 с')
        self.assertEqual(app.video_overlay_text(0.2, 2.0, ''), '')


class RealStreamTest(WatchdogTestCase):
    """PyAvRtspCapture against a real MediaMTX stream with the burnt-in clock (skipped without the bench)."""

    def test_frames_and_delay(self):
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        mediamtx = os.path.join(root, '.bench', 'mediamtx', 'mediamtx.exe')
        if not (os.path.isfile(mediamtx) and importlib.util.find_spec('av')):
            self.skipTest('needs .bench/mediamtx and PyAV')
        from pathlib import Path
        from tools.sim import bench_camera
        from tools import video_clock
        from pyav_capture import PyAvRtspCapture
        server = bench_camera.start_mediamtx(mediamtx, 8754, 8790, 8700, Path(root, '.bench', 'run', 'mediamtx-8754'))
        self.addCleanup(lambda: (server.kill(), server.wait(5)))
        camera = bench_camera.Camera('weak', bench_camera.PROFILES['weak'], 8754, seconds=20)
        time.sleep(1.0)
        camera.start()
        self.addCleanup(lambda: (camera.stop_event.set(), camera.join(10)))
        time.sleep(2.0)
        cap = PyAvRtspCapture('rtsp://127.0.0.1:8754/weak', 'tcp', open_timeout_ms=8000)
        self.addCleanup(cap.release)
        delays, deadline = [], time.perf_counter() + 6
        while time.perf_counter() < deadline:
            if cap.grab():
                ok, image = cap.retrieve()
                code = video_clock.read_code(image)
                if code is not None:
                    delays.append(video_clock.delay_ms(code[0], time.time() * 1000))
        self.assertGreater(len(delays), 30)
        self.assertLess(float(np.median(delays)), 400)
        self.assertEqual(cap.stats()['held_back'], 0)


class OldSettingsTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_saved_settings_without_the_backend_keep_ffmpeg(self):
        import tempfile
        from pathlib import Path
        from PySide6.QtCore import QSettings
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = QSettings(str(Path(folder.name) / 'settings.ini'), QSettings.Format.IniFormat)
        store.setValue('rtsp_stall_timeout_ms', 3000)          # a user from before the backend choice
        store.sync()
        with patch.object(app.MainWindow, '_start_gstreamer_probe'), patch.object(app, 'QSettings',
                                                                                  return_value=store):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        self.assertEqual(window.settings_values['capture_backend'], 'ffmpeg')

    def test_the_default_follows_pyav_availability(self):
        import importlib
        import params
        with patch('importlib.util.find_spec', return_value=None):
            reloaded = importlib.reload(params)
            self.assertEqual(reloaded.PARAM_SPECS['capture_backend'].default, 'ffmpeg')
        importlib.reload(params)
