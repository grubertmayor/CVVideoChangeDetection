import unittest
import os
from unittest.mock import Mock, patch

import cv2

import app
from app import CaptureWorker, EventScreenshotCapture, is_valid_rtsp_url


# app.py installs this low-latency default at import time with setdefault().
EXPECTED_DEFAULT_CAPTURE_OPTIONS = (
    'rtsp_transport=tcp;fflags=nobuffer+discardcorrupt+fastseek;'
    'flags=low_delay;max_delay=500000;probesize=32768;analyzeduration=0;'
    'buffer_size=65536;threads=0'
)


class RtspUrlTests(unittest.TestCase):
    def test_defaults_to_tcp_transport(self):
        self.assertEqual(
            os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS'),
            EXPECTED_DEFAULT_CAPTURE_OPTIONS,
        )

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
            expected_parameters.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000))
        if hasattr(cv2, 'CAP_PROP_READ_TIMEOUT_MSEC'):
            expected_parameters.extend((cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000))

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

        self.assertIsInstance(worker._screenshot_capture, EventScreenshotCapture)
        self.assertIs(worker._screenshot_capture.writer, screenshot_writer)


class RtspTransportFallbackTests(unittest.TestCase):
    def mask_environment(self):
        return patch.dict(
            os.environ,
            {'OPENCV_FFMPEG_CAPTURE_OPTIONS': EXPECTED_DEFAULT_CAPTURE_OPTIONS},
        )

    def test_first_transport_failure_falls_back_to_udp_and_reports_it(self):
        url = 'rtsp://user:secret@camera.example/live'
        worker = CaptureWorker('rtsp', url, '', {'rtsp_open_timeout_s': 7.5})
        statuses = []
        worker.statusChanged.connect(statuses.append)
        attempts = []

        def fake_capture(source, api, parameters):
            options = os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS', '')
            transport = 'udp' if 'rtsp_transport=udp' in options else 'tcp'
            attempts.append((transport, parameters))
            if transport == 'tcp':
                raise cv2.error('method SETUP failed: 461 (Unsupported Transport)')
            capture = Mock()
            capture.isOpened.return_value = True
            return capture

        with self.mask_environment(), patch(
            'app.cv2.VideoCapture',
            side_effect=fake_capture,
        ):
            capture = worker._open_rtsp_capture()

        self.assertIsNotNone(capture)
        self.assertEqual([transport for transport, _ in attempts], ['tcp', 'udp'])
        if hasattr(cv2, 'CAP_PROP_OPEN_TIMEOUT_MSEC'):
            parameters = attempts[0][1]
            index = parameters.index(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC)
            self.assertEqual(parameters[index + 1], 7500)
        self.assertTrue(any('UDP' in status for status in statuses), statuses)
        self.assertEqual(worker.rtsp_transport_cache[url], 'udp')
        self.assertEqual(worker._active_rtsp_transport, 'udp')

    def test_working_transport_is_remembered_for_the_url(self):
        url = 'rtsp://camera.example/live'
        cache = {url: 'udp'}
        worker = CaptureWorker(
            'rtsp',
            url,
            '',
            {},
            rtsp_transport_cache=cache,
        )
        attempts = []

        def fake_capture(source, api, parameters):
            options = os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS', '')
            attempts.append('udp' if 'rtsp_transport=udp' in options else 'tcp')
            capture = Mock()
            capture.isOpened.return_value = True
            return capture

        with self.mask_environment(), patch(
            'app.cv2.VideoCapture',
            side_effect=fake_capture,
        ):
            worker._open_rtsp_capture()

        self.assertEqual(attempts, ['udp'])

    def test_failed_transports_raise_clear_error_with_masked_url(self):
        url = 'rtsp://user:secret@camera.example/live'
        worker = CaptureWorker('rtsp', url, '', {})
        attempts = []

        def fake_capture(source, api, parameters):
            attempts.append(source)
            capture = Mock()
            capture.isOpened.return_value = False
            if len(attempts) == 2:
                worker._stop_event.set()
            return capture

        with self.mask_environment(), patch(
            'app.cv2.VideoCapture',
            side_effect=fake_capture,
        ):
            with self.assertRaises(RuntimeError) as raised:
                worker._open_rtsp_capture()

        message = str(raised.exception)
        self.assertIn('Could not open RTSP stream', message)
        self.assertIn('TCP or UDP', message)
        self.assertIn(app.mask_rtsp_url(url), message)
        self.assertNotIn('secret', message)

    def test_open_timeout_is_five_seconds_and_clamped_to_registry_range(self):
        self.assertEqual(app._rtsp_open_timeout_ms({}), 5000)
        self.assertEqual(
            app._rtsp_open_timeout_ms({'rtsp_open_timeout_s': 0.5}),
            1000,
        )
        self.assertEqual(
            app._rtsp_open_timeout_ms({'rtsp_open_timeout_s': 99}),
            30000,
        )

    def test_mask_rtsp_url_hides_username_and_password(self):
        self.assertEqual(
            app.mask_rtsp_url('rtsp://user:secret@camera.example/live'),
            'rtsp://***:***@camera.example/live',
        )
        self.assertEqual(
            app.mask_rtsp_url('rtsp://camera.example/live'),
            'rtsp://camera.example/live',
        )


if __name__ == '__main__':
    unittest.main()
