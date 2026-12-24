"""S13 A7: a GStreamer decoder must not hold frames back: «авто» is the software decoder, hardware decoders get their
low-delay settings, the real delay is measured and a slow decoder is named in the window and the journal."""
import unittest
from unittest.mock import Mock

from PySide6.QtWidgets import QApplication

import app
import gst_capture
import gst_support
from tests import WatchdogTestCase
from tools import gst_decoder_bench as bench

EVERY = {'h264': ('d3d11h264dec', 'nvh264dec', 'd3d12h264dec', 'qsvh264dec', 'avdec_h264'),
         'h265': ('d3d11h265dec', 'avdec_h265')}
STATUS = gst_support.gstreamer_status()


class ChoiceTests(WatchdogTestCase):
    def test_auto_is_the_software_decoder(self):
        self.assertEqual(gst_capture.choose_decoder('h264', 'auto', EVERY), 'avdec_h264')
        self.assertEqual(gst_capture.choose_decoder('h265', 'auto', EVERY), 'avdec_h265')

    def test_auto_takes_the_hardware_one_when_there_is_no_other(self):
        self.assertEqual(gst_capture.choose_decoder('h264', 'auto', {'h264': ('d3d11h264dec',)}), 'd3d11h264dec')

    def test_quick_sync_holds_18_frames_and_is_the_last_hardware_choice(self):
        self.assertEqual(gst_support.HARDWARE_DECODERS['h264'][-1], 'qsvh264dec')
        self.assertEqual(gst_support.HARDWARE_DECODERS['h265'][-1], 'qsvh265dec')
        self.assertEqual(gst_capture.choose_decoder('h264', 'hardware', EVERY), 'd3d11h264dec')


@unittest.skipUnless(STATUS.available, STATUS.message)
class DelayTests(WatchdogTestCase):
    """The stream of a camera that does not say «no frame is reordered»: 16 fps, P frames only."""

    @classmethod
    def setUpClass(cls):
        stream = bench.encode('320x240', 'main', 48)
        assert set(bench.slice_types(stream)) == {'I', 'P'}
        cls.units = bench.access_units(stream, bare=True)

    def delay(self, decoder):
        return bench.steady(bench.run(self.units, decoder)['delays'])

    def test_the_software_decoder_holds_no_frame(self):
        self.assertLess(self.delay('avdec_h264'), 62.5)

    @unittest.skipUnless('d3d11h264dec' in STATUS.decoders.get('h264', ()), 'no d3d11 decoder on this PC')
    def test_the_hardware_decoder_is_at_most_30_ms_slower(self):
        self.assertLessEqual(self.delay('d3d11h264dec'), self.delay('avdec_h264') + 30.0)

    def test_the_chain_measures_its_own_delay(self):
        measured = bench.run(self.units, 'avdec_h264', measure=True)
        self.assertAlmostEqual(measured['chain_ms'], bench.steady(measured['delays']), delta=15.0)
        self.assertLess(measured['chain_frames'], 1.0)


class DelayMeterTests(WatchdogTestCase):
    def test_median_delay_and_held_frames(self):
        meter = gst_capture.DecoderDelay()
        for i in range(40):                                  # 16 fps, every frame comes out 18 frames later
            meter.entered(i, i * 0.0625)
            if i >= 18:
                meter.left(i - 18, i * 0.0625)
        self.assertAlmostEqual(meter.ms(), 1125.0, delta=1.0)
        self.assertAlmostEqual(meter.held_frames(), 18.0, delta=0.1)

    def test_frames_that_arrive_in_bursts_are_not_held_frames(self):
        meter = gst_capture.DecoderDelay()
        for i in range(40):                                  # TCP after a stall: 3 ms apart, 15 ms of work each
            meter.entered(i, i * 0.003)
            meter.left(i, i * 0.003 + 0.015)
        self.assertEqual(meter.held_frames(), 0.0)
        self.assertAlmostEqual(meter.ms(), 15.0, delta=0.1)

    def test_nothing_is_said_before_enough_frames(self):
        meter = gst_capture.DecoderDelay()
        meter.entered(1, 0.0)
        meter.left(1, 0.5)
        self.assertIsNone(meter.ms())
        self.assertIsNone(meter.held_frames())


class WarningTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.window.close)

    def show(self, name, ms, frames):
        worker = Mock()
        worker.isRunning.return_value = True
        worker.decoder_delay.return_value = (name, ms, frames)
        self.window._show_decoder_delay(worker)
        return self.window.gst_decoder_note.text()

    def journal(self):
        return [e.line() for e in self.window.journal.entries() if 'декодер' in e.line()]

    def test_a_slow_decoder_is_named_next_to_the_choice_and_once_in_the_journal(self):
        for _ in range(3):
            text = self.show('qsvh264dec', 1145.0, 18.3)
        self.assertIn('цей декодер додає ≈ 1145 мс', text)
        self.assertIn('qsvh264dec', text)
        self.assertEqual(len(self.journal()), 1)
        self.assertIn('≈ 1145 мс', self.journal()[0])

    def test_a_fast_decoder_shows_its_delay_without_a_warning(self):
        text = self.show('avdec_h264', 14.0, 0.2)
        self.assertIn('avdec_h264', text)
        self.assertIn('14 мс', text)
        self.assertNotIn('додає', text)
        self.assertEqual(self.journal(), [])

    def test_no_gstreamer_video_no_text(self):
        self.show('avdec_h264', 14.0, 0.2)
        self.window._show_decoder_delay(None)
        self.assertEqual(self.window.gst_decoder_note.text(), '')


if __name__ == '__main__':
    unittest.main()
