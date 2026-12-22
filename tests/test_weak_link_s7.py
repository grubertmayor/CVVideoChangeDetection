"""S7 V6: the video HUD (delay + state + kbit/s) and the «слабкий зв'язок» switch (sub stream, native size)."""
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QCheckBox, QLineEdit

import app
from params import PARAM_SPECS
from tests import WatchdogTestCase

MAIN = 'rtsp://cam.example/main'
SUB = 'rtsp://cam.example/sub'


class HudTextTest(WatchdogTestCase):
    def test_every_state_reads_for_the_operator(self):
        self.assertEqual(app.video_hud_text('ok', 120.4, 310.0, False), 'відео: OK · відставання 120 мс · 310 кбіт/с')
        self.assertEqual(app.video_hud_text('loss', 900, None, 'SD'),
                         'відео: втрата пакетів · відставання 900 мс · SD')
        self.assertIn('наздоганяю', app.video_hud_text('catchup', 700, None, False))
        self.assertIn('немає сигналу', app.video_hud_text('no_signal', None, None, False))
        self.assertIn('перепідключення · спроба 2', app.video_hud_text('reconnect', None, None, False, attempt=2))
        self.assertNotIn('відставання', app.video_hud_text('reconnect', 500, None, False, attempt=1))

    def test_the_worker_reports_reconnecting_first(self):
        worker = app.CaptureWorker('rtsp', MAIN, None, dict(app.DEFAULT_SETTINGS))
        state = Mock()
        state.state.return_value = ('loss', 'втрата пакетів · чекаю ключовий кадр')
        worker._capture = state
        self.assertEqual(worker.hud_state()[0], 'loss')
        worker._reconnect_attempt = 3
        self.assertEqual(worker.hud_state(), ('reconnect', 3))

    def test_kbps_comes_from_the_capture_packets(self):
        worker = app.CaptureWorker('rtsp', MAIN, None, dict(app.DEFAULT_SETTINGS))
        capture = Mock()
        capture.packets.snapshot.return_value = {'bitrate_kbps': 287.6}
        worker._capture = capture
        capture.packet_age_s.return_value = 0.1
        self.assertAlmostEqual(worker.video_kbps(), 287.6)
        capture.packet_age_s.return_value = 5.0           # packets stopped: no old rate
        self.assertIsNone(worker.video_kbps())
        worker._capture = object()                       # OpenCV: no packet counts
        self.assertIsNone(worker.video_kbps())


class NativeSizeTest(WatchdogTestCase):
    def test_weak_link_processes_at_native_size(self):
        worker = app.CaptureWorker('rtsp', SUB, None, dict(app.DEFAULT_SETTINGS))
        self.assertEqual(worker._processing_dimension({'processing_max_dimension': 320}), 320)
        worker.native_processing = True                # S10 U3: an SD stream: the setting, capped at 640
        self.assertEqual(worker._processing_dimension({'processing_max_dimension': 320}), 320)
        self.assertEqual(worker._processing_dimension({'processing_max_dimension': 0}), 640)


class SettingTest(WatchdogTestCase):
    def test_the_switch_is_a_new_setting_off_by_default(self):
        spec = PARAM_SPECS['weak_link_mode']
        self.assertIs(spec.default, False)
        self.assertTrue(spec.new)
        self.assertIn('SD URL', spec.what)                      # S10 U3: the typed camera's SD stream
        self.assertIn('переноситься', spec.what)                 # ... and the one-off migration of the list
        self.assertFalse(spec.ui)                                  # no switch: HD / SD on the camera


class FormTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def make_window(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = QSettings(str(Path(folder.name) / 's.ini'), QSettings.Format.IniFormat)
        with patch.object(app.MainWindow, '_start_gstreamer_probe'), patch.object(app, 'QSettings',
                                                                                  return_value=store):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        window.capture_backend.setCurrentIndex(window.capture_backend.findData('ffmpeg'))
        window.rtsp_url.setText(MAIN)
        return window

    def test_sd_without_a_sub_url_does_not_start(self):
        window = self.make_window()
        self.assertIsNone(window.findChild(QCheckBox, 'sourceWeakLink'))     # S10 U3: no switch any more
        with patch.object(app.QMessageBox, 'warning') as warn, patch.object(window, '_start_worker') as start:
            window._start_rtsp(stream='sd')
        start.assert_not_called()
        self.assertIn('SD URL', warn.call_args.args[2])

    def test_sd_opens_the_sub_url_at_native_size(self):
        window = self.make_window()
        window.findChild(QLineEdit, 'sourceRtspSubUrl').setText(SUB)
        with patch.object(window, '_ensure_stopped', return_value=True), \
                patch.object(window, '_start_worker') as start:
            window._start_rtsp(stream='sd')
        self.assertEqual(start.call_args.args[1], SUB)
        self.assertTrue(start.call_args.kwargs.get('weak_link'))

    def test_off_opens_the_main_url(self):
        window = self.make_window()
        window.findChild(QLineEdit, 'sourceRtspSubUrl').setText(SUB)
        with patch.object(window, '_ensure_stopped', return_value=True), \
                patch.object(window, '_start_worker') as start:
            window._start_rtsp()
        self.assertEqual(start.call_args.args[1], MAIN)
        self.assertFalse(start.call_args.kwargs.get('weak_link'))


class CliTest(WatchdogTestCase):
    def test_app_arguments(self):
        args = app.parse_arguments(['--rtsp', MAIN, '--weak-link', '--sub-url', SUB])
        self.assertTrue(args.weak_link)
        self.assertEqual(args.sub_url, SUB)

    def test_weak_link_needs_a_sub_url(self):
        with self.assertRaises(SystemExit):
            app.check_arguments(app.parse_arguments(['--rtsp', MAIN, '--weak-link']))

    def test_the_check_tool_takes_the_sd_stream_of_the_main_camera(self):
        # S10 U3: the S7 "sub" camera is now the main camera's SD URL (an old file's sub camera migrates to it)
        from robot.robot_profiles import CAMERA_ROLES, Camera
        from tools.video_link_check import resolve_camera
        self.assertIn('sub', CAMERA_ROLES)                     # still read from old files
        profile = Mock(cameras=(Camera('front', MAIN, 'main', sd_url=SUB),))
        profile.name = 'r1'
        store = Mock()
        store.get.return_value = profile
        self.assertEqual(resolve_camera('r1', store), (MAIN, 'r1/front'))
        self.assertEqual(resolve_camera('r1', store, weak_link=True), (SUB, 'r1/front SD'))
        with self.assertRaises(ValueError):
            resolve_camera('r1/front', store, weak_link=True)
        with self.assertRaises(ValueError):
            resolve_camera(MAIN, store, weak_link=True)
        profile.cameras = (Camera('front', MAIN, 'main'),)
        with self.assertRaises(ValueError):
            resolve_camera('r1', store, weak_link=True)


class WindowHudTest(FormTest):
    def test_the_window_puts_the_worker_state_on_the_video(self):
        window = self.make_window()
        worker = Mock()
        worker.hud_state.return_value = ('loss', 'втрата пакетів · чекаю ключовий кадр')
        worker.take_metrics.return_value = {'stream_lag_ms': 800.0}
        worker.video_kbps.return_value = 250.0
        worker.video_state_text.return_value = ''
        window.worker, window.worker_source_type, window._last_new_frame_at = worker, 'rtsp', 100.0
        self.addCleanup(setattr, window, 'worker', None)
        window._update_stale_indicator(100.5)
        self.assertEqual(window.canvas.hud_text, 'відео: втрата пакетів · 250 кбіт/с')   # frames held: no lag
        worker.hud_state.return_value = ('ok', '')
        window._update_stale_indicator(100.5)
        self.assertEqual(window.canvas.hud_text, 'відео: OK · відставання 800 мс · 250 кбіт/с')
        worker.hud_state.return_value = ('ok', '')
        window._update_stale_indicator(104.0)                       # no frame for 4 s > the 2 s stall
        self.assertTrue(window.canvas.hud_text.startswith('відео: немає сигналу'))
        self.assertNotIn('відставання', window.canvas.hud_text)    # an old lag would mislead
        window.worker_source_type = 'video'
        window._update_stale_indicator(104.0)
        self.assertEqual(window.canvas.hud_text, '')
        window.worker = None


class ReviewFixesTest(FormTest):
    def test_a_cli_start_without_weak_link_clears_a_saved_switch(self):
        window = self.make_window()
        window._setting_changed('weak_link_mode', True)      # saved from an earlier session
        with patch.object(window, '_ensure_stopped', return_value=True), \
                patch.object(window, '_start_worker') as start:
            window._start_rtsp_from_arguments(MAIN)
        self.assertEqual(start.call_args.args[1], MAIN)
        self.assertTrue(window._settings_snapshot()['weak_link_mode'])     # the saved value is untouched

    def test_the_switch_row_is_gone(self):
        window = self.make_window()                          # S10 U3: HD / SD per camera instead
        rows = [item for item in window._copy_selection_items
                if item['row'].objectName() == 'sourceWidget:weak_link_mode']
        self.assertEqual(rows, [])

    def test_the_hud_sits_below_the_corrupted_badge(self):
        from PySide6.QtGui import QImage, QPainter
        window = self.make_window()
        canvas = window.canvas
        canvas.resize(640, 480)
        canvas.set_hud_text('відео: OK · відставання 10 мс')
        target = canvas.rect()
        picture = QImage(640, 480, QImage.Format.Format_ARGB32)
        picture.fill(0)
        painter = QPainter(picture)
        canvas._paint_hud(painter, target)
        painter.end()
        self.assertEqual(picture.pixelColor(10, 10).alpha(), 0)          # the badge's corner stays clear
        self.assertGreater(picture.pixelColor(10, 470).alpha(), 0)       # the plate is at the bottom


class PacketStatsLockTest(WatchdogTestCase):
    def test_snapshot_while_adding_from_another_thread(self):
        import threading
        from video_stats import PacketStats
        stats = PacketStats(window_s=0.05)
        stop = threading.Event()

        def add():
            t = 0.0
            while not stop.is_set():
                t += 0.001
                stats.add(t, 1000, False, t)
        thread = threading.Thread(target=add)
        thread.start()
        try:
            for _ in range(3000):
                stats.snapshot()
        finally:
            stop.set()
            thread.join()
