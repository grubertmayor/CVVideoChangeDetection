"""pyav_capture.PyAvRtspCapture (S7 V2): a damaged frame is never handed out; the last good one stays until a
clean key frame; grab() never blocks longer than read_timeout_ms; silence is a state, not a reopen."""
import logging
import threading
import time
import types

import numpy as np

from tests import WatchdogTestCase


class FakePacket:
    def __init__(self, n, key, log=None, raise_=None, corrupt=False):
        self.n, self.is_keyframe, self.size, self.pts = n, key, 1000 if key else 200, n * 3000
        self.log, self.raise_, self.corrupt = log, raise_, corrupt

    def decode(self):
        if self.log:
            logging.getLogger('libav').warning(self.log)    # as FFmpeg does, on the demuxing thread
        if self.raise_:
            raise self.raise_
        frame = np.full((4, 4, 3), self.n % 256, np.uint8)
        return [types.SimpleNamespace(pts=self.pts, to_ndarray=lambda format, f=frame: f, is_corrupt=self.corrupt,
                                      decode_error_flags=0, key_frame=self.is_keyframe)]


class FakeContainer:
    def __init__(self, packets, end=None):
        self.packets, self.end = list(packets), end
        self.gate = threading.Semaphore(0)          # the test lets packets through one by one
        ctx = types.SimpleNamespace(width=4, height=4, name='h264')
        self.streams = types.SimpleNamespace(video=[types.SimpleNamespace(
            time_base=1 / 90000, average_rate=30, codec_context=ctx)])
        self.closed = False

    def demux(self, _stream):
        for packet in self.packets:
            self.gate.acquire()
            if self.closed:
                return
            yield packet
        self.gate.acquire()
        if self.end is not None and not self.closed:
            raise self.end

    def close(self):
        self.close_thread = threading.current_thread().name
        self.closed = True
        self.gate.release()


class CaptureTest(WatchdogTestCase):
    def open(self, packets, end=None, sar=None, transport='tcp', **kw):
        # S12 U1: holding damaged frames is TCP behaviour now (UDP shows them: tests/test_s12_pyav_udp.py)
        from pyav_capture import PyAvRtspCapture
        container = FakeContainer(packets, end)
        container.streams.video[0].sample_aspect_ratio = sar
        cap = PyAvRtspCapture('rtsp://cam/1', transport, opener=lambda *a: container, read_timeout_ms=200, **kw)

        def stop():
            cap._stop.set()
            container.closed = True       # the fake demux returns, as PyAV's does at its I/O timeout
            container.gate.release()
            cap.release()
        self.addCleanup(stop)
        return cap, container

    def step(self, cap, container):
        container.gate.release()
        ok = cap.grab()
        return cap.retrieve()[1][0, 0, 0] if ok else None

    def test_non_square_pixel_metadata_is_available_to_the_display_reader(self):
        import cv2
        from fractions import Fraction
        cap, _ = self.open([], sar=Fraction(16, 11))
        self.assertEqual(cap.get(cv2.CAP_PROP_SAR_NUM), 16)
        self.assertEqual(cap.get(cv2.CAP_PROP_SAR_DEN), 11)

    def test_damage_holds_frames_until_a_clean_key_frame(self):
        packets = [FakePacket(1, True), FakePacket(2, False),
                   FakePacket(3, False, log='RTP: missed 5 packets'),          # loss noticed: damaged
                   FakePacket(4, False), FakePacket(5, True, log='error while decoding MB 3 4, bytestream -5'),
                   FakePacket(6, False), FakePacket(7, True), FakePacket(8, False)]
        cap, container = self.open(packets)
        got = [self.step(cap, container) for _ in packets]
        self.assertEqual(got, [1, 2, None, None, None, None, 7, 8])
        stats = cap.stats()
        self.assertEqual((stats['delivered'], stats['held_back'], stats['episodes'], stats['recoveries']),
                         (4, 4, 1, 1))
        self.assertEqual(stats['ffmpeg']['rtp_missed'], 5)
        self.assertEqual(stats['ffmpeg']['decode_error'], 1)

    def test_a_frame_the_decoder_marks_corrupt_is_damage(self):
        # S7 V7: a relay (MediaMTX from SRT) repackages a damaged stream into intact RTP: no RTP loss and maybe no
        # log line, but FFmpeg flags the concealed frame
        packets = [FakePacket(1, True), FakePacket(2, False, corrupt=True), FakePacket(3, False),
                   FakePacket(4, True), FakePacket(5, False)]
        cap, container = self.open(packets)
        got = [self.step(cap, container) for _ in packets]
        self.assertEqual(got, [1, None, None, 4, 5])
        self.assertEqual(cap.stats()['corrupt_frames'], 1)

    def test_a_missing_frame_is_damage_until_a_key_frame(self):
        # S7 V7: the SRT gateway drops whole frames that SRT gave up on; FFmpeg does not flag the frames that
        # referenced them (bench: 516 of 1329 smeared, none flagged). A PTS gap of more than 1.5 frame intervals
        # in a non-key frame holds the picture until the next key frame.
        normal = [FakePacket(n, n == 1) for n in range(1, 13)]
        gap = [FakePacket(14, False), FakePacket(15, False), FakePacket(16, True), FakePacket(17, False)]
        cap, container = self.open(normal + gap)
        got = [self.step(cap, container) for _ in normal + gap]
        self.assertEqual(got[:12], list(range(1, 13)))
        self.assertEqual(got[12:], [None, None, 16, 17])
        self.assertEqual(cap.stats()['pts_gaps'], 1)

    def test_the_gap_rule_can_be_off(self):
        normal = [FakePacket(n, n == 1) for n in range(1, 13)]
        cap, container = self.open(normal + [FakePacket(14, False)], gap_hold=False)
        got = [self.step(cap, container) for _ in range(13)]
        self.assertEqual(got[-1], 14)

    def test_state_text_while_waiting(self):
        # S16 B6: over TCP no packet is lost for us: what holds the picture is a frame that came damaged, or a hole
        damaged = [FakePacket(1, True), FakePacket(2, False, log='RTP: missed 1 packets')]
        hole = [FakePacket(n, n == 1) for n in range(1, 13)] + [FakePacket(15, False)]
        for transport, packets, expected in (
                ('tcp', damaged, ('damaged', 'пошкоджений кадр від камери · чекаю ключовий кадр')),
                ('tcp', hole, ('late', 'затримка потоку · чекаю ключовий кадр')),
                ('tcp', hole + damaged[1:], ('damaged', 'пошкоджений кадр від камери · чекаю ключовий кадр')),
                ('srt', damaged, ('loss', 'втрата пакетів · чекаю ключовий кадр'))):
            with self.subTest(transport=transport, packets=len(packets)):
                cap, container = self.open(packets, transport=transport)
                for _ in packets:
                    self.step(cap, container)
                self.assertEqual(cap.state(), expected)

    def test_the_next_episode_has_its_own_reason(self):
        packets = [FakePacket(n, n in (1, 14)) for n in range(1, 13)] + [
            FakePacket(13, False, log='error while decoding MB 3 4, bytestream -5'), FakePacket(14, True),
            FakePacket(17, False)]
        cap, container = self.open(packets)
        seen = []
        for _ in packets:
            self.step(cap, container)
            seen.append(cap.state()[0])
        self.assertEqual(seen[-3:], ['damaged', 'ok', 'late'])

    def test_a_decode_exception_is_damage(self):
        cap, container = self.open([FakePacket(1, True), FakePacket(2, False, raise_=ValueError('bad slice')),
                                    FakePacket(3, False), FakePacket(4, True)])
        self.assertEqual([self.step(cap, container) for _ in range(4)], [1, None, None, 4])

    def test_grab_never_blocks_and_silence_is_a_state(self):
        clock = [0.0]
        cap, container = self.open([FakePacket(1, True), FakePacket(2, False)])
        self.assertEqual(self.step(cap, container), 1)
        start = time.perf_counter()
        self.assertFalse(cap.grab())                               # no packet: back after read_timeout_ms
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(cap.state(now=cap._last_packet_at + 3.2), ('no_signal', 'немає сигналу 3 с'))
        self.assertIsNone(cap.stall_reason())                      # silence alone: no reopen
        self.assertEqual(self.step(cap, container), 2)            # packets resume: the same session goes on
        del clock

    def test_a_dead_session_says_why(self):
        cap, container = self.open([FakePacket(1, True)], end=TimeoutError('Connection timed out'))
        self.assertEqual(self.step(cap, container), 1)
        container.gate.release()
        self.assertFalse(cap.grab())
        deadline = time.perf_counter() + 5
        while cap.stall_reason() is None and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertEqual(cap.stall_reason(), 'dead')
        self.assertIn('timed out', cap.error)
        self.assertEqual(cap.state()[0], 'dead')

    def test_open_failure_carries_ffmpeg_text(self):
        from pyav_capture import PyAvOpenError, PyAvRtspCapture

        def fail(*_a):
            raise ConnectionRefusedError(10061, 'Connection refused')
        with self.assertRaises(PyAvOpenError) as ctx:
            PyAvRtspCapture('rtsp://cam/1', 'tcp', opener=fail)
        self.assertIn('refused', str(ctx.exception))

    def test_messages_of_another_capture_are_not_ours(self):
        cap, container = self.open([FakePacket(1, True), FakePacket(2, False), FakePacket(3, False)])
        self.assertEqual(self.step(cap, container), 1)
        other = threading.Thread(target=lambda: logging.getLogger('libav').warning('RTP: missed 9 packets'))
        other.start()
        other.join()
        self.assertEqual(self.step(cap, container), 2)
        self.assertEqual(cap.stats()['ffmpeg']['rtp_missed'], 0)


class OptionsTest(WatchdogTestCase):
    def test_transport_strict_and_udp_buffer(self):
        from pyav_capture import ffmpeg_options
        udp = ffmpeg_options('udp', udp_buffer_kb=4096, reorder_queue=64, max_delay_ms=100)
        self.assertEqual((udp['rtsp_transport'], udp['buffer_size'], udp['max_delay'], udp['reorder_queue_size']),
                         ('udp', str(4096 * 1024), '100000', '64'))
        tcp = ffmpeg_options('tcp')
        self.assertEqual(tcp['rtsp_transport'], 'tcp')
        self.assertNotIn('buffer_size', tcp)

    def test_the_open_probes_little(self):
        # S12 R1, measured at a 130 ms RTT (weak camera, 5 opens each): probesize 500 kB / 1 s took 1.92 s to open
        # and 2.35 s to the first frame; 4 kB / 0.5 s 0.85 s and 1.35 s; the size came from the SDP in all
        from pyav_capture import ffmpeg_options
        for transport in ('tcp', 'udp'):
            options = ffmpeg_options(transport)
            self.assertEqual((options['probesize'], options['analyzeduration']), ('4096', '500000'))


class ReviewFixesTest(WatchdogTestCase):
    def test_release_never_closes_under_a_running_demux(self):
        """Review: the container is closed by the reader, after its demux returned, not by release()."""
        from pyav_capture import PyAvRtspCapture
        container = FakeContainer([FakePacket(1, True)])
        cap = PyAvRtspCapture('rtsp://cam/1', 'tcp', opener=lambda *a: container, read_timeout_ms=100)
        container.gate.release()
        self.assertTrue(cap.grab())
        start = time.perf_counter()
        cap.release()                               # the reader is blocked in demux (the gate)
        self.assertLess(time.perf_counter() - start, 3.0)
        self.assertFalse(container.closed)          # not closed under the blocked read
        self.assertFalse(cap.isOpened())
        container.gate.release()                    # the read returns (I/O timeout)
        cap._thread.join(5)
        self.assertTrue(container.closed)
        self.assertEqual(container.close_thread, 'pyav-capture')

    def test_silence_counts_from_the_end_of_a_slow_open(self):
        from pyav_capture import PyAvRtspCapture
        now = [100.0]
        container = FakeContainer([])

        def slow_open(*_a):
            now[0] += 2.5                           # the open took 2.5 s
            return container
        cap = PyAvRtspCapture('rtsp://cam/1', 'tcp', opener=slow_open, clock=lambda: now[0])
        self.addCleanup(lambda: (cap._stop.set(), container.gate.release(), cap.release()))
        self.assertLess(cap.packet_age_s(), 0.1)

    def test_one_decoding_thread(self):
        """Review: decode errors are logged on the decoding thread only if there is one (routing by thread)."""
        import inspect
        from pyav_capture import PyAvRtspCapture
        source = inspect.getsource(PyAvRtspCapture._open_av)
        self.assertIn('thread_count = 1', source)


class SessionStartTest(WatchdogTestCase):
    def test_frames_before_the_first_key_frame_are_held(self):
        """Bench (typical480, lte-bad, TCP): after a reopen the first P-frames have no reference: smeared."""
        packets = [FakePacket(1, False), FakePacket(2, False), FakePacket(3, True), FakePacket(4, False)]
        cap, container = CaptureTest.open(self, packets)
        got = [CaptureTest.step(self, cap, container) for _ in packets]
        self.assertEqual(got, [None, None, 3, 4])
        self.assertEqual(cap.state()[0], 'ok')
        self.assertEqual(cap.stats()['episodes'], 0)


class CatchUpTest(WatchdogTestCase):
    """S7 V4: on TCP a backlog (packets arriving far behind their PTS) is skipped up to the newest key frame."""

    def run_packets(self, transport, guard_ms=600):
        from pyav_capture import PyAvRtspCapture
        now = [0.0]
        # 10 fps stream: pts 0.1 s apart. Packets 1-10 arrive on time; then the link stalls 2 s and packets 11-40
        # arrive in a burst (all at t=3.0), key frames every 10 packets.
        arrivals = [i * 0.1 for i in range(1, 11)] + [3.0] * 30
        packets = []
        for i, t in enumerate(arrivals, start=1):
            p = FakePacket(i, key=(i % 10 == 1))
            p.pts = int(i * 0.1 * 90000)
            packets.append((t, p))
        container = FakeContainer([p for _t, p in packets])

        def demux_with_time(_stream, _orig=container.demux):
            for (t, _p), packet in zip(packets, _orig(_stream)):
                now[0] = t
                yield packet
        container.demux = demux_with_time
        cap = PyAvRtspCapture('rtsp://cam/1', transport, opener=lambda *a: container, read_timeout_ms=50,
                              latency_guard_ms=guard_ms, clock=lambda: now[0])
        self.addCleanup(lambda: (cap._stop.set(), setattr(container, 'closed', True), container.gate.release(),
                                 cap.release()))
        got = []
        for i in range(1, len(packets) + 1):
            container.gate.release()
            deadline = time.perf_counter() + 2
            while cap._stats['demuxed'] < i and time.perf_counter() < deadline:
                time.sleep(0.001)
            if cap.grab():
                got.append(int(cap.retrieve()[1][0, 0, 0]))
        return got, cap

    def test_tcp_backlog_is_skipped_to_the_newest_key_frame(self):
        got, cap = self.run_packets('tcp')
        self.assertEqual(got[:10], list(range(1, 11)))
        self.assertNotIn(12, got)                  # behind by > 600 ms: skipped
        self.assertIn(31, got)                     # the newest key frame of the burst
        self.assertGreater(cap.stats()['skipped'], 10)
        self.assertEqual(cap.stats()['catchups'], 1)

    def test_udp_never_skips(self):
        got, cap = self.run_packets('udp')
        self.assertEqual(cap.stats()['skipped'], 0)
