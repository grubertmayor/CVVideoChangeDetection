"""P2.3: tools/rtsp_check opens RTSP with the app's own code; no URL or token in the repo."""

import os
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtCore import QCoreApplication

import app
from tests import WatchdogTestCase

URL = 'rtsp://user:secretpass@camera.example:554/live?token=ABCDEF0123456789SECRET'
ROOT = Path(__file__).resolve().parent.parent


class FakeCapture:
    def __init__(self, count=6, shape=(72, 96, 3), error=None):
        self.count, self.shape, self.n, self.error = count, shape, 0, error
        self.released = False

    # grab/retrieve only, like GstRtspCapture (it has no read())
    def grab(self):
        if self.error is not None and self.n == 2:
            raise self.error
        if self.n >= self.count:
            return False
        self.n += 1
        return True

    def retrieve(self):
        return True, np.random.default_rng(self.n).integers(0, 256, self.shape, dtype=np.uint8)

    def get(self, prop):
        if prop == cv2.CAP_PROP_POS_MSEC:
            return 1000.0 + self.n * 66.7
        if prop == cv2.CAP_PROP_FPS:
            return 15.0
        return 0.0

    def release(self):
        self.released = True


class RtspCheckTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QCoreApplication.instance() or QCoreApplication([])

    def run_check(self, opener, **kwargs):
        from tools import rtsp_check
        lines, seen = [], {}

        def open_capture(worker, report=True):
            seen.update(transport=worker.rtsp_transport, backend=worker._settings_snapshot()['capture_backend'],
                        report=report)
            return opener(worker)
        with patch.object(app.CaptureWorker, '_open_rtsp_capture', open_capture):
            code, report = rtsp_check.check(URL, out=lines.append, **kwargs)
        return code, report, lines, seen

    def test_frames_are_counted_through_the_app_open_code_and_output_is_masked(self):
        capture = FakeCapture()
        code, report, lines, seen = self.run_check(lambda worker: capture, transport='udp',
                                                   backend='gstreamer', seconds=5)
        self.assertEqual(code, 0)
        self.assertEqual(seen, {'transport': 'udp', 'backend': 'gstreamer', 'report': True})
        self.assertEqual(report['frames'], 6)
        self.assertEqual(report['resolution'], '96x72')
        self.assertEqual(report['stream_fps'], 15.0)
        self.assertIn('first_frame_s', report)
        self.assertTrue(report['ended_early'])                      # 6 frames came, 5 s were asked for
        self.assertLess(report['watched_s'], 5)
        self.assertIn('corrupted', report)
        self.assertTrue(capture.released)
        joined = '\n'.join(lines)
        for secret in ('secretpass', 'ABCDEF0123456789SECRET'):
            self.assertNotIn(secret, joined)
        self.assertIn('camera.example', joined)
        self.assertIn('latency', joined)

    def test_a_failed_open_prints_the_app_hint_masked(self):
        def refuse(worker):
            raise RuntimeError(app.rtsp_connection_error('tcp', '401 Unauthorized', URL))
        code, report, lines, _seen = self.run_check(refuse)
        self.assertEqual(code, 2)
        joined = '\n'.join(lines)
        self.assertIn('401', joined)
        self.assertNotIn('secretpass', joined)
        self.assertNotIn('ABCDEF0123456789SECRET', joined)

    def test_a_read_error_is_reported_masked_with_its_own_exit_code(self):
        capture = FakeCapture(error=cv2.error('decoder broke on ' + URL))
        code, report, lines, _seen = self.run_check(lambda worker: capture, seconds=5)
        self.assertEqual(code, 4)
        self.assertEqual(report['frames'], 2)
        self.assertTrue(capture.released)
        joined = ' | '.join(lines)
        self.assertIn('STREAM ERROR', joined)
        self.assertNotIn('secretpass', joined)

    def test_non_positive_seconds_are_rejected(self):
        from tools import rtsp_check
        with self.assertRaises(SystemExit):
            rtsp_check.build_parser().parse_args([URL, '--seconds', '0'])

    def test_the_url_comes_from_the_argument_or_the_environment(self):
        from tools import rtsp_check
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(rtsp_check.ENV_URL, None)
            self.assertEqual(rtsp_check.main([]), 3)
        with patch.dict(os.environ, {rtsp_check.ENV_URL: URL}), \
                patch.object(rtsp_check, 'check', return_value=(0, {})) as check:
            self.assertEqual(rtsp_check.main(['--transport', 'udp', '--seconds', '2']), 0)
        self.assertEqual(check.call_args.args[:4], (URL, 'udp', 'ffmpeg', 2.0))


class NoSecretsInRepoTests(WatchdogTestCase):
    def test_no_tracked_file_carries_a_stream_token(self):
        listed = subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True, text=True, check=True)
        offenders = []
        for name in listed.stdout.splitlines():
            path = ROOT / name
            if path.suffix.lower() not in ('.py', '.bat', '.sh', '.toml', '.md', '.json', '.txt', '.ps1') \
                    or name.startswith('bgslibrary') or not path.is_file():
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
            if re.search(r'token=[A-Za-z0-9_\-]{16,}', text) and name != 'tests/test_rtsp_check.py':
                offenders.append(name)
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    import unittest
    unittest.main()
