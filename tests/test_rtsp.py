import unittest
import os
from unittest.mock import Mock, patch

import cv2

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
            expected_parameters.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 15000))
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


if __name__ == '__main__':
    unittest.main()
