"""Live display: resize to the canvas off the UI thread (INTER_AREA, never upscale), overlays stay aligned."""

import os
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

import app
from tests import WatchdogTestCase


def textured(width, height, seed=0):
    return np.random.default_rng(seed).integers(0, 256, (height, width, 3), dtype=np.uint8)


class Source:
    """take_display_frame(): the newest frame once, then None until the next one."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sequence = 0
        self.lock = threading.Lock()

    def push(self):
        with self.lock:
            self.sequence += 1

    def __call__(self):
        with self.lock:
            if self.sequence == 0 or self.sequence == getattr(self, 'taken', 0):
                return None
            self.taken = self.sequence
            frame = self.frames[(self.sequence - 1) % len(self.frames)]
            return {'sequence': self.sequence, 'frame': frame, 'captured_at': time.perf_counter()}


class DisplayScalerTests(WatchdogTestCase):
    def _scaled(self, frame, target):
        source = Source([frame])
        scaler = app.DisplayScaler(source)
        try:
            scaler.set_target(*target)
            source.push()
            deadline = time.monotonic() + 3
            result = None
            while result is None and time.monotonic() < deadline:
                result = scaler.take()
                time.sleep(0.005)
        finally:
            scaler.stop()
        return result

    def test_a_large_frame_is_reduced_with_inter_area_to_the_fitted_size(self):
        frame = textured(3840, 2160)
        result = self._scaled(frame, (960, 600))
        self.assertEqual(result['frame'].shape, (540, 960, 3))
        expected = cv2.resize(frame, (960, 540), interpolation=cv2.INTER_AREA)
        self.assertTrue(np.array_equal(result['frame'], expected))
        self.assertEqual(result['source_size'], (3840, 2160))

    def test_a_small_frame_is_never_upscaled(self):
        frame = textured(640, 360)
        result = self._scaled(frame, (1920, 1080))
        self.assertIs(result['frame'], frame)
        self.assertEqual(result['source_size'], (640, 360))

    def test_widescreen_sd_uses_the_available_width_when_downscaled(self):
        sd = textured(704, 576)
        self.assertEqual(app.DisplayScaler.fit(sd, (640, 360), (16, 11)).shape, (360, 640, 3))
        self.assertEqual(app.DisplayScaler.fit(sd, (640, 360)).shape, (360, 440, 3))

    def test_only_the_newest_frame_is_kept(self):
        frames = [textured(320, 180, seed) for seed in range(3)]
        source = Source(frames)
        scaler = app.DisplayScaler(source)
        try:
            scaler.set_target(320, 180)
            for _ in range(3):
                source.push()
                time.sleep(0.05)
            result = scaler.take()
            self.assertEqual(result['sequence'], 3)
            self.assertIsNone(scaler.take())              # nothing newer yet
        finally:
            scaler.stop()

    def test_stop_ends_the_thread(self):
        scaler = app.DisplayScaler(Source([textured(8, 8)]))
        scaler.stop()
        self.assertFalse(scaler.is_alive())


class CanvasAlignmentTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_overlay_boxes_land_in_the_same_place_for_a_reduced_frame(self):
        full = textured(3840, 2160)
        box = (400, 300, 1200, 900)
        canvas = app.VideoCanvas()
        canvas.resize(960, 540)
        canvas.set_frame(full, overlay_boxes=[box])
        expected = (canvas._pixel_to_canvas(*box[:2]), canvas._pixel_to_canvas(*box[2:]))
        reduced = cv2.resize(full, (960, 540), interpolation=cv2.INTER_AREA)
        canvas.set_frame(reduced, overlay_boxes=[box], source_size=(3840, 2160))
        self.assertEqual((canvas._pixel_to_canvas(*box[:2]), canvas._pixel_to_canvas(*box[2:])), expected)
        self.assertEqual(canvas.source_frame_size(), (3840, 2160))

    def test_a_fitted_frame_is_painted_without_scaling(self):
        canvas = app.VideoCanvas()
        canvas.resize(960, 540)
        canvas.set_frame(textured(960, 540), source_size=(3840, 2160))
        canvas.grab()
        self.assertFalse(canvas.last_paint_scaled)
        canvas.set_frame(textured(3840, 2160))
        canvas.grab()
        self.assertTrue(canvas.last_paint_scaled)


class WindowUsesScalerTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_hd_sd_switch_uses_current_pixel_aspect_and_raw_overlay_coordinates(self):
        from unittest.mock import Mock, patch
        from tests.test_camera_streams import SizedCapture

        class Camera(SizedCapture):
            def get(self, prop):
                if prop == cv2.CAP_PROP_SAR_NUM:
                    return num
                if prop == cv2.CAP_PROP_SAR_DEN:
                    return den
                return super().get(prop)

        with patch.object(app.MainWindow, '_start_gstreamer_probe'):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        window.worker_source_type = 'rtsp'
        worker = Mock()
        worker.take_overlay.return_value = {}
        worker.take_latest_frame.return_value = None
        worker.take_metrics.return_value = {}
        worker.hud_state.return_value = ('ok', None)
        worker.video_kbps.return_value = None
        worker.link_numbers.return_value = None
        window.worker = worker
        window.canvas.resize(640, 360)
        for index, (width, height, num, den, expected) in enumerate((
                (1280, 720, 1, 1, 640), (704, 576, 0, 0, 440), (640, 360, 1, 1, 640),
                (704, 576, 16, 11, 640), (704, 576, 12, 11, 480), (640, 360, 0, 0, 640))):
            with self.subTest(size=(width, height), sar=(num, den)):
                reader = app.LatestFrameReader(Camera(width, height))
                try:
                    self.assertTrue(reader.read_latest_detailed(0, 0, 2)['ret'])
                    display = reader.read_display()
                finally:
                    reader.stop()
                display['sequence'] = index + 1
                worker.take_display_frame.return_value = display
                window._refresh_frame()
                canvas = window.canvas
                self.assertEqual(canvas.source_frame_size(), (width, height))
                self.assertEqual(canvas._image_geometry().getRect(),
                                 ((640 - expected) // 2, 0, expected, 360))
                self.assertEqual(canvas._pixel_to_canvas(width // 4, height // 2), (320 - expected // 4, 180))
                self.assertEqual(canvas._canvas_to_source(320 - expected // 4, 180), (0.25, 0.5))

    def test_live_refresh_takes_the_scaled_frame(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as folder:
            store = QSettings(str(Path(folder) / 's.ini'), QSettings.IniFormat)
            with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                    patch.object(app, 'QSettings', return_value=store):
                window = app.MainWindow(None, None)
            try:
                worker = MagicMock()
                worker.isRunning.return_value = True
                worker.take_overlay.return_value = {}
                worker.take_metrics.return_value = {}
                worker.link_numbers.return_value = None
                worker.take_latest_frame.return_value = None
                window.worker = worker
                window.worker_source_type = 'rtsp'
                scaled = textured(480, 270)
                scaler = MagicMock()
                scaler.take.return_value = {'sequence': 5, 'frame': scaled, 'captured_at': time.perf_counter(),
                                            'source_size': (1920, 1080)}
                window._display_scaler = scaler
                window._refresh_frame()
                worker.take_display_frame.assert_not_called()
                self.assertIs(window.canvas._frame_reference, scaled)
                self.assertEqual(window.canvas.source_frame_size(), (1920, 1080))
            finally:
                window._display_scaler = None
                window.close()


class ScalerLifecycleTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_scaler_follows_the_canvas_size_and_stops_with_the_worker(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as folder:
            store = QSettings(str(Path(folder) / 's.ini'), QSettings.IniFormat)
            with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                    patch.object(app, 'QSettings', return_value=store):
                window = app.MainWindow(None, None)
            try:
                fake = MagicMock()
                fake.take_display_frame.return_value = None
                window.show()
                with patch.object(app, 'CaptureWorker', return_value=fake):
                    window._start_worker('rtsp', 'rtsp://camera.example/live', '', None, 'tcp')
                scaler = window._display_scaler
                self.assertIsNotNone(scaler)
                from PySide6.QtCore import QSize
                from PySide6.QtGui import QResizeEvent
                old = window.canvas.size()
                window.canvas.resize(800, 450)
                QApplication.sendEvent(window.canvas, QResizeEvent(QSize(800, 450), old))
                ratio = window.canvas.devicePixelRatioF()
                self.assertEqual(scaler._target, (round(800 * ratio), round(450 * ratio), False))   # not stretched
                window._worker_finished()
                self.assertIsNone(window._display_scaler)
                self.assertFalse(scaler.is_alive())
            finally:
                window.close()


class DisplayCursorTests(WatchdogTestCase):
    def test_a_new_reader_is_read_from_its_start_even_if_an_old_cursor_was_written_late(self):
        from app import CaptureWorker, DEFAULT_SETTINGS

        class Reader:
            def __init__(self, sequence):
                self.sequence = sequence

            def read_display(self, last):
                if self.sequence > last:
                    return {'sequence': self.sequence, 'frame': None}
                return None
        worker = CaptureWorker('rtsp', 'rtsp://camera.example/live', None, dict(DEFAULT_SETTINGS))
        worker._reader = Reader(900)
        self.assertEqual(worker.take_display_frame()['sequence'], 900)
        worker._reader = Reader(3)                        # reconnect: sequences restart
        worker._last_display_sequence = 900               # the scaler's late write of the old cursor
        display = worker.take_display_frame()
        self.assertIsNotNone(display)
        self.assertEqual(display['sequence'], 3)
