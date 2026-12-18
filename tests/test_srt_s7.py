"""S7 V7: SRT input. Our FFmpeg / PyAV / OpenCV / GStreamer builds have no libsrt, so srt:// goes through a local
MediaMTX gateway (tools/relay/srt_gateway); PyAV opens srt:// directly when its FFmpeg has SRT."""
import os
import socket
import time
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import app
import pyav_capture
from params import PARAM_SPECS
from tests import WatchdogTestCase

ROOT = Path(__file__).resolve().parents[1]
SRT = 'srt://203.0.113.9:8890?streamid=read:front&passphrase=s3cretphrase'


class UrlTest(WatchdogTestCase):
    def test_srt_urls_are_accepted_and_masked(self):
        self.assertTrue(app.is_valid_rtsp_url(SRT))
        self.assertFalse(app.is_valid_rtsp_url('srt://'))
        masked = app.mask_rtsp_text('open failed: ' + SRT)
        self.assertNotIn('s3cretphrase', masked)

    def test_the_latency_goes_into_the_url_once(self):
        url = pyav_capture.srt_url(SRT, 400)
        self.assertIn('latency=400000', url)                   # FFmpeg's srt latency is in microseconds
        self.assertEqual(pyav_capture.srt_url(url, 900).count('latency='), 1)
        self.assertIn('mode=caller', url)

    def test_the_url_text_is_kept_as_typed(self):
        url = 'srt://h:8890?streamid=#!::r=read:cam,m=request&passphrase=ab!cd'
        out = pyav_capture.srt_url(url, 400)
        self.assertTrue(out.startswith(url + '&'))
        self.assertEqual(pyav_capture.srt_url('srt://h:1?latency=400', 900), 'srt://h:1?latency=400000&mode=caller')

    def test_srt_options_have_no_rtsp_ones(self):
        options = pyav_capture.ffmpeg_options('srt')
        self.assertNotIn('rtsp_transport', options)
        self.assertEqual(options['fflags'], 'nobuffer')

    def test_the_setting(self):
        spec = PARAM_SPECS['srt_latency_ms']
        self.assertEqual((spec.default, spec.min, spec.max, spec.unit), (400, 20, 8000, 'мс'))
        self.assertTrue(spec.new and spec.guessed)


class OpenTest(WatchdogTestCase):
    def worker(self, backend):
        values = dict(app.DEFAULT_SETTINGS, capture_backend=backend, srt_latency_ms=500)
        return app.CaptureWorker('rtsp', SRT, '', values, rtsp_transport='tcp')

    def test_pyav_opens_srt_with_its_latency(self):
        seen = {}

        def opener(url, options, *_):
            seen.update(url=url, options=options)
            raise OSError('stop here')
        with patch.object(pyav_capture.PyAvRtspCapture, '_open_av', staticmethod(opener)), \
                self.assertRaises(RuntimeError):
            self.worker('pyav')._open_rtsp_capture(report=False)
        self.assertIn('latency=500000', seen['url'])
        self.assertNotIn('rtsp_transport', seen['options'])

    def test_no_libsrt_points_at_the_gateway(self):
        def opener(*_):
            raise pyav_capture.PyAvOpenError("Protocol not found: 'srt://…'")
        with patch.object(pyav_capture.PyAvRtspCapture, '_open_av', staticmethod(opener)), \
                self.assertRaises(RuntimeError) as caught:
            self.worker('pyav')._open_rtsp_capture(report=False)
        self.assertIn('srt_gateway', str(caught.exception))
        self.assertNotIn('s3cretphrase', str(caught.exception))

    def test_other_backends_refuse_srt_strictly(self):
        for backend in ('ffmpeg', 'gstreamer'):
            with self.subTest(backend=backend), self.assertRaises(RuntimeError) as caught:
                self.worker(backend)._open_rtsp_capture(report=False)
            self.assertIn('SRT', str(caught.exception))
            self.assertIn('PyAV', str(caught.exception))


class UdpProxyTest(WatchdogTestCase):
    def test_datagrams_cross_both_ways_and_loss_drops_them(self):
        from tools.sim.udp_impair_proxy import UdpImpairProxy, parse_args
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(('127.0.0.1', 0))
        server.settimeout(2)
        self.addCleanup(server.close)
        args = parse_args(['--upstream', '127.0.0.1:{}'.format(server.getsockname()[1]), '--listen', '0',
                           '--delay-ms', '20'])
        proxy = UdpImpairProxy(args)
        proxy.start()
        self.addCleanup(proxy.close)
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(2)
        self.addCleanup(client.close)
        sent = time.perf_counter()
        client.sendto(b'hello', ('127.0.0.1', proxy.port))
        data, peer = server.recvfrom(100)
        self.assertEqual(data, b'hello')
        self.assertGreater(time.perf_counter() - sent, 0.015)        # the link's delay
        server.sendto(b'back', peer)
        self.assertEqual(client.recvfrom(100)[0], b'back')

        lossy = UdpImpairProxy(parse_args(['--upstream', '127.0.0.1:{}'.format(server.getsockname()[1]),
                                           '--listen', '0', '--loss', '1']))
        lossy.start()
        self.addCleanup(lossy.close)
        client.sendto(b'lost', ('127.0.0.1', lossy.port))
        server.settimeout(0.3)
        with self.assertRaises(socket.timeout):
            server.recvfrom(100)


class GatewayTest(WatchdogTestCase):
    def test_the_config_pulls_srt_and_serves_rtsp_on_this_pc_only(self):
        from tools.relay.srt_gateway import gateway_config, local_url
        text = gateway_config(SRT, latency_ms=600, rtsp_port=8564, name='robot')
        self.assertIn('source: srt://203.0.113.9:8890?streamid=read:front', text)
        self.assertIn('latency=600', text)
        self.assertNotIn('latency=600000', text)                # MediaMTX takes milliseconds
        self.assertIn('rtspAddress: 127.0.0.1:8564', text)
        self.assertIn('srt: false', text)
        self.assertEqual(local_url(8564, 'robot'), 'rtsp://127.0.0.1:8564/robot')

    def test_an_ffmpeg_style_latency_is_taken_as_microseconds(self):
        """S7 C6: docs/weak_link_setup.md writes latency=400000 (FFmpeg's microseconds); MediaMTX would read 400000 ms
        (measured: 7 s behind). A value of 10000 and above is microseconds and becomes milliseconds; the rest of the
        URL stays as typed."""
        from tools.relay.srt_gateway import gateway_config
        text = gateway_config(SRT + '&latency=400000&x=a%20b', latency_ms=600)
        self.assertIn('source: ' + SRT + '&latency=400&x=a%20b', text)
        self.assertIn('latency=250&', gateway_config(SRT + '&latency=250&x=1'))

    def test_board_files(self):
        board = (ROOT / 'tools' / 'relay' / 'mediamtx_board.yml').read_text(encoding='utf-8')
        self.assertIn('srt: true', board)
        self.assertIn('authInternalUsers', board)           # MediaMTX's default lets anyone read and publish
        self.assertIn('rtspTransport: tcp', board)          # board <-> camera on the board's own LAN: lossless
        script = (ROOT / 'tools' / 'relay' / 'install_board.sh').read_text(encoding='utf-8')
        for arch in ('aarch64', 'armv7l', 'armv6l', 'linux_arm64', 'linux_armv7', 'linux_armv6'):
            self.assertIn(arch, script)
        self.assertIn('systemctl', script)
        self.assertIn('sha256sum', script)
        self.assertIn('install -m 0600', script)
        self.assertTrue(script.startswith('#!/bin/sh') or script.startswith('#!/usr/bin/env bash'))
        self.assertNotIn('\r\n', script)                     # a CRLF script fails on the board


class FormTest(WatchdogTestCase):
    def test_the_srt_latency_row(self):
        import tempfile
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication, QSpinBox
        QApplication.instance() or QApplication([])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = QSettings(str(Path(folder.name) / 's.ini'), QSettings.Format.IniFormat)
        with patch.object(app.MainWindow, '_start_gstreamer_probe'), patch.object(app, 'QSettings',
                                                                                  return_value=store):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        field = window.findChild(QSpinBox, 'sourceSrtLatency')
        self.assertEqual(field.value(), 400)
        self.assertIn('[NEW]', field.toolTip())
        field.setValue(800)
        self.assertEqual(window._settings_snapshot()['srt_latency_ms'], 800)
        from PySide6.QtWidgets import QCheckBox
        gap = window.findChild(QCheckBox, 'sourceRtspGapHold')        # the missing-frame rule, on by default
        self.assertTrue(gap.isChecked())
        self.assertIn('[NEW]', gap.toolTip())
        gap.setChecked(False)
        self.assertFalse(window._settings_snapshot()['rtsp_gap_hold'])


class GuardTest(WatchdogTestCase):
    def test_srt_is_never_reopened_for_lag(self):
        from tests.test_reconnect import LiveRun, ScriptedCapture
        run = LiveRun([ScriptedCapture(slow_after=20), ScriptedCapture()], rtsp_latency_guard_ms=200)
        run.worker._active_rtsp_transport = 'srt'
        original = run.worker._open_rtsp_capture

        def keep_srt(*a, **k):
            capture = original(*a, **k)
            run.worker._active_rtsp_transport = 'srt'
            return capture
        run.worker._open_rtsp_capture = keep_srt
        with run:
            self.assertTrue(run.wait_for(lambda: run.worker.take_metrics().get('stream_lag_ms', 0) > 400, 5))
            self.assertFalse(run.wait_for(lambda: len(run.open_times) > 1, 1.5))

    def test_status_says_srt(self):
        self.assertTrue(app.rtsp_status('srt', 'підключено').startswith('SRT · '))
