"""FFmpeg RTSP options reach OpenCV in its own format and carry the GUI transport."""

import os
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

import app
from app import CaptureWorker


def opencv_pairs(options):
    """Parse like OpenCV's cap_ffmpeg_impl: av_dict_parse_string(options, ";", "|")."""
    pairs = {}
    for item in options.split('|'):
        key, separator, value = item.partition(';')
        if not separator:
            raise AssertionError('not a key;value pair: {!r}'.format(item))
        pairs[key] = value
    return pairs


def options_for(transport, settings=None):
    worker = CaptureWorker('rtsp', 'rtsp://user:secret@camera.example/live', '', settings or {},
                           rtsp_transport=transport)
    captured = {}

    def fake_capture(source, api, parameters):
        captured['options'] = os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS', '')
        captured['parameters'] = parameters
        capture = Mock()
        capture.isOpened.return_value = True
        return capture

    with patch.dict(os.environ, {}), patch('app.cv2.VideoCapture', side_effect=fake_capture):
        worker._open_rtsp_capture()
    return opencv_pairs(captured['options']), captured['parameters']


class FfmpegOptionFormatTests(WatchdogTestCase):
    def test_options_use_the_opencv_key_value_format_with_the_selected_transport(self):
        for transport in ('tcp', 'udp'):
            with self.subTest(transport=transport):
                pairs, _ = options_for(transport)
                self.assertEqual(pairs['rtsp_transport'], transport)

    def test_removed_and_deprecated_options_are_gone(self):
        pairs, _ = options_for('tcp')
        self.assertNotIn('stimeout', pairs)
        self.assertNotIn('skip_initial_bytes', pairs)
        self.assertNotIn('skip_initial_bytes', pairs.get('fflags', ''))
        self.assertNotIn('fastseek', pairs.get('fflags', ''))
        self.assertNotIn('flush_packets', pairs.get('fflags', ''))

    def test_low_delay_and_corrupt_frame_options_are_set(self):
        pairs, _ = options_for('udp')
        self.assertEqual(set(pairs['fflags'].split('+')), {'nobuffer', 'discardcorrupt'})
        self.assertEqual(pairs['flags'], 'low_delay')

    def test_socket_timeout_covers_the_open_and_the_read_timeout_the_stall(self):
        # P1.8: FFmpeg's RTSP socket timeout is also the TCP connect timeout (a lost SYN
        # costs ~3 s); the stall is caught by OpenCV's read timeout
        pairs, parameters = options_for('tcp', {'rtsp_stall_timeout_ms': 1500, 'rtsp_open_timeout_s': 5.0})
        self.assertEqual(int(pairs['timeout']), 5000 * 1000)
        self.assertEqual(int(pairs['rw_timeout']), 5000 * 1000)
        read_timeout = dict(zip(parameters[::2], parameters[1::2])).get(app.cv2.CAP_PROP_READ_TIMEOUT_MSEC)
        self.assertEqual(read_timeout, 1500)

    def test_option_name_check_warns_once_for_an_unsupported_name(self):
        app._FFMPEG_OPTION_WARNINGS.clear()
        with self.assertLogs('app', 'WARNING') as logs:
            app.supported_ffmpeg_options({'timeout': '1', 'no_such_option': '2'}, avformat_major=63)
            app.supported_ffmpeg_options({'timeout': '1', 'no_such_option': '2'}, avformat_major=63)
        self.assertEqual(len([line for line in logs.output if 'no_such_option' in line]), 1)

    def test_old_libavformat_gets_the_socket_timeout_as_stimeout(self):
        kept = app.supported_ffmpeg_options({'timeout': '2000000', 'rtsp_transport': 'tcp'}, avformat_major=58)
        self.assertEqual(kept, {'stimeout': '2000000', 'rtsp_transport': 'tcp'})
