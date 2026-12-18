"""S7 V3: what a failed RTSP open says, and when the app reopens a running stream.

- connect timeout / refused (-138, 10060, 10061, 'timed out') -> «камера не відповідає на RTSP (TCP) — перевірте
  зв'язок / тунель / адресу»; never «спробуйте інший транспорт» (only a 461 says that);
- 401 -> login / password / token; 404 -> the path;
- the camera's address, port, credentials and path tokens never appear; the camera is named;
- on UDP a stream «behind» is never reopened (only silence or a dead session reopens it).
"""
import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

import app
from tests import WatchdogTestCase
from tests.test_reconnect import LiveRun, ScriptedCapture

URL = 'rtsp://admin:pa55word@203.0.113.77:8554/Streaming/Channels/101?token=abcdef123456'
NOT_RESPONDING = "камера не відповідає на RTSP ({}) — перевірте зв'язок / тунель / адресу"


class ErrorMappingTest(WatchdogTestCase):
    def test_connect_timeouts_and_refusals_point_at_the_link_not_the_transport(self):
        for transport, text in (
                ('tcp', '[Errno 10060] Connection timed out'),
                ('tcp', 'Connection to tcp://203.0.113.77:8554?timeout=5000000 failed: Error number -138 occurred'),
                ('tcp', '[Errno 10061] Connection refused'),
                ('udp', 'connection refused'),
                ('tcp', 'Operation timed out')):
            with self.subTest(text=text):
                message = app.rtsp_connection_error(transport, text, URL, name='передня')
                self.assertIn(NOT_RESPONDING.format(transport.upper()), message)
                self.assertNotIn('Спробуйте', message)
                self.assertNotIn('спробуйте', message)

    def test_401_and_404(self):
        message = app.rtsp_connection_error('tcp', 'method DESCRIBE failed: 401 Unauthorized', URL)
        self.assertIn('логін', message)
        message = app.rtsp_connection_error('tcp', 'method DESCRIBE failed: 404 Not Found', URL)
        self.assertIn('RTSP 404', message)
        self.assertIn('шлях', message)
        self.assertNotIn('пробуйте', message)

    def test_only_461_suggests_the_other_transport(self):
        message = app.rtsp_connection_error('udp', 'method SETUP failed: 461 (Unsupported Transport)', URL)
        self.assertIn('використайте TCP', message)

    def test_an_unknown_failure_does_not_suggest_the_other_transport(self):
        message = app.rtsp_connection_error('tcp', 'something odd', URL)
        self.assertIn('Не вдалося підключитися по TCP', message)
        self.assertNotIn('Спробуйте UDP', message)

    def test_address_port_credentials_and_path_token_are_masked_and_the_camera_named(self):
        text = 'Connection to tcp://203.0.113.77:8554 failed ({})'.format(URL)
        message = app.rtsp_connection_error('tcp', text, URL, name='передня')
        for secret in ('203.0.113.77', '8554', 'admin', 'pa55word', 'abcdef123456', 'Channels/101'):
            self.assertNotIn(secret, message)
        self.assertIn('«передня»', message)
        unnamed = app.rtsp_connection_error('tcp', text, URL)
        self.assertIn('203.0.*.*', unnamed)
        self.assertNotIn('pa55word', unnamed)
        self.assertNotIn('abcdef123456', unnamed)


class UdpBehindTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_udp_behind_is_not_reopened(self):
        """The same capture that test_reconnect reopens on TCP (stream time stops after frame 20)."""
        values = dict(rtsp_latency_guard_ms=200)
        run = LiveRun([ScriptedCapture(slow_after=20)], **values)
        run.worker.rtsp_transport = 'udp'
        with run:
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('stream_lag_ms', 0) > 600, 5))
            self.assertFalse(run.wait_for(lambda: len(run.open_times) > 1, 1.5))


class LogMaskTest(WatchdogTestCase):
    def test_open_failure_log_masks_the_camera(self):
        from unittest.mock import patch
        worker = app.CaptureWorker('rtsp', URL, '', {'capture_backend': 'ffmpeg'}, rtsp_transport='tcp')
        worker.camera_name = 'передня'
        with app._last_logged_lock:
            app._last_logged.clear()          # the open-failure log is rate-limited across the whole suite
        with patch.object(worker, '_open_rtsp_once',
                          side_effect=OSError('Connection to tcp://203.0.113.77:8554 failed: timed out')), \
                patch.object(app, 'ffmpeg_rtsp_failure_text', return_value=''), \
                self.assertLogs('app', 'WARNING') as logged:
            with self.assertRaises(RuntimeError) as raised:
                worker._open_rtsp_capture()
        joined = ' | '.join(logged.output) + str(raised.exception)
        for secret in ('203.0.113.77', '8554', 'pa55word', 'abcdef123456'):
            self.assertNotIn(secret, joined)
        self.assertIn('«передня»', joined)


class ModelKeptTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_reopen_keeps_the_background_model(self):
        """The detector is created once: a reopen does not throw its background model away."""
        from unittest.mock import patch
        made = []
        original = app.CaptureWorker._create_processor

        def counting(worker, settings):
            made.append(1)
            return original(worker, settings)
        with patch.object(app.CaptureWorker, '_create_processor', counting):
            with LiveRun([ScriptedCapture(frames=15, stall_s=0.5), ScriptedCapture()]) as run:
                self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('reconnects', 0) == 1, 8))
                time.sleep(0.5)
        self.assertEqual(len(made), 1)


class ReviewFixesTest(WatchdogTestCase):
    def test_a_bad_port_still_gives_the_hint(self):
        bad = 'rtsp://admin:pa55word@203.0.113.77:70000/live'
        message = app.rtsp_connection_error('tcp', 'Connection to tcp://203.0.113.77:70000 timed out', bad)
        self.assertIn('камера не відповідає', message)
        self.assertNotIn('pa55word', message)
        self.assertNotIn('203.0.113.77', message)

    def test_not_found_without_404_is_not_the_path(self):
        for text in ('Protocol not found', 'Host not found', 'Decoder not found'):
            with self.subTest(text=text):
                self.assertNotIn('RTSP 404', app.rtsp_connection_error('tcp', text, URL))
