import os
import tempfile
import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock, patch

import cv2
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QDoubleSpinBox, QLabel, QWidget

import app
from app import CaptureWorker, MainWindow, is_valid_rtsp_url
from event_snapshots import EventSnapshots


# A stale value in the environment before an RTSP open; _open_rtsp_once replaces it.
EXPECTED_DEFAULT_CAPTURE_OPTIONS = (
    'rtsp_transport=tcp;fflags=nobuffer+discardcorrupt+fastseek;'
    'flags=low_delay;max_delay=500000;probesize=32768;analyzeduration=0;'
    'buffer_size=65536;threads=0'
)


def transport_from_options(options):
    # OpenCV format: key;value|key;value
    if 'rtsp_transport;udp' in options.split('|'):
        return 'udp'
    if 'rtsp_transport;tcp' in options.split('|'):
        return 'tcp'
    return None


class RtspUrlTests(WatchdogTestCase):
    def test_app_import_sets_no_global_capture_options(self):
        # RTSP options are set per open (_open_rtsp_once); a global default would
        # silently apply to every other FFmpeg capture.
        import subprocess
        import sys
        environment = {k: v for k, v in os.environ.items() if k != 'OPENCV_FFMPEG_CAPTURE_OPTIONS'}
        code = "import app, os; print(os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS'))"
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=environment,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip().splitlines()[-1:], ['None'])

    def test_accepts_rtsp_and_rtsps_urls_with_hosts(self):
        self.assertTrue(is_valid_rtsp_url('rtsp://192.168.1.20:554/stream1'))
        self.assertTrue(
            is_valid_rtsp_url('rtsps://viewer:p%40ss@camera.example/live')
        )

    def test_rejects_urls_without_supported_scheme_or_host(self):
        for value in (
            '',
            'https://camera.example/stream',
            'rtsp:///stream',
            'rtsp://',
            'rtsp://camera.example:invalid/stream',
            'rtsp://camera.example/live stream',
        ):
            with self.subTest(value=value):
                self.assertFalse(is_valid_rtsp_url(value))

    def test_opens_stream_with_ffmpeg_and_timeouts(self):
        url = 'rtsp://user:secret@camera.example/live'
        worker = CaptureWorker('rtsp', url, '', {})
        expected_parameters = []
        if hasattr(cv2, 'CAP_PROP_OPEN_TIMEOUT_MSEC'):
            expected_parameters.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000))
        if hasattr(cv2, 'CAP_PROP_READ_TIMEOUT_MSEC'):
            expected_parameters.extend((cv2.CAP_PROP_READ_TIMEOUT_MSEC, 2000))   # rtsp_stall_timeout_ms default
        if hasattr(cv2, 'CAP_PROP_N_THREADS'):
            expected_parameters.extend((cv2.CAP_PROP_N_THREADS, 1))              # single decoder thread

        fake_capture = Mock()
        fake_capture.isOpened.return_value = True
        with patch('app.cv2.VideoCapture', return_value=fake_capture) as open_capture:
            worker._open_rtsp_capture()

        open_capture.assert_called_once_with(
            url,
            cv2.CAP_FFMPEG,
            expected_parameters,
        )

    def test_rtsp_worker_captures_alert_screenshots(self):
        screenshot_writer = object()
        worker = CaptureWorker(
            'rtsp',
            'rtsp://camera.example/live',
            '',
            {},
            screenshot_writer=screenshot_writer,
        )

        self.assertIsInstance(worker._snapshots, EventSnapshots)
        self.assertIs(worker._snapshots.writer, screenshot_writer)


class RtspStrictTransportTests(WatchdogTestCase):
    def mask_environment(self):
        return patch.dict(
            os.environ,
            {'OPENCV_FFMPEG_CAPTURE_OPTIONS': EXPECTED_DEFAULT_CAPTURE_OPTIONS},
        )

    def options_for(self, transport):
        worker = CaptureWorker(
            'rtsp',
            'rtsp://user:secret@camera.example/live',
            '',
            {},
            rtsp_transport=transport,
        )
        captured = {}

        def fake_capture(source, api, parameters):
            captured['options'] = os.environ.get(
                'OPENCV_FFMPEG_CAPTURE_OPTIONS', ''
            )
            capture = Mock()
            capture.isOpened.return_value = True
            return capture

        with self.mask_environment(), patch(
            'app.cv2.VideoCapture',
            side_effect=fake_capture,
        ):
            worker._open_rtsp_capture()
        return captured['options']

    def test_selected_udp_uses_only_rtsp_transport_udp(self):
        options = self.options_for('udp')

        self.assertEqual(options.split('|')[0], 'rtsp_transport;udp')
        self.assertNotIn('prefer_tcp', options)
        self.assertNotIn('tcp', options.replace('rtsp_transport;udp', ''))
        self.assertEqual(transport_from_options(options), 'udp')

    def test_selected_tcp_uses_only_rtsp_transport_tcp(self):
        options = self.options_for('tcp')

        self.assertEqual(options.split('|')[0], 'rtsp_transport;tcp')
        self.assertNotIn('prefer_tcp', options)
        self.assertNotIn('udp', options)
        self.assertEqual(transport_from_options(options), 'tcp')

    def test_gstreamer_protocol_option_matches_selected_transport(self):
        self.assertEqual(
            app.CaptureWorker._rtsp_gstreamer_options('udp'), 'protocols=udp'
        )
        self.assertEqual(
            app.CaptureWorker._rtsp_gstreamer_options('tcp'), 'protocols=tcp'
        )

    def assert_single_failure(self, transport, hint, error_text, note=None):
        url = 'rtsp://user:secret@camera.example/live'
        worker = CaptureWorker('rtsp', url, '', {}, rtsp_transport=transport)
        statuses = []
        worker.statusChanged.connect(statuses.append)
        attempts = []

        def fake_capture(source, api, parameters):
            attempts.append(
                transport_from_options(
                    os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS', '')
                )
            )
            worker._stop_event.set()
            raise cv2.error(error_text)

        with self.mask_environment(), patch(
            'app.cv2.VideoCapture',
            side_effect=fake_capture,
        ):
            with self.assertRaises(RuntimeError) as raised:
                worker._open_rtsp_capture()

        message = str(raised.exception)
        self.assertEqual(attempts, [transport])
        self.assertIn(hint, message)
        if note is not None:
            self.assertIn(note, message)
        self.assertIn('Камера: rtsp://camera.*/…', message)          # S7 V3: the camera masked, no path
        self.assertNotIn('secret', message)
        self.assertIn(
            'RTSP · {} · не вдалося підключитися'.format(transport.upper()),
            statuses,
        )

    def test_udp_failure_never_tries_tcp_and_points_at_the_link(self):
        # S7 V3: a refusal is the link / tunnel / address; only a 461 suggests the other transport
        self.assert_single_failure(
            'udp',
            "камера не відповідає на RTSP (UDP) — перевірте зв'язок / тунель / адресу",
            'connection refused',
        )

    def test_tcp_failure_never_tries_udp_and_points_at_the_link(self):
        self.assert_single_failure(
            'tcp',
            "камера не відповідає на RTSP (TCP) — перевірте зв'язок / тунель / адресу",
            'connection refused',
        )

    def test_unsupported_transport_error_adds_camera_support_note(self):
        self.assert_single_failure(
            'udp',
            'Камера не підтримує UDP: використайте TCP',
            'method SETUP failed: 461 (Unsupported Transport)',
            'RTSP 461 Unsupported Transport',
        )

    def test_status_line_reports_the_transport_actually_used(self):
        worker = CaptureWorker(
            'rtsp',
            'rtsp://user:secret@camera.example/live',
            '',
            {},
            rtsp_transport='udp',
        )
        statuses = []
        worker.statusChanged.connect(statuses.append)

        def fake_capture(source, api, parameters):
            capture = Mock()
            capture.isOpened.return_value = True
            return capture

        with self.mask_environment(), patch(
            'app.cv2.VideoCapture',
            side_effect=fake_capture,
        ):
            worker._open_rtsp_capture()

        self.assertEqual(worker._active_rtsp_transport, 'udp')
        self.assertIn('RTSP · UDP · підключено', statuses)
        self.assertNotIn('TCP', ' | '.join(statuses))
        self.assertNotIn('secret', ' | '.join(statuses))

    def test_mask_rtsp_url_hides_username_and_password(self):
        self.assertEqual(
            app.mask_rtsp_url('rtsp://user:secret@camera.example/live'),
            'rtsp://***:***@camera.example/live',
        )
        self.assertEqual(
            app.mask_rtsp_url('rtsp://camera.example/live'),
            'rtsp://camera.example/live',
        )

    def test_number_each_initial_open_even_when_the_first_times_out(self):
        worker = CaptureWorker('rtsp', 'rtsp://camera.example/live', '', {})
        statuses = []
        worker.statusChanged.connect(statuses.append)
        with patch('app.cv2.VideoCapture', side_effect=[OSError('timeout'), Mock()]):
            worker._open_rtsp_capture()
        self.assertEqual(statuses, ['RTSP · TCP · підключаюсь… спроба 1',
                                    'RTSP · TCP · підключаюсь… спроба 2',
                                    'RTSP · TCP · підключено'])

    def test_open_timeout_is_ten_seconds_and_clamped_to_registry_range(self):
        self.assertEqual(app._rtsp_open_timeout_ms({}), 10000)
        self.assertEqual(app._rtsp_open_timeout_ms({'rtsp_open_timeout_s': 'bad'}), 10000)
        self.assertEqual(
            app._rtsp_open_timeout_ms({'rtsp_open_timeout_s': 0.5}),
            1000,
        )
        self.assertEqual(
            app._rtsp_open_timeout_ms({'rtsp_open_timeout_s': 99}),
            30000,
        )


class RtspTimeoutParameterPolicyTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        cls.settings_directory = tempfile.TemporaryDirectory()
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            cls.settings_directory.name,
        )

    @classmethod
    def tearDownClass(cls):
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            '',
        )
        cls.settings_directory.cleanup()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.dict(os.environ, {
            'FRAMEGUARD_SETTINGS_FILE': os.path.join(directory.name, 'fresh.ini')}))
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def test_timeout_control_is_owned_by_ip_camera_input(self):
        field = self.window.findChild(QDoubleSpinBox, 'sourceRtspOpenTimeout')

        self.assertIsInstance(field, QDoubleSpinBox)
        self.assertEqual(field.minimum(), 1.0)
        self.assertEqual(field.maximum(), 30.0)
        self.assertEqual(field.value(), 10.0)
        self.assertIn('Діапазон: 1.0-30.0', field.toolTip())
        self.assertIn('За замовчуванням: 10', field.toolTip())
        self.assertNotIn('rtsp_open_timeout_s', self.window._parameter_controls())

        labels = [label.text() for label in self.window.findChildren(QLabel)]
        self.assertTrue(
            any('NEW' in text and 'таймаут' in text.lower() for text in labels),
            labels,
        )
        headings = [
            label.text()
            for label in self.window.params_panel.findChildren(QLabel)
            if label.objectName() == 'paramSectionHeading'
        ]
        self.assertNotIn('Джерело та захоплення', headings)
        self.assertIsNone(
            self.window.params_panel.findChild(QWidget, 'paramControl:rtsp_open_timeout_s')
        )


    def test_old_default_migrates_once_in_the_window_and_read_only_tools(self):
        from tools.rtsp_check import saved_settings
        key = 'rtsp_open_timeout_s'
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                os.environ, {'FRAMEGUARD_SETTINGS_FILE': os.path.join(folder, 'old.ini')}):
            store = app.open_settings_store()
            store.setValue(key, '5.5')
            self.assertEqual(saved_settings()[key], 5.5)
            store.setValue(key, '5.0')
            self.assertEqual(saved_settings()[key], 10.0)
            self.assertEqual(float(store.value(key)), 5.0)
            window = MainWindow(None, None)
            try:
                self.assertEqual(window.rtsp_open_timeout.value(), 10.0)
                window.rtsp_open_timeout.setValue(5.0)
            finally:
                window.close()
            self.assertEqual(saved_settings()[key], 5.0)
            del store, window


if __name__ == '__main__':
    unittest.main()
