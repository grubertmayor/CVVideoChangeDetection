"""tools/video_clock.py: the bench camera's burnt-in clock and the smear check (S7 N0)."""
import cv2
import numpy as np

from tests import WatchdogTestCase


def encode_decode(frame, bitrate_quality=30):
    """The frame through JPEG at a low quality (a stand-in for a lossy codec at a low bitrate)."""
    ok, data = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, bitrate_quality])
    assert ok
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


class CodeTest(WatchdogTestCase):
    def test_bits_round_trip_and_crc_rejects_a_flipped_bit(self):
        from tools.video_clock import decode_bits, encode_bits
        bits = encode_bits(1_765_800_123_456, 54321)
        self.assertEqual(len(bits), 64)
        self.assertEqual(decode_bits(bits), (1_765_800_123_456 % (1 << 40), 54321))
        for i in (0, 17, 40, 63):
            flipped = list(bits)
            flipped[i] ^= 1
            self.assertIsNone(decode_bits(flipped), 'bit {} flipped still decodes'.format(i))

    def test_code_reads_after_lossy_compression_at_every_bench_resolution(self):
        from tools.video_clock import TIME_MOD, read_code, render_frame
        for width, height in ((640, 360), (640, 480), (1280, 720), (352, 288)):
            frame = render_frame(777, width, height, 1_765_800_000_123)
            self.assertEqual(read_code(encode_decode(frame, 20)), (1_765_800_000_123 % TIME_MOD, 777),
                             '{}x{}'.format(width, height))

    def test_delay_is_signed_and_survives_the_wrap(self):
        from tools.video_clock import TIME_MOD, delay_ms
        self.assertEqual(delay_ms(1000, 1250), 250)
        self.assertEqual(delay_ms(TIME_MOD - 100, 150), 250)
        self.assertEqual(delay_ms(1250, 1000), -250)

    def test_a_frame_without_a_code_does_not_read(self):
        from tools.video_clock import read_code
        self.assertIsNone(read_code(np.full((360, 640, 3), 128, np.uint8)))
        self.assertIsNone(read_code(None))
        self.assertIsNone(read_code(np.zeros((10, 64, 3), np.uint8)))


class SmearTest(WatchdogTestCase):
    def test_a_clean_compressed_frame_is_not_smeared(self):
        from tools.video_clock import SMEAR_BLOCK_MAD, is_smeared, render_frame, smear_score
        for index in (0, 5, 300, 1201):
            frame = encode_decode(render_frame(index, 640, 360, 10_000 + index), 25)
            self.assertLess(smear_score(frame, index), SMEAR_BLOCK_MAD / 2, index)
            self.assertFalse(is_smeared(frame))

    def test_a_patch_from_an_older_frame_is_a_smear(self):
        from tools.video_clock import is_smeared, render_frame
        frame = render_frame(400, 640, 360, 5000)
        old = render_frame(380, 640, 360, 4000)
        frame[200:280, 300:420] = old[200:280, 300:420]          # a lost slice concealed from 20 frames back
        self.assertTrue(is_smeared(encode_decode(frame, 30)))

    def test_grey_concealment_is_a_smear(self):
        from tools.video_clock import is_smeared, render_frame
        frame = render_frame(90, 640, 360, 5000)
        frame[250:330, 0:640] = 128
        self.assertTrue(is_smeared(frame))

    def test_a_damaged_strip_is_a_smear(self):
        from tools.video_clock import is_smeared, render_frame
        frame = render_frame(90, 640, 360, 5000)
        frame[0:20, 100:300] = 128
        self.assertTrue(is_smeared(frame))

    def test_the_scene_moves(self):
        from tools.video_clock import render_scene
        self.assertGreater(np.abs(render_scene(0, 640, 360).astype(int) - render_scene(6, 640, 360)).mean(), 5)
        self.assertTrue(np.array_equal(render_scene(42, 320, 180), render_scene(42, 320, 180)))


class WrapTest(WatchdogTestCase):
    def test_the_scene_repeats_with_the_index_in_the_strip(self):
        """Review: past 65536 frames the smear check re-renders from the wrapped index."""
        from tools import video_clock
        frame = video_clock.render_frame(70000, 320, 180, 123456)
        self.assertFalse(video_clock.is_smeared(frame))
