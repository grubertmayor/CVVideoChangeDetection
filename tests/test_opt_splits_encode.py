"""tools.opt.splits (fixed CDnet split) and tools.opt.encode (H.264 clips)."""

import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import cv2
import numpy as np

from tools.opt.encode import camera_bitrate, write_h264
from tools.opt.fetch_cdnet import CATEGORIES
from tools.opt.splits import CDNET_SPLITS, NIGHT_VIDEOS, SPLIT_SEEDS, split_of


class SplitTests(WatchdogTestCase):
    def test_every_video_is_in_exactly_one_split(self):
        everything = ['{}/{}'.format(c, v) for c, vs in CATEGORIES.items() for v in vs]
        placed = [name for names in CDNET_SPLITS.values() for name in names]
        self.assertEqual(sorted(placed), sorted(everything))
        self.assertEqual(len(placed), len(set(placed)))

    def test_holdout_and_night_split_as_agreed(self):
        holdout = set(CDNET_SPLITS['holdout'])
        for name in ('dynamicBackground/fall', 'nightVideos/tramStation', 'nightVideos/bridgeEntry'):
            self.assertIn(name, holdout)
        self.assertTrue(any(n.startswith('baseline/') for n in holdout))
        self.assertTrue(any(n.startswith('shadow/') for n in holdout))
        self.assertIn('dynamicBackground/overpass', CDNET_SPLITS['tune'])
        night = {s: [n for n in names if n in NIGHT_VIDEOS] for s, names in CDNET_SPLITS.items()}
        self.assertEqual(len(night['tune']), 3)
        self.assertEqual(len(night['validation']), 1)
        self.assertEqual(len(night['holdout']), 2)

    def test_seeds_never_shared_and_lookup(self):
        self.assertEqual(len(set(SPLIT_SEEDS.values())), len(SPLIT_SEEDS))
        self.assertEqual(split_of('dynamicBackground/fall'), 'holdout')


class EncodeTests(WatchdogTestCase):
    def test_h264_round_trip_keeps_frame_count_and_size(self):
        frames = [np.full((48, 64, 3), 10 * i, np.uint8) for i in range(20)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'clip.mp4'
            write_h264(frames, path, fps=15.0)
            capture = cv2.VideoCapture(str(path))
            decoded = []
            while True:
                ok, frame = capture.read()
                if not ok:
                    break
                decoded.append(frame)
            capture.release()
        self.assertEqual(len(decoded), 20)
        self.assertEqual(decoded[0].shape, (48, 64, 3))
        self.assertLess(abs(int(decoded[10].mean()) - 100), 6)

    def test_ffmpeg_failure_reports_its_stderr(self):
        from unittest import mock
        frames = [np.zeros((48, 64, 3), np.uint8)] * 3
        with tempfile.TemporaryDirectory() as folder,                 mock.patch('tools.opt.encode.camera_bitrate', return_value=-5):
            with self.assertRaises(RuntimeError) as caught:
                write_h264(frames, Path(folder) / 'x.mp4', fps=15.0)
        self.assertIn('ffmpeg failed', str(caught.exception))

    def test_camera_bitrate_scales_with_pixels_and_fps(self):
        self.assertEqual(camera_bitrate(320, 240, 15.0), int(0.15 * 320 * 240 * 15))


if __name__ == '__main__':
    unittest.main()
