"""S15 V4: lost packets and bitrate of a camera, counted by its own capture."""
import logging
import time
import unittest

from tests import WatchdogTestCase

import video_stats


class RepeatedMessagesTests(WatchdogTestCase):
    """PyAV hides equal FFmpeg messages in a row unless told otherwise: 6 x 3 lost packets were counted as 6."""

    def six_losses(self):
        import av.logging as av_logging
        for _ in range(6):
            av_logging.log(av_logging.WARNING, 'rtsp', 'RTP: missed 3 packets\n')

    def setUp(self):
        import av.logging as av_logging
        self.addCleanup(av_logging.set_skip_repeated, av_logging.get_skip_repeated())
        av_logging.set_skip_repeated(True)                       # as PyAV starts

    def test_the_check_counts_every_one(self):
        counters = video_stats.install_ffmpeg_log_counters()
        self.addCleanup(logging.getLogger('libav').removeHandler, counters)
        self.six_losses()
        self.assertEqual(counters.snapshot()['rtp_missed'], 18)

    def test_the_capture_counts_every_one(self):
        import threading
        from pyav_capture import LogRouter
        router = LogRouter.install()
        sink = video_stats.FfmpegLogCounters()
        router.register(threading.get_ident(), sink)
        self.addCleanup(router.unregister, threading.get_ident())
        self.six_losses()
        self.assertEqual(sink.snapshot()['rtp_missed'], 18)

    def test_two_hundred_messages_a_second_cost_at_most_one_per_cent_of_a_core(self):
        import av.logging as av_logging
        logger = logging.getLogger('libav')
        others = list(logger.handlers)                           # the app has one handler, not one per test module
        for handler in others:
            logger.removeHandler(handler)
            self.addCleanup(logger.addHandler, handler)
        counters = video_stats.install_ffmpeg_log_counters()
        self.addCleanup(logger.removeHandler, counters)

        def best():                                              # the best of ten: a busy PC only adds time
            batches = []
            for _ in range(10):
                started = time.perf_counter()
                for _ in range(33):                              # 198 messages: one second of a bad link
                    self.six_losses()
                batches.append(time.perf_counter() - started)
            return min(batches)
        heard = best()
        av_logging.set_level(av_logging.ERROR)                   # the same calls, no message handed over
        self.addCleanup(av_logging.set_level, av_logging.WARNING)
        spent = heard - best()
        print('\n200 messages: {:.1f} ms'.format(spent * 1000))
        self.assertLess(spent, 0.010)


class LinkMeterTests(WatchdogTestCase):
    def test_the_window_forgets_and_the_totals_keep(self):
        meter = video_stats.LinkMeter(window_s=10.0)
        for tenth in range(100):                                 # 10 s: 10 frames a second, 9 packets each, one lost
            meter.add(tenth / 10.0, received=9, lost=1, size=9 * 1000)
        numbers = meter.window(9.9)
        self.assertAlmostEqual(numbers['loss'], 0.1, places=3)
        self.assertAlmostEqual(numbers['kbps'], 720.0, delta=1.0)          # 90 000 bytes a second
        for tenth in range(100, 210):
            meter.add(tenth / 10.0, received=9, size=9 * 1000)
        self.assertEqual(meter.window(20.9)['loss'], 0.0)
        self.assertEqual(meter.totals()['lost'], 100)
        self.assertEqual(meter.totals()['received'], 210 * 9)

    def test_nothing_for_two_seconds_gives_no_old_numbers(self):
        meter = video_stats.LinkMeter()
        meter.add(1.0, received=5, size=5000)
        meter.add(1.1, received=5, size=5000)
        self.assertIsNotNone(meter.window(2.9))
        self.assertIsNone(meter.window(3.2))

    def test_packets_of_a_frame(self):
        self.assertEqual([video_stats.rtp_packets(n) for n in (0, 1, 1400, 1401, 14000)], [0, 1, 1, 2, 10])


class LossWordsTests(WatchdogTestCase):
    def test_whole_per_cent(self):
        cases = ((0.0, '0 %'), (0.001, '<1 %'), (0.0099, '<1 %'), (0.01, '1 %'), (0.034, '3 %'), (1.0, '100 %'))
        for loss, text in cases:
            self.assertEqual(video_stats.loss_text(loss), text)


class PyAvLinkNumbersTests(WatchdogTestCase):
    """The capture's own numbers, from its fake container (as in test_pyav_capture)."""

    def capture(self, transport, sizes, missed=()):
        import av.logging as av_logging
        from pyav_capture import PyAvRtspCapture
        from tests.test_pyav_capture import FakeContainer, FakePacket

        class Losing(FakeContainer):
            def demux(self, stream):
                for number, packet in enumerate(super().demux(stream)):
                    if number in missed:
                        av_logging.log(av_logging.WARNING, 'rtsp', 'RTP: missed 3 packets\n')
                    yield packet
        packets = [FakePacket(i, key=i == 0) for i in range(len(sizes))]
        for packet, size in zip(packets, sizes):
            packet.size = size
        container = Losing(packets)
        for _ in range(len(packets) + 1):
            container.gate.release()
        capture = PyAvRtspCapture('rtsp://127.0.0.1/1', transport, opener=lambda *_a: container)
        self.addCleanup(capture.release)
        capture._thread.join(5)
        return capture

    def test_udp_counts_both(self):
        capture = self.capture('udp', [2800] * 30, missed=(5, 6, 7, 8, 9, 10))
        numbers = capture.link_numbers()
        self.assertEqual(numbers['kind'], 'udp')
        self.assertEqual((numbers['lost'], numbers['received']), (18, 60))
        self.assertAlmostEqual(numbers['loss'], 18 / 78.0)
        self.assertEqual(capture.link_totals()['lost'], 18)

    def test_tcp_and_srt_have_no_loss_figure(self):
        for transport in ('tcp', 'srt'):
            numbers = self.capture(transport, [2800] * 30).link_numbers()
            self.assertEqual(numbers['kind'], transport)
            self.assertIsNone(numbers['loss'])


class GstreamerJitterBufferTests(WatchdogTestCase):
    """The counters of the rtpjitterbuffer as differences; the element is a stand-in."""

    class Buffer:
        def __init__(self, media='video'):
            self.lost = self.pushed = 0
            self.media = media

        def get_property(self, name):
            assert name == 'stats'
            values = {'num-lost': self.lost, 'num-pushed': self.pushed}

            class Stats:
                def get_uint64(self, key):
                    return True, values[key]
            return Stats()

    def test_differences_of_all_video_buffers(self):
        import gst_capture
        first = self.Buffer()
        link = gst_capture.LinkWatch('udp')
        link.watch(first)
        first.pushed, first.lost = 90, 10
        link.took(90 * 1000)
        link.poll(1.0)
        second = self.Buffer()                                   # the camera restarted: a new SSRC, a new buffer
        link.watch(second)
        second.pushed = 100
        link.took(100 * 1000)
        link.poll(2.0)
        numbers = link.numbers(2.0)
        self.assertEqual((numbers['lost'], numbers['received']), (10, 190))
        self.assertAlmostEqual(numbers['loss'], 0.05)
        self.assertGreater(numbers['kbps'], 0)
        tcp = gst_capture.LinkWatch('tcp')
        tcp.watch(first)
        tcp.took(1000)
        tcp.poll(1.0)
        self.assertIsNone(tcp.numbers(1.0)['loss'])


if __name__ == '__main__':
    unittest.main()
