"""P1.8: RTSP on a real camera/relay: secrets in URLs, timeouts, SETUP URLs, error hints, keyframe gate."""

import importlib.util
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import app
from tests import WatchdogTestCase

TOKEN = 'fake0token0for0tests0only0000000000000000000000000000000000000000'   # never a real one
TOKEN_URL = 'rtsp://relay.example/live/traffic?token={}'.format(TOKEN)
CRED_URL = 'rtsp://cam:p%40ss%23w%26rd%21@camera.example/live'
HAS_GST = importlib.util.find_spec('gi') is not None


class SecretMaskingTests(WatchdogTestCase):
    def test_a_token_in_the_query_is_masked(self):
        masked = app.mask_rtsp_url(TOKEN_URL + '&channel=1')
        self.assertNotIn(TOKEN, masked)
        self.assertEqual(masked, 'rtsp://relay.example/live/traffic?token=***&channel=1')

    def test_user_and_password_with_special_characters_are_masked(self):
        masked = app.mask_rtsp_url(CRED_URL)
        self.assertNotIn('p%40ss', masked)
        self.assertNotIn('cam:', masked)

    def test_urls_inside_free_text_are_masked(self):
        text = 'Could not connect to {} (timeout); setup {}/trackID=0'.format(CRED_URL, TOKEN_URL)
        masked = app.mask_rtsp_text(text)
        self.assertNotIn(TOKEN, masked)
        self.assertNotIn('p%40ss', masked)
        self.assertIn('Could not connect to', masked)

    def test_a_token_with_slashes_is_masked_to_the_end(self):
        masked = app.mask_rtsp_url('rtsp://h/x?token=ab/cd+ef%2F==&channel=1')
        self.assertNotIn('cd+ef', masked)
        self.assertIn('channel=1', masked)

    def test_other_token_names_and_separators_are_masked(self):
        for url in ('rtsp://h/x?session_token=SECRET', 'rtsp://h/x?jwt=SECRET', 'rtsp://h/x;token=SECRET',
                    'rtsp://h/x?Access-Token=SECRET'):
            with self.subTest(url=url):
                self.assertNotIn('SECRET', app.mask_rtsp_url(url))

    def test_a_password_with_brackets_is_masked_inside_text(self):
        masked = app.mask_rtsp_text('failed (rtsp://u:pa)ss@h/x?token=SECRET)')
        self.assertNotIn('SECRET', masked)
        self.assertNotIn('pa)ss', masked)


class FfmpegTimeoutTests(WatchdogTestCase):
    def test_the_socket_timeout_covers_the_open_not_the_stall(self):
        # FFmpeg's RTSP 'timeout' is also the TCP connect timeout: one lost SYN costs ~3 s on Windows
        options = app.CaptureWorker._rtsp_capture_options('tcp', stall_timeout_ms=2000, open_timeout_ms=5000)
        self.assertIn('timeout;5000000', options.split('|'))

    def test_open_passes_the_open_timeout_and_keeps_the_stall_as_read_timeout(self):
        seen = {}

        def capture(url, backend, parameters):
            seen['options'] = os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS', '')
            seen['parameters'] = list(parameters)

            class Closed:
                def isOpened(self):
                    return False

                def release(self):
                    pass
            return Closed()
        worker = app.CaptureWorker('rtsp', TOKEN_URL, None,
                                   dict(app.DEFAULT_SETTINGS, rtsp_open_timeout_s=6.0, rtsp_stall_timeout_ms=2000))
        with patch('app.cv2.VideoCapture', side_effect=capture):
            worker._open_rtsp_once('tcp', 6000)
        self.assertIn('timeout;6000000', seen['options'].split('|'))
        parameters = dict(zip(seen['parameters'][::2], seen['parameters'][1::2]))
        self.assertEqual(parameters[app.cv2.CAP_PROP_READ_TIMEOUT_MSEC], 2000)


class ErrorHintTests(WatchdogTestCase):
    def test_401_means_login_password_or_token_not_the_transport(self):
        for transport, text in (('tcp', 'Could not write to resource. (Error (401): Unauthorized)'),
                                ('udp', 'Unauthorized (Unauthorized (401))'),
                                ('tcp', 'method DESCRIBE failed: 401 Unauthorized')):
            with self.subTest(text=text):
                message = app.rtsp_connection_error(transport, text, TOKEN_URL)
                self.assertIn('401', message)
                self.assertIn('логін', message)
                self.assertNotIn('Спробуйте UDP', message)
                self.assertNotIn(TOKEN, message)

    def test_status_codes_are_not_found_inside_numbers(self):
        for text in ('Could not connect. (../gst/rtsp/gstrtspsrc.c(6401): gst_rtspsrc_open)',
                     'connection to 10.0.0.46:4610 failed', 'read 14612 bytes from /cam401'):
            with self.subTest(text=text):
                message = app.rtsp_connection_error('udp', text, '')
                self.assertNotIn('RTSP 401', message)
                self.assertNotIn('RTSP 461', message)
                self.assertIn('Не вдалося підключитися по UDP', message)

    def test_461_on_udp_says_use_tcp(self):
        for text in ('method SETUP failed: 461 (Unsupported Transport)',
                     'No supported stream was found. You might need to allow more transport protocols'):
            with self.subTest(text=text):
                message = app.rtsp_connection_error('udp', text, TOKEN_URL)
                self.assertIn('не підтримує UDP', message)
                self.assertIn('TCP', message)

    def test_no_udp_packets_points_at_the_firewall_and_names_python(self):
        text = ('Could not receive any UDP packets for 2.0000 seconds, maybe your firewall is blocking it. '
                'No other protocols to try.')
        message = app.rtsp_connection_error('udp', text, TOKEN_URL)
        self.assertIn('брандмауер', message)
        self.assertIn(os.path.basename(app.sys.executable), message)

    def test_an_open_timeout_mentions_the_camera_gop(self):
        message = app.rtsp_connection_error('tcp', 'no frame within 5000 ms', TOKEN_URL)
        self.assertIn('5000 мс', message)
        self.assertIn('GOP', message)

    def test_the_original_error_text_is_shown_masked(self):
        text = 'Could not connect to server. ({})'.format(TOKEN_URL)
        message = app.rtsp_connection_error('tcp', text, TOKEN_URL)
        self.assertIn('Could not connect to server.', message)
        self.assertNotIn(TOKEN, message)

    def test_ffmpeg_failure_is_explained_by_an_ffprobe_run(self):
        # OpenCV never passes the RTSP status: the same FFmpeg tells it through ffprobe
        completed = subprocess.CompletedProcess(
            [], 1, stdout='', stderr='[rtsp @ 0x1] method SETUP failed: 461 (Unsupported Transport)\n'
                                     '{}: Error number -135 occurred\n'.format(TOKEN_URL))
        with patch.object(app, '_ffprobe_path', return_value='ffprobe.exe'), \
                patch('app.subprocess.run', return_value=completed) as run:
            text = app.ffmpeg_rtsp_failure_text(TOKEN_URL, 'udp', 5.0)
        self.assertIn('461', text)
        self.assertNotIn(TOKEN, text)
        command = run.call_args.args[0]
        self.assertIn('-rtsp_transport', command)
        self.assertIn('udp', command)
        # ffprobe prints UTF-8 whatever the Windows codepage: a stray byte must not raise
        self.assertEqual((run.call_args.kwargs['encoding'], run.call_args.kwargs['errors']), ('utf-8', 'replace'))

    def test_a_user_open_with_ffmpeg_reports_the_ffprobe_reason(self):
        worker = app.CaptureWorker('rtsp', TOKEN_URL, None, dict(app.DEFAULT_SETTINGS, capture_backend='ffmpeg'),
                                   rtsp_transport='udp')
        with patch.object(worker, '_open_rtsp_once', return_value=None), \
                patch.object(app, 'ffmpeg_rtsp_failure_text',
                             return_value='method SETUP failed: 461 (Unsupported Transport)') as diagnose:
            with self.assertRaises(RuntimeError) as raised:
                worker._open_rtsp_capture()
        diagnose.assert_called_once()
        self.assertIn('не підтримує UDP', str(raised.exception))

    def test_a_background_reopen_does_not_run_ffprobe(self):
        worker = app.CaptureWorker('rtsp', TOKEN_URL, None, dict(app.DEFAULT_SETTINGS), rtsp_transport='tcp')
        with patch.object(worker, '_open_rtsp_once', return_value=None), \
                patch.object(app, 'ffmpeg_rtsp_failure_text') as diagnose:
            with self.assertRaises(RuntimeError):
                worker._open_rtsp_capture(report=False)
        diagnose.assert_not_called()


@unittest.skipUnless(HAS_GST, 'needs GStreamer (PyGObject)')
class GstSetupUrlTests(WatchdogTestCase):
    SDP = ('v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=No Name\r\nt=0 0\r\n'
           'm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=0\r\n'
           'm=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/44100/2\r\na=control:trackID=1\r\n')

    def test_control_urls_keep_the_query_like_ffmpeg(self):
        import gst_capture
        self.assertEqual(gst_capture.setup_control_url(TOKEN_URL, 'trackID=0'), TOKEN_URL + '/trackID=0')
        self.assertIsNone(gst_capture.setup_control_url('rtsp://cam/live', 'trackID=0'))   # rtspsrc is right
        self.assertIsNone(gst_capture.setup_control_url(TOKEN_URL, 'rtsp://other/abs'))     # absolute stays

    def test_the_sdp_controls_are_rewritten_before_setup(self):
        import gst_capture
        import gst_support
        gst_support.gstreamer_status()
        from gi.repository import GstSdp
        ok, sdp = GstSdp.SDPMessage.new_from_text(self.SDP)
        self.assertEqual(ok, GstSdp.SDPResult.OK)
        gst_capture.rewrite_sdp_controls(sdp, TOKEN_URL)
        controls = [sdp.get_media(i).get_attribute_val('control') for i in range(sdp.medias_len())]
        self.assertEqual(controls, [TOKEN_URL + '/trackID=0', TOKEN_URL + '/trackID=1'])


@unittest.skipUnless(HAS_GST, 'needs GStreamer (PyGObject)')
class KeyframeGateTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        import gst_support
        gst_support.gstreamer_status()
        self.Gst = gst_support.gst()

    def _buffer(self, delta):
        buffer = self.Gst.Buffer.new()
        if delta:
            buffer.set_flags(self.Gst.BufferFlags.DELTA_UNIT)
        return buffer

    def test_delta_units_before_the_first_keyframe_are_dropped(self):
        from gst_capture import KeyframeGate
        gate = KeyframeGate(self.Gst)
        self.assertEqual([gate.accept(self._buffer(d)) for d in (True, True, False, True, True)],
                         [False, False, True, True, True])
        self.assertEqual(gate.dropped, 2)

    def test_a_flush_rearms_the_gate(self):
        from gst_capture import KeyframeGate
        gate = KeyframeGate(self.Gst)
        gate.accept(self._buffer(False))
        gate.on_event(self.Gst.Event.new_flush_stop(True))
        self.assertFalse(gate.accept(self._buffer(True)))
        self.assertTrue(gate.accept(self._buffer(False)))

    def test_the_gate_sits_on_the_parser_output(self):
        import gst_capture
        capture = gst_capture.GstRtspCapture.__new__(gst_capture.GstRtspCapture)
        capture._Gst = self.Gst
        capture._gates = []
        capture._link = Mock()                   # S15 V2: it counts the bytes that pass the gate
        parse = self.Gst.ElementFactory.make('h264parse', None)
        capture._gate_keyframes(parse)
        self.assertEqual(len(capture._gates), 1)
        self.assertIsNotNone(capture._gates[0].probe_id)
        # SPS/PPS go with every keyframe, so the first one after the gate decodes
        self.assertEqual(parse.get_property('config-interval'), -1)

    def test_a_buffer_list_before_the_first_keyframe_is_dropped(self):
        from gst_capture import KeyframeGate
        gate = KeyframeGate(self.Gst)
        delta_list = self.Gst.BufferList.new()
        delta_list.insert(-1, self._buffer(True))
        self.assertFalse(gate.accept_list(delta_list))
        key_list = self.Gst.BufferList.new()
        key_list.insert(-1, self._buffer(False))
        key_list.insert(-1, self._buffer(True))
        self.assertTrue(gate.accept_list(key_list))
        self.assertTrue(gate.accept(self._buffer(True)))


MEDIAMTX = os.path.join('datasets', 'tools', 'mediamtx', 'mediamtx.exe')

_FRESH_PROCESS_OPEN = r'''
import sys, tempfile
from pathlib import Path
import mkl_compat  # noqa
from tools import latency_bench as bench
import gst_capture
with tempfile.TemporaryDirectory() as folder, bench.Server(1.0, Path(folder)):
    url = 'rtsp://127.0.0.1:{}/{}?token=abc123'.format(bench.SERVER_PORT, bench.STREAM_PATH)
    capture = gst_capture.GstRtspCapture(url, transport='tcp', decoder='software')
    print('FRAMES', sum(1 for _ in range(10) if capture.grab() and capture.retrieve()[0]))
    print('GATED', capture.pre_keyframe_dropped >= 0)
    capture.release()
'''


@unittest.skipUnless(HAS_GST and os.path.isfile(MEDIAMTX), 'needs GStreamer and mediamtx')
class GstQueryUrlStreamTests(WatchdogTestCase):
    def test_a_url_with_a_query_opens_in_a_fresh_process(self):
        # fresh process: the SDP rewrite must not depend on GstSdp being imported elsewhere first
        import sys
        completed = subprocess.run([sys.executable, '-c', _FRESH_PROCESS_OPEN], capture_output=True, text=True,
                                   timeout=60, env=dict(os.environ, PYTHONPATH=os.getcwd()))
        self.assertIn('FRAMES 10', completed.stdout, completed.stderr[-2000:])


class OpenRetryTests(WatchdogTestCase):
    """A relay ignores ~1 in 10 TCP connects for >10 s; the next connect works in ~2 s (measured)."""

    def _worker(self, backend='ffmpeg'):
        return app.CaptureWorker('rtsp', TOKEN_URL, None, dict(app.DEFAULT_SETTINGS, capture_backend=backend),
                                 rtsp_transport='tcp')

    def test_a_user_open_retries_once_on_the_same_transport(self):
        worker = self._worker()
        opened = object()
        with patch.object(worker, '_open_rtsp_once', side_effect=[None, opened]) as open_once, \
                patch.object(app, 'ffmpeg_rtsp_failure_text') as diagnose:
            self.assertIs(worker._open_rtsp_capture(), opened)
        self.assertEqual([c.args[0] for c in open_once.call_args_list], ['tcp', 'tcp'])
        diagnose.assert_not_called()

    def test_a_definite_refusal_is_not_retried(self):
        from gst_capture import GstreamerOpenError
        worker = self._worker('gstreamer')
        with patch.object(app, 'GstRtspCapture', side_effect=GstreamerOpenError('Unauthorized (401)')) as make:
            with self.assertRaises(RuntimeError):
                worker._open_rtsp_capture()
        self.assertEqual(make.call_count, 1)

    def test_a_gstreamer_connect_timeout_is_retried(self):
        from gst_capture import GstreamerOpenError
        worker = self._worker('gstreamer')
        opened = object()
        with patch.object(app, 'GstRtspCapture',
                          side_effect=[GstreamerOpenError('Could not connect to server. (Timeout)'), opened]) as make:
            self.assertIs(worker._open_rtsp_capture(), opened)
        self.assertEqual(make.call_count, 2)

    def test_when_ffprobe_opens_the_stream_the_hint_says_the_link_is_unstable(self):
        completed = subprocess.CompletedProcess([], 0, stdout='h264\naac\n', stderr='')
        with patch.object(app, '_ffprobe_path', return_value='ffprobe.exe'), \
                patch('app.subprocess.run', return_value=completed):
            text = app.ffmpeg_rtsp_failure_text(TOKEN_URL, 'tcp', 5.0)
        message = app.rtsp_connection_error('tcp', text, TOKEN_URL)
        self.assertIn('нестабільн', message)
        self.assertNotIn('Спробуйте UDP', message)
