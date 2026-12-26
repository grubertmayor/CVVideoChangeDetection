"""S12 R1: video reconnect keeps the old session, probes the link, staggers opens, and leaks nothing."""

import os
import socket
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

import app
import video_reconnect
from tests import WatchdogTestCase
from tests.test_reconnect import LiveRun


class PausingCapture:
    """grab/retrieve at ``fps``. ``pauses`` = [(after_frame, seconds)]: no frame for that long (grab returns False
    every ``read_timeout_s`` meanwhile, as OpenCV's read timeout). ``stop_after``: no frame ever again."""

    def __init__(self, pauses=(), fps=20.0, stop_after=None, read_timeout_s=0.1, name='old'):
        self.period = 1.0 / fps
        self.pauses = dict(pauses)
        self.stop_after = stop_after
        self.read_timeout_s = read_timeout_s
        self.name = name
        self.delivered = 0
        self.next_due = None
        self.released = threading.Event()
        self.released_at = None
        self.first_frame_at = None

    def isOpened(self):
        return True

    def grab(self):
        now = time.perf_counter()
        if self.next_due is None:
            self.next_due = now
        if self.stop_after is not None and self.delivered >= self.stop_after:
            self.released.wait(self.read_timeout_s)
            return False
        wait = self.next_due - now
        if wait > self.read_timeout_s:
            self.released.wait(self.read_timeout_s)
            return False
        if self.released.wait(max(0.0, wait)):
            return False
        self.delivered += 1
        if self.first_frame_at is None:
            self.first_frame_at = time.perf_counter()
        self.next_due += self.period + self.pauses.get(self.delivered, 0.0)
        return True

    def retrieve(self):
        return True, np.full((48, 64, 3), self.delivered % 256, dtype=np.uint8)

    def get(self, prop):
        return 0.0

    def set(self, *_args):
        return True

    def release(self):
        if self.released_at is None:
            self.released_at = time.perf_counter()
        self.released.set()


def slow(seconds, capture, gate=None):
    """An open that answers after ``seconds`` (or never, while ``gate`` is unset)."""
    def open_capture():
        if gate is not None:
            gate.wait(seconds)
        else:
            time.sleep(seconds)
        return capture
    return open_capture


class Run(LiveRun):
    def __init__(self, opens, probe=None, **settings):
        settings.setdefault('rtsp_stall_timeout_ms', 500)
        settings.setdefault('rtsp_open_timeout_s', 5.0)
        super().__init__(opens, **settings)
        self.probes = []
        answer = probe or (lambda: True)

        def probe_link(url, timeout_s, cancel):
            self.probes.append(time.perf_counter())
            return answer()
        self.worker._probe_link = probe_link

    def reconnects(self):
        return self.worker.take_metrics().get('reconnects', 0)


class VideoReconnectTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        video_reconnect.forget_single_sessions()

    def test_twenty_short_pauses_open_no_new_connection(self):
        pauses = [(10 + 8 * k, 0.15 + 0.01 * k) for k in range(20)]       # 0.15-0.34 s, under the 0.5 s stall
        old = PausingCapture(pauses)
        with Run([old]) as run:
            self.assertTrue(run.wait_for(lambda: old.delivered >= 180, 20))
        self.assertEqual(len(run.open_times), 1)
        self.assertEqual(run.probes, [])

    def test_the_old_session_revives_first_and_nothing_visible_changes(self):
        old = PausingCapture([(20, 2.0)])
        never = threading.Event()
        with Run([old, slow(30, PausingCapture(name='new'), never), slow(30, PausingCapture(name='new'), never)]) as run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 2, 5))
            self.assertTrue(run.wait_for(lambda: old.delivered >= 60, 6))
            self.assertIsNone(old.released_at, 'the old session was closed although it came back')
            self.assertIs(run.worker._capture, old)
            self.assertEqual(run.reconnects(), 0)
            never.set()

    def test_a_new_session_wins_and_the_old_one_is_closed_only_then(self):
        old = PausingCapture(stop_after=20)
        new = PausingCapture(name='new')
        with Run([old, slow(0.6, new)]) as run:
            self.assertTrue(run.wait_for(lambda: run.worker._capture is new, 6))
            self.assertTrue(run.wait_for(lambda: old.released_at is not None, 3))
        self.assertGreaterEqual(old.released_at, new.first_frame_at)
        self.assertEqual(len(run.open_times), 2)

    def test_attempts_are_staggered_and_never_more_than_two(self):
        old = PausingCapture(stop_after=20)
        gate = threading.Event()
        opens = [old] + [slow(30, PausingCapture(name='n'), gate) for _ in range(5)]
        with Run(opens) as run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 3, 4))
            time.sleep(2.0)
            started = list(run.open_times[1:])
            gate.set()
        self.assertEqual(len(started), 2, 'at most two opens at once')
        self.assertGreaterEqual(started[1] - started[0], 1.0)
        self.assertLess(started[1] - started[0], 1.6)

    def test_no_open_while_the_link_does_not_answer_the_probe(self):
        old = PausingCapture(stop_after=20)
        answer = threading.Event()
        with Run([old, PausingCapture(name='new')], probe=answer.is_set) as run:
            self.assertTrue(run.wait_for(lambda: len(run.probes) >= 4, 5))
            self.assertEqual(len(run.open_times), 1, 'an open went out into the outage')
            answer.set()
            self.assertTrue(run.wait_for(lambda: len(run.open_times) == 2, 3))
            self.assertTrue(run.wait_for(lambda: run.reconnects() == 1, 3))

    def test_a_camera_that_allows_one_session_closes_the_old_one_first_from_then_on(self):
        old = PausingCapture(stop_after=20)
        second = PausingCapture(stop_after=20, name='second')
        third = PausingCapture(name='third')
        refused = app.PyAvOpenError('453 Not Enough Bandwidth')
        opened = []

        def refuse():
            opened.append(old.released_at)
            raise refused

        def open_second():
            opened.append(old.released_at)
            return second

        def open_third():
            opened.append(second.released_at)
            return third
        with Run([old, refuse, open_second, open_third]) as run:
            self.assertTrue(run.wait_for(lambda: run.worker._capture is third, 12))
        self.assertIsNone(opened[0], 'the first try runs next to the old session')
        self.assertIsNotNone(opened[1], 'after a 453 the old session is closed before the next open')
        self.assertIsNotNone(opened[2], 'remembered: one session at a time from then on')
        self.assertTrue(video_reconnect.single_session(run.worker.source))

    def test_a_camera_that_answers_after_7_s_still_connects(self):
        old = PausingCapture(stop_after=20)
        new = PausingCapture(name='new')
        with Run([old, slow(3.5, new), slow(3.5, PausingCapture(name='late'))],
                 rtsp_open_timeout_s=5.0) as run:
            self.assertTrue(run.wait_for(lambda: run.worker._capture is new, 7))

    def test_stop_during_a_reconnect_returns_at_once(self):
        old = PausingCapture(stop_after=20)
        gate = threading.Event()
        run = Run([old, slow(30, PausingCapture(), gate), slow(30, PausingCapture(), gate)])
        with run:
            self.assertTrue(run.wait_for(lambda: len(run.open_times) >= 3, 5))
            started = time.perf_counter()
            run.worker.request('stop')
            run.thread.join(5)
            took = time.perf_counter() - started
        gate.set()
        self.assertFalse(run.thread.is_alive())
        self.assertLess(took, 1.5)

    def test_fifty_cycles_leak_no_thread_and_no_open_session(self):
        captures = [PausingCapture(stop_after=6, name=str(k)) for k in range(51)]
        captures.append(PausingCapture(name='last'))
        # threads by identity, not by number: a session of the test before may still be closing here, and its end hid
        # a thread of this test that was still at work
        before = set(threading.enumerate())
        with Run(list(captures), rtsp_stall_timeout_ms=200) as run:
            self.assertTrue(run.wait_for(lambda: run.reconnects() >= 50, 60))
            current = run.worker._capture
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and set(threading.enumerate()) - before:
            time.sleep(0.05)
        self.assertEqual(set(threading.enumerate()) - before, set())
        opened = [c for c in captures if c.delivered and c is not current]
        self.assertTrue(all(c.released.is_set() for c in opened))


class PyAvKeepsTheOldSessionTests(WatchdogTestCase):
    def test_pyav_session_lives_past_the_stall_timeout(self):
        seen = {}

        class Recorder:
            def __init__(self, url, **kwargs):
                seen.update(kwargs)
                raise app.PyAvOpenError('stop here')
        values = dict(app.DEFAULT_SETTINGS, capture_backend='pyav', rtsp_stall_timeout_ms=2000)
        worker = app.CaptureWorker('rtsp', 'rtsp://127.0.0.1:9/x', None, values, algorithm='mog2')
        original = app.PyAvRtspCapture
        app.PyAvRtspCapture = Recorder
        try:
            with unittest_patch_available(), self.assertRaises(RuntimeError):
                worker._open_rtsp_capture(report=False)
        finally:
            app.PyAvRtspCapture = original
        self.assertGreaterEqual(seen['silence_timeout_ms'], 10000)


class unittest_patch_available:
    def __enter__(self):
        self.original = app.pyav_available
        app.pyav_available = lambda: True

    def __exit__(self, *exc):
        app.pyav_available = self.original


class OpenCvOptionsTests(WatchdogTestCase):
    def test_two_parallel_opens_each_get_their_own_options(self):
        seen = {}

        class FakeCapture:
            def __init__(self, source, api, params):
                time.sleep(0.05)              # OpenCV reads the variable inside the open, not at the call
                seen[source] = os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS', '')
                time.sleep(0.2)

            def isOpened(self):
                return False

            def release(self):
                pass
        workers = []
        for name, transport in (('a', 'tcp'), ('b', 'udp')):
            worker = app.CaptureWorker('rtsp', name, None, dict(app.DEFAULT_SETTINGS), algorithm='mog2',
                                       rtsp_transport=transport)
            workers.append((worker, transport))
        original = app.cv2.VideoCapture
        app.cv2.VideoCapture = FakeCapture
        try:
            threads = [threading.Thread(target=w._open_rtsp_once, args=(t, 5000)) for w, t in workers]
            for thread in threads:
                thread.start()
                time.sleep(0.02)
            for thread in threads:
                thread.join(5)
        finally:
            app.cv2.VideoCapture = original
        self.assertIn('rtsp_transport;tcp', seen['a'])
        self.assertIn('rtsp_transport;udp', seen['b'])
        self.assertNotIn('OPENCV_FFMPEG_CAPTURE_OPTIONS', os.environ)


class ProbeTests(WatchdogTestCase):
    def _server(self, answer):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(4)
        held = []

        def run():
            try:
                conn, _ = server.accept()
            except OSError:
                return
            held.append(conn)
            conn.recv(1024)
            if answer:
                conn.sendall(b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\n\r\n')
        threading.Thread(target=run, daemon=True).start()
        self.addCleanup(server.close)
        self.addCleanup(lambda: [c.close() for c in held])
        return server.getsockname()[1]

    def test_an_answer_means_the_link_is_back(self):
        port = self._server(answer=True)
        self.assertTrue(video_reconnect.options_probe('rtsp://u:p@127.0.0.1:{}/s'.format(port), 2.0))

    def test_no_answer_means_still_cut(self):
        port = self._server(answer=False)
        started = time.perf_counter()
        self.assertFalse(video_reconnect.options_probe('rtsp://127.0.0.1:{}/s'.format(port), 0.6))
        self.assertLess(time.perf_counter() - started, 1.5)

    def test_a_refusal_is_an_answer(self):
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        self.assertTrue(video_reconnect.options_probe('rtsp://127.0.0.1:{}/s'.format(port), 3.0))   # ~2 s on Windows

    def test_no_credentials_in_the_request(self):
        self.assertEqual(video_reconnect.rtsp_endpoint('rtsp://user:secret@10.1.2.3/live')[2],
                         'rtsp://10.1.2.3:554/live')


class ExtraCameraWaitsTests(WatchdogTestCase):
    def test_extra_cameras_start_after_the_main_one(self):
        self.assertFalse(video_reconnect.main_reconnecting())
        with video_reconnect.MainReconnect():
            self.assertTrue(video_reconnect.main_reconnecting())
        self.assertFalse(video_reconnect.main_reconnecting())


class FirstOpenWaitTests(WatchdogTestCase):
    """S12 second half: GStreamer over TCP often gets its old session back, so its first new open waits longer."""

    def race(self, wait):
        clock = [0.0]
        race = video_reconnect.ReconnectRace(
            'rtsp://cam/1', open_capture=lambda: None, make_reader=lambda c: None, release=lambda r, c: None,
            open_timeout_s=10, probe=None, clock=lambda: clock[0], first_open_wait_s=wait)
        self.addCleanup(race.close_all)
        return race

    def test_the_first_open_waits_for_the_old_session(self):
        race = self.race(2.0)
        self.assertIsNone(race.step(now=1.9))
        self.assertIsNotNone(race.step(now=2.0))

    def test_without_a_wait_the_first_open_goes_at_once(self):
        self.assertIsNotNone(self.race(0.0).step(now=0.0))

    def test_only_gstreamer_over_tcp_waits(self):
        waits = {(b, t): app.first_open_wait_s(b, t) for b in ('pyav', 'ffmpeg', 'gstreamer') for t in ('tcp', 'udp')}
        self.assertGreater(waits.pop(('gstreamer', 'tcp')), 0)
        self.assertEqual(set(waits.values()), {0.0})


class NoOrphanReaderTests(WatchdogTestCase):
    """Review 2026-12-24: an attempt closed while its reader was being made must not leave that reader running."""

    def test_a_reader_made_after_the_race_closed_is_stopped(self):
        made, released = threading.Event(), []
        gate = threading.Event()
        reader = object()

        def make_reader(capture):
            made.set()
            gate.wait(5)                              # close_all() runs while the reader is being made
            return reader
        race = video_reconnect.ReconnectRace(
            'rtsp://cam/1', open_capture=lambda: PausingCapture(), make_reader=make_reader,
            release=lambda r, c: released.append((r, c)), open_timeout_s=10, probe=None, clock=lambda: 0.0)
        attempt = race.step(now=0.0)
        self.assertIsNotNone(attempt)
        self.assertTrue(made.wait(5))
        race.close_all()
        gate.set()
        self.assertTrue(attempt.done.wait(5))
        deadline = time.perf_counter() + 5
        while not any(r is reader for r, _c in released) and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertTrue(any(r is reader for r, _c in released), released)
        self.assertIsNone(attempt.reader)


class CleanFrameWinsTests(WatchdogTestCase):
    """Review 2026-12-24: over UDP PyAV delivers damaged frames before the first key frame; only a clean frame may
    decide the reconnect race (an attempt's or the old session's)."""

    def test_damaged_frames_do_not_count_as_a_frame_for_the_race(self):
        capture = PausingCapture(fps=50.0)
        damaged = {'now': True}
        capture.frame_damaged = lambda: damaged['now']
        reader = app.LatestFrameReader(capture)
        self.addCleanup(reader.stop)
        deadline = time.perf_counter() + 5
        while reader.frame_sequence() < 5 and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(reader.frame_sequence(), 5)
        self.assertFalse(reader.has_frame())
        self.assertEqual(reader.clean_frame_sequence(), 0)
        damaged['now'] = False
        deadline = time.perf_counter() + 5
        while not reader.has_frame() and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertTrue(reader.has_frame())
        self.assertGreater(reader.clean_frame_sequence(), 0)


class FfmpegOptionsWaitTests(WatchdogTestCase):
    """Review 2026-12-24: an FFmpeg open waiting for the process-wide options gives up on Stop, and opens with the
    holder's options do not get in ahead of one already waiting."""

    def test_a_waiting_open_gives_up_when_stopped(self):
        env = app._FfmpegOptionsEnv()
        stop = threading.Event()
        errors = []

        def other():
            try:
                with env('y', cancel=stop):
                    pass
            except app.FfmpegOptionsBusy as error:
                errors.append(error)
        with env('x'):
            thread = threading.Thread(target=other)
            thread.start()
            time.sleep(0.2)
            stop.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)

    def test_the_holders_options_wait_behind_another_value(self):
        env = app._FfmpegOptionsEnv()
        order = []
        release = threading.Event()

        def hold(value, name, pause=0.0):
            with env(value):
                order.append(name)
                release.wait(pause)
        first = threading.Thread(target=hold, args=('x', 'x1', 5.0))
        first.start()
        time.sleep(0.1)
        waiting = threading.Thread(target=hold, args=('y', 'y'))
        waiting.start()
        time.sleep(0.1)
        late = threading.Thread(target=hold, args=('x', 'x2'))
        late.start()
        time.sleep(0.2)
        release.set()
        for thread in (first, waiting, late):
            thread.join(5)
        self.assertEqual(order, ['x1', 'y', 'x2'])


class SingleSessionRefusalTests(WatchdogTestCase):
    """Review 2026-12-24: only the server's own refusal means «one session at a time»; a TCP reset on a weak link
    must not turn make-before-break off for the rest of the run."""

    def test_only_an_rtsp_refusal_counts(self):
        refuses = video_reconnect.is_single_session_refusal
        for text in ('453 Not Enough Bandwidth', 'RTSP/1.0 503 Service Unavailable',
                     'Server returned 5XX Server Error reply'):
            self.assertTrue(refuses(text), text)
        for text in ('Connection reset by peer', '[WinError 10054] An existing connection was forcibly closed',
                     'WSAECONNRESET', 'not opened', ''):
            self.assertFalse(refuses(text), text)


class EmptySessionsTests(WatchdogTestCase):
    """Full-suite failure of 2026-12-24 (test_tcp_latency_s7 MTU hint, broken since R1): an attempt that opened but
    brought no frame before its open timeout counts as an empty session."""

    def test_an_opened_attempt_without_a_frame_is_an_empty_session(self):
        clock = [0.0]

        class Silent:
            def has_frame(self):
                return False

            def broken(self):
                return False
        race = video_reconnect.ReconnectRace(
            'rtsp://cam/1', open_capture=lambda: PausingCapture(), make_reader=lambda c: Silent(),
            release=lambda r, c: None, open_timeout_s=1.0, probe=None, clock=lambda: clock[0])
        self.addCleanup(race.close_all)
        attempt = race.step(now=0.0)
        self.assertTrue(attempt.done.wait(5))
        self.assertEqual(race.empty_sessions, 0)
        clock[0] = 1.5
        race.step(now=1.5)
        self.assertEqual(race.empty_sessions, 1)
