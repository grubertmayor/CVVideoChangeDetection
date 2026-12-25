"""S15 V1-V3: a stopped check is no dead camera, the analysis is no part of the verdict, no smeared frames."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from tests import WatchdogTestCase
from tests.test_s13_interface import InterfaceCase, cameras
from robot.cameras import CameraSetup, Layout
from tools import rtsp_check, video_link_check
from ui import video_check
from ui.tool_runner import ToolRunner

URL = 'rtsp://127.0.0.1:9000/1'
RUNNING = {'seconds': 60, 'watched_s': 40.2, 'frames': {'frames': 627, 'fps_shown': 15.6, 'freezes': 0, 'frozen_s': 0.0},
           'packets': {'fps_in': 15.6, 'bitrate_kbps': 480.4}, 'warnings': [],
           'link': {'kind': 'udp', 'lost': 30, 'received': 970, 'loss': 0.03, 'kbps': 480.4}}
DONE = dict(RUNNING, finished=True, watched_s=60.0)


class Worker:
    """A CaptureWorker stand-in: frames at 50 a second, or an error."""
    made = []

    def __init__(self, *_args, error=None, frames=True, **_kw):
        self.display_only = False
        self.statusChanged, self.errorOccurred = MagicMock(), MagicMock()
        self.error, self.frames, self.running, self.next = error, frames, False, 0.0
        self._capture = None
        Worker.made.append(self)

    def start(self):
        self.running = self.error is None
        if self.error:
            self.errorOccurred.connect.call_args.args[0](self.error)

    def isRunning(self):
        return self.running

    def take_display_frame(self):
        if not self.frames or time.perf_counter() < self.next:
            return None
        self.next = time.perf_counter() + 0.02
        return {'frame': np.zeros((36, 64, 3), np.uint8)}

    def take_metrics(self):
        return {}

    def request(self, _what):
        self.running = False

    def wait(self, _ms):
        return True


class ToolTests(WatchdogTestCase):
    def setUp(self):
        Worker.made = []
        self.path = os.path.join(tempfile.mkdtemp(), 'out.json')
        self.lines = []

    def run_tool(self, *more, worker=Worker, backend='pyav', **patches):
        with patch('app.CaptureWorker', worker), patch('builtins.print', lambda *a, **_k: self.lines.append(' '.join(map(str, a)))), \
                patch.object(video_link_check, 'extra_checks', patches.get('extra', MagicMock())):
            return video_link_check.main([URL, '--backend', backend, '--settings', 'defaults', '--json', self.path, *more])

    def result(self):
        with open(self.path, encoding='utf-8') as handle:
            return json.load(handle)

    def stop_after(self, frames, times=1):
        """Ctrl+C as the window sends it, once ``frames`` frames were shown."""
        import _thread

        def wait():
            while not (os.path.exists(self.path) and (self.result_or_none() or {}).get('frames', {}).get('frames', 0) >= frames):
                time.sleep(0.01)
            _thread.interrupt_main()
        threading.Thread(target=wait, daemon=True).start()

    def result_or_none(self):
        try:
            return self.result()
        except (OSError, ValueError):
            return None

    def test_a_stop_ends_the_measurement_with_its_numbers(self):
        self.stop_after(3)
        started = time.perf_counter()
        extra = MagicMock()
        self.run_tool('--seconds', '60', extra=extra)
        self.assertLess(time.perf_counter() - started, 20)
        result = self.result()
        self.assertIs(result['stopped'], True)
        self.assertGreaterEqual(result['frames']['frames'], 3)
        self.assertLess(result['watched_s'], 20)
        self.assertEqual(result['seconds'], 60)
        self.assertTrue([line for line in self.lines if 'підсумок' in line])
        extra.assert_not_called()                                # nothing more is asked of the camera after a stop

    def test_numbers_are_on_the_disk_while_it_runs(self):
        seen = []

        class Watched(Worker):
            def take_display_frame(inner):
                seen.append(self.result_or_none())
                return super().take_display_frame()
        self.run_tool('--seconds', '2.6', worker=Watched)
        partial = [r for r in seen if r and r.get('frames', {}).get('frames')]
        self.assertTrue(partial)
        self.assertNotIn('finished', partial[-1])                 # a killed process leaves these
        self.assertIs(self.result()['finished'], True)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ['out.json'])

    def test_a_refused_opening_is_said_by_the_tool(self):
        class Refused(Worker):
            def __init__(self, *args, **kw):
                super().__init__(*args, error='401 Unauthorized', **kw)
        self.run_tool('--seconds', '5', worker=Refused)
        self.assertIs(self.result()['open_failed'], True)

    def test_no_detector_and_with_pyav_no_second_opening(self):
        with patch.object(video_link_check, 'run_pyav') as opened:
            self.run_tool('--seconds', '0.3')
        opened.assert_not_called()
        self.assertTrue(Worker.made[0].display_only)

    def test_the_stream_numbers_come_from_the_session_of_the_check(self):
        class WithNumbers(Worker):
            def start(self):
                super().start()
                self._capture = MagicMock(spec=['stats', 'stream_info', 'link_totals', 'packets', 'pipeline'])
                self._capture.pipeline = ''
                self._capture.stats.return_value = {}
                self._capture.stream_info.return_value = {'codec': 'hevc', 'profile': 'Main', 'width': 64, 'height': 36}
                self._capture.link_totals.return_value = {'kind': 'udp', 'lost': 5, 'received': 95, 'bytes': 9}
                self._capture.packets.snapshot.return_value = {'packets': 9, 'bitrate_kbps': 300.0, 'gop_s': 2.0}
        self.run_tool('--seconds', '0.3', worker=WithNumbers)
        result = self.result()
        self.assertEqual(result['stream']['codec'], 'hevc')
        self.assertEqual(result['packets']['gop_s'], 2.0)
        self.assertAlmostEqual(result['link']['loss'], 0.05)
        self.assertIn('5 %', '\n'.join(self.lines))

    def test_the_separate_analysis_fails_twice_and_the_check_is_fine(self):
        with patch.object(video_link_check, 'run_pyav', return_value={'error': 'timed out'}) as opened, \
                patch.object(video_link_check, 'ANALYSIS_RETRY_S', 0.05):
            code = self.run_tool('--seconds', '0.3', backend='ffmpeg')
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(code, 0)
        self.assertIn('додатковий аналіз не вдався, на перевірку це не впливає', self.lines)
        self.assertNotIn('error', self.result())
        row = video_check.row_of('front', self.result(), code)
        self.assertEqual((row[1], row[5]), ('так', 'добре'))

    def test_the_quick_check_too(self):
        stop = threading.Event()

        class Capture:
            grabbed = 0

            def grab(self):
                time.sleep(0.01)
                self.grabbed += 1
                if self.grabbed == 3:
                    stop.set()
                return True

            def retrieve(self):
                return True, np.zeros((36, 64, 3), np.uint8)

            def release(self):
                pass
        import app
        lines, written = [], []
        with patch.object(app.CaptureWorker, '_open_rtsp_capture', lambda *_a, **_k: Capture()):
            code, report = rtsp_check.check(URL, seconds=30, out=lines.append, stop=stop, write=written.append)
        self.assertEqual((code, report['stopped'], report['frames']), (0, True, 3))
        self.assertTrue(written)
        self.assertNotIn('corrupted', '\n'.join(lines))


class WordsTests(WatchdogTestCase):
    def test_no_bench_words_for_the_user_s_camera(self):
        text = '\n'.join(video_link_check.describe({'backend': 'ffmpeg', 'frames': {'frames': 10, 'coded': 0, 'smeared': 0}}))
        for word in ('тестова', 'розмазан', 'затримка —'):
            self.assertNotIn(word, text)
        coded = '\n'.join(video_link_check.describe({'frames': {'frames': 10, 'coded': 10, 'smeared': 2, 'delay_p50_ms': 9}}))
        self.assertIn('розмазаних 2', coded)                     # our own bench camera

    def test_the_interface_never_says_test_camera(self):
        root = Path(__file__).resolve().parents[1]
        for path in [root / 'app.py', root / 'params.py', *sorted((root / 'ui').glob('*.py')), root / 'tools' / 'rtsp_check.py',
                     root / 'tools' / 'video_link_check.py']:
            self.assertNotIn('тестова камера', path.read_text(encoding='utf-8'), path.name)
            self.assertNotIn('тестової камери', path.read_text(encoding='utf-8'), path.name)


class RowTests(WatchdogTestCase):
    def test_columns(self):
        self.assertEqual(video_check.COLUMNS, ('Камера', 'Відео', 'Кадр/с', 'Бітрейт', 'Втрати', 'Висновок'))
        self.assertEqual(video_check.row_of('front', DONE, 0)[:5], ('front', 'так', '15,6', '480 кбіт/с', '3 %'))

    def test_a_stopped_check_says_how_long_and_that_the_video_runs(self):
        row = video_check.row_of('front', dict(RUNNING, stopped=True, finished=True, link={'kind': 'tcp', 'loss': None}), 0)
        self.assertEqual(row[1], 'так')
        self.assertEqual(row[4], 'TCP')
        self.assertEqual(row[5], 'перевірку зупинено через 40 с: відео йде, 15,6 кадр/с')

    def test_a_killed_one_leaves_its_last_numbers(self):
        row = video_check.row_of('front', RUNNING, 1)
        self.assertTrue(row[5].startswith('перевірку перервано через 40 с: відео йде, 15,6 кадр/с'), row[5])
        self.assertNotIn('помилк', row[5])

    def test_not_working_only_when_the_tool_says_so(self):
        self.assertEqual(video_check.row_of('a', None, 1)[1:], ('—', '—', '—', '—', 'немає результату: перевірку перервано'))
        failed = video_check.row_of('a', {'open_failed': True, 'frames': {'frames': 0}, 'finished': True}, 1)
        self.assertEqual(failed[1], 'ні')
        self.assertIn('не працює', failed[5])
        early = video_check.row_of('a', {'frames': {'frames': 0}, 'stopped': True, 'watched_s': 2.0}, 1)
        self.assertEqual(early[1], '—')
        self.assertNotIn('не працює', early[5])
        self.assertIn('зупинено через 2 с', early[5])
        silent = video_check.row_of('a', {'frames': {'frames': 0}, 'finished': True, 'watched_s': 20.0}, 1)
        self.assertNotIn('не працює', silent[5])
        self.assertIn('жодного кадру', silent[5])

    def test_smeared_frames_are_no_verdict(self):
        result = dict(DONE, frames=dict(DONE['frames'], smeared=9), link={'kind': 'udp', 'loss': 0.0})
        self.assertEqual(video_check.row_of('front', result, 0)[4:], ('0 %', 'добре'))
        quick = {'opened': True, 'frames': 50, 'corrupted': 9, 'measured_fps': 25.0, 'stream_fps': 25.0, 'finished': True}
        self.assertEqual(video_check.row_of('front', quick, 0)[5], 'добре')


class DialogTests(InterfaceCase):
    def setUp(self):
        super().setUp()
        self.runs = []

        def run(runner, tool, argv, env=None):
            self.runs.append((tool, list(argv), dict(env or {})))
            self.runner = runner
            return True
        patcher = patch.object(ToolRunner, 'run', run)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.save(CameraSetup(tuple(cameras(2)), Layout()))
        page = self.open().video_check_page
        page.refresh()
        self.addCleanup(page.shutdown)
        self.form = page.forms['video_link_check']

    def write(self, result):
        _tool, argv, _env = self.runs[-1]
        Path(argv[argv.index('--json') + 1]).write_text(json.dumps(result), encoding='utf-8')

    def test_twenty_seconds_in_the_window_sixty_on_the_console(self):
        self.form.run()
        argv = self.runs[-1][1]
        self.assertEqual(float(argv[argv.index('--seconds') + 1]), 20)
        self.assertEqual(video_link_check.build_parser().parse_args([URL]).seconds, 60)
        self.form.options.set_values({'seconds': 35})
        self.form.run()
        argv = self.runs[-1][1]
        self.assertEqual(float(argv[argv.index('--seconds') + 1]), 35)

    def test_stopped_at_the_first_of_two(self):
        dialog = self.form.run()
        self.assertIn('камера 1 з 2', dialog.progress.text())
        self.write(dict(RUNNING, watched_s=25.4))
        dialog._show_progress()
        self.assertEqual(dialog.progress.text(), 'камера 1 з 2 · 25 / 60 с')
        dialog.runner.stop_button.setEnabled(True)
        dialog.runner.stop_button.click()
        self.write(dict(RUNNING, stopped=True, finished=True))
        self.runner.finished.emit(0)
        self.settle()
        cells = [[dialog.table.item(r, c).text() for c in range(6)] for r in range(dialog.table.rowCount())]
        self.assertEqual([row[0] for row in cells], ['cam1', 'cam2'])
        self.assertIn('відео йде', cells[0][5])
        self.assertEqual(cells[1][1:], ['—', '—', '—', '—', 'не перевірено'])
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(dialog.progress.isHidden())


class RealProcessTests(WatchdogTestCase):
    def test_the_window_s_stop_reaches_the_tool(self):
        """robot.tool_host in its own process, a camera that never answers: stop, then a JSON that says so."""
        import socket
        import subprocess
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        path = os.path.join(tempfile.mkdtemp(), 'out.json')
        url = 'rtsp://127.0.0.1:{}/x'.format(listener.getsockname()[1])
        process = subprocess.Popen([sys.executable, '-m', 'robot.tool_host', 'video_link_check', url, '--settings', 'defaults',
                                    '--seconds', '60', '--json', path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   cwd=Path(__file__).resolve().parents[1])
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 40
        while not os.path.exists(path) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(path), 'numbers from the first second')
        process.stdin.write(b'{"stop": true}\n')
        process.stdin.flush()
        stopped = time.monotonic()
        while time.monotonic() - stopped < 3.0:                   # the window kills it after 3 s
            with open(path, encoding='utf-8') as handle:
                if json.load(handle).get('stopped'):
                    break
            time.sleep(0.05)
        else:
            self.fail('no stopped result within 3 s')
        process.stdin.close()


if __name__ == '__main__':
    unittest.main()
