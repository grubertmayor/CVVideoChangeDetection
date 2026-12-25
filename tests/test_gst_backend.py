"""GStreamer capture backend: settings, strict selection (no fallback), UI choice, real stream contract."""

import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QComboBox

import app
import video_pairs
import gst_support
from app import CaptureWorker, MainWindow
from params import PARAM_SPECS
from tests import WatchdogTestCase

URL = 'rtsp://user:secret@camera.example/live'


class BackendSettingsTests(WatchdogTestCase):
    def test_backend_latency_and_decoder_are_registered_new_settings(self):
        backend = PARAM_SPECS['capture_backend']
        self.assertEqual((backend.default, tuple(backend.options)),          # S7 V2: PyAV is the new default
                         ('pyav', ('pyav', 'ffmpeg', 'gstreamer')))
        latency = PARAM_SPECS['gst_latency_ms']
        self.assertEqual(latency.default, 0)
        decoder = PARAM_SPECS['gst_decoder']
        self.assertEqual((decoder.default, tuple(decoder.options)), ('auto', ('auto', 'hardware', 'software')))
        for spec in (backend, latency, decoder):
            with self.subTest(key=spec.key):
                self.assertTrue(spec.new)
                self.assertEqual(spec.apply_mode, 'restarts_source')
        self.assertTrue(latency.guessed and decoder.guessed)


class BackendSelectionTests(WatchdogTestCase):
    def _worker(self, transport='udp', **settings):
        values = {'capture_backend': 'gstreamer', 'gst_decoder': 'software',
                  'rtsp_open_timeout_s': 4.0, 'rtsp_stall_timeout_ms': 1500}
        values = video_pairs.set_own(values, 'gstreamer', 'udp', 'gst_latency_ms', 120)    # S12 P1: per pair
        values.update(settings)
        return CaptureWorker('rtsp', URL, '', values, rtsp_transport=transport)

    def test_gstreamer_backend_gets_the_gui_transport_and_settings(self):
        capture = Mock()
        capture.isOpened.return_value = True
        with patch.object(app, 'GstRtspCapture', return_value=capture) as make, \
                patch('app.cv2.VideoCapture') as ffmpeg:
            opened = self._worker()._open_rtsp_capture()
        self.assertIs(opened, capture)
        ffmpeg.assert_not_called()
        make.assert_called_once_with(URL, transport='udp', latency_ms=120, decoder='software',
                                     open_timeout_ms=4000, stall_timeout_ms=1500,
                                     drop_on_latency=True, retransmission=False,
                                     udp_timeout_ms=20000,          # S12 R1: rtsp_old_session_keep_s
                                     rtp_timestamps=False)          # S12 T1: RTP frame times on TCP only

    def test_gstreamer_failure_never_falls_back_to_ffmpeg_or_the_other_transport(self):
        from gst_capture import GstreamerOpenError
        with patch.object(app, 'GstRtspCapture',
                          side_effect=GstreamerOpenError('Unhandled error (461 Unsupported transport)')) as make, \
                patch('app.cv2.VideoCapture') as ffmpeg:
            with self.assertRaises(RuntimeError) as raised:
                self._worker('udp')._open_rtsp_capture()
        ffmpeg.assert_not_called()
        self.assertEqual(make.call_count, 1)
        self.assertEqual(make.call_args.kwargs['transport'], 'udp')
        message = str(raised.exception)
        self.assertIn('461', message)
        self.assertIn('TCP', message)              # the hint: choose TCP in the form
        self.assertNotIn('secret', message)

    def test_gstreamer_transport_refusal_gets_the_461_hint(self):
        # rtspsrc's text when the camera answers SETUP with 461 (measured against mediamtx, TCP only)
        text = ('No supported stream was found. You might need to allow more transport protocols or may '
                'otherwise be missing the right GStreamer RTSP extension plugin.')
        message = app.rtsp_connection_error('udp', text, URL)
        self.assertIn('461', message)
        self.assertIn('використайте TCP', message)

    def test_default_backend_is_ffmpeg(self):
        capture = Mock()
        capture.isOpened.return_value = True
        with patch.object(app, 'GstRtspCapture') as make, \
                patch('app.cv2.VideoCapture', return_value=capture):
            CaptureWorker('rtsp', URL, '', {}, rtsp_transport='tcp')._open_rtsp_capture()
        make.assert_not_called()

    def test_the_form_defaults_open_pyav(self):
        """S7 V2: new settings (the form's defaults) read through PyAV; settings without the key keep FFmpeg."""
        capture = Mock()
        capture.isOpened.return_value = True
        with patch.object(app, 'GstRtspCapture') as make, patch.object(app, 'PyAvRtspCapture',
                                                                      return_value=capture) as pyav, \
                patch('app.cv2.VideoCapture') as ffmpeg:
            CaptureWorker('rtsp', URL, '', dict(app.DEFAULT_SETTINGS), rtsp_transport='tcp')._open_rtsp_capture()
        make.assert_not_called()
        ffmpeg.assert_not_called()
        pyav.assert_called_once()

    def test_saved_ffmpeg_still_opens_ffmpeg(self):
        capture = Mock()
        capture.isOpened.return_value = True
        with patch.object(app, 'PyAvRtspCapture') as pyav, patch('app.cv2.VideoCapture', return_value=capture):
            CaptureWorker('rtsp', URL, '', {'capture_backend': 'ffmpeg'}, rtsp_transport='tcp')._open_rtsp_capture()
        pyav.assert_not_called()


class BackendChoiceUiTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.folder = tempfile.TemporaryDirectory()
        self.settings = QSettings(str(Path(self.folder.name) / 'settings.ini'), QSettings.IniFormat)

    def tearDown(self):
        self.folder.cleanup()
        gst_support.reset_cache()
        super().tearDown()

    def _window(self, status):
        with patch.object(MainWindow, '_start_gstreamer_probe'),                 patch.object(app, 'QSettings', return_value=self.settings):
            window = MainWindow(None, None)
            window._apply_gstreamer_status(status)
        return window

    def test_backend_is_saved_in_video_and_the_profile_asks_no_transport(self):
        window = self._window(gst_support.GstStatus(True, 'GStreamer 1.28.9'))
        try:
            combo = window.findChild(QComboBox, 'sourceCaptureBackend')
            self.assertIsNotNone(combo)
            self.assertEqual(combo.currentData(), 'pyav')                    # S7 V2: the new default
            self.assertTrue(window.ip_page.settings_tab.isAncestorOf(combo))
            self.assertTrue(window.rtsp_controls.isAncestorOf(combo))
            self.assertEqual(combo.parentWidget().objectName(), 'sourceWidget:capture_backend')
            self.assertFalse(window.ip_page.settings_tab.isAncestorOf(window.rtsp_transport))
            editor = window.ip_page.camera_editor
            self.assertTrue(window.robot_pages.profile_page.isAncestorOf(editor))
            editor.add_row(None)
            boxes = editor.table.findChildren(QComboBox)              # S13 U6: asked once, in Налаштування -> Відео
            self.assertFalse(any(box.findData('udp') >= 0 for box in boxes))
            combo.setCurrentIndex(combo.findData('gstreamer'))
            self.assertEqual(window._settings_snapshot()['capture_backend'], 'gstreamer')
            self.settings.sync()
        finally:
            window.close()
        reopened = self._window(gst_support.GstStatus(True, 'GStreamer 1.28.9'))
        try:
            self.assertEqual(reopened.findChild(QComboBox, 'sourceCaptureBackend').currentData(), 'gstreamer')
        finally:
            reopened.close()

    def test_unavailable_gstreamer_is_disabled_with_the_reason(self):
        status = gst_support.GstStatus(False, 'GStreamer недоступний: бракує елементів avdec_h264. '
                                              'Див. docs/gstreamer_setup.md.', missing=('avdec_h264',))
        window = self._window(status)
        try:
            combo = window.findChild(QComboBox, 'sourceCaptureBackend')
            item = combo.model().item(combo.findData('gstreamer'))
            self.assertFalse(item.isEnabled())
            self.assertEqual(combo.currentData(), 'pyav')
            self.assertIn('avdec_h264', combo.toolTip())
            self.assertIn('docs/gstreamer_setup.md', combo.toolTip())
        finally:
            window.close()


MEDIAMTX = Path('datasets/tools/mediamtx/mediamtx.exe')


@unittest.skipUnless(MEDIAMTX.is_file() and importlib.util.find_spec('gi'), 'needs mediamtx and GStreamer')
class GstreamerStreamContractTests(WatchdogTestCase):
    """A real RTSP stream (bench generator -> mediamtx) through GstRtspCapture and LatestFrameReader."""

    def test_frames_are_native_bgr_new_arrays_through_the_reader(self):
        from gst_capture import GstRtspCapture
        from tools import latency_bench as bench
        with tempfile.TemporaryDirectory() as folder, bench.Server(1.0, Path(folder)):
            capture = GstRtspCapture('rtsp://127.0.0.1:{}/{}'.format(bench.SERVER_PORT, bench.STREAM_PATH),
                                     transport='tcp', decoder='software')
            reader = app.LatestFrameReader(capture)
            frames, sequence, generation = [], 0, 0
            deadline = time.monotonic() + 10
            while len(frames) < 10 and time.monotonic() < deadline:
                result = reader.read_latest_detailed(sequence, generation, 1.0)
                generation = result['generation']
                if result['ret']:
                    sequence = result['sequence']
                    frames.append((result['frame'], result['frame'].copy()))
            reader.stop()
            capture.release()
        self.assertGreaterEqual(len(frames), 10)
        indices = []
        for frame, snapshot in frames:
            self.assertEqual((frame.shape, frame.dtype), ((bench.HEIGHT, bench.WIDTH, 3), np.uint8))
            self.assertTrue(np.array_equal(frame, snapshot))       # never overwritten later
            indices.append(bench.decode_index(frame))
        self.assertNotIn(None, indices)
        self.assertEqual(indices, sorted(indices))
        self.assertEqual(capture.decoder_name, 'avdec_h264')

    def test_release_from_another_thread_ends_a_stalled_grab(self):
        import threading
        from gst_capture import GstRtspCapture
        from tools import latency_bench as bench
        with tempfile.TemporaryDirectory() as folder, bench.Server(1.0, Path(folder)) as server:
            capture = GstRtspCapture('rtsp://127.0.0.1:{}/{}'.format(bench.RELAY_PORT, bench.STREAM_PATH),
                                     transport='tcp', decoder='software', stall_timeout_ms=10000)
            self.assertTrue(capture.grab())
            capture.retrieve()
            bench.apply_event(server.link, 'stall', 20.0)      # no data reaches the client
            time.sleep(0.5)
            while capture._sink.try_pull_sample(0) is not None:  # drain what was already decoded
                pass
            timer = threading.Timer(0.3, capture.release)
            started = time.monotonic()
            timer.start()
            grabbed = capture.grab()
            elapsed = time.monotonic() - started
            timer.join()
            server.link.clear()
        self.assertFalse(grabbed)
        self.assertLess(elapsed, 1.5)
