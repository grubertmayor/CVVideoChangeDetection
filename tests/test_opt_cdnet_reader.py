"""tools.opt.cdnet: reading a CDnet video folder with a constant frame step."""

import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import cv2
import numpy as np

from tools.opt.cdnet import LazyMasks, Video, scale_to


def make_video(root, frames=10, roi_first=3, roi_last=9):
    folder = Path(root) / 'baseline' / 'demo'
    (folder / 'input').mkdir(parents=True)
    (folder / 'groundtruth').mkdir()
    for index in range(1, frames + 1):
        cv2.imwrite(str(folder / 'input' / 'in{:06d}.jpg'.format(index)),
                    np.full((24, 40, 3), index * 10, np.uint8))
        cv2.imwrite(str(folder / 'groundtruth' / 'gt{:06d}.png'.format(index)),
                    np.full((24, 40), index, np.uint8))
    roi = np.zeros((24, 40), np.uint8)
    roi[:, 10:] = 255
    cv2.imwrite(str(folder / 'ROI.bmp'), roi)
    (folder / 'temporalROI.txt').write_text('{} {}\n'.format(roi_first, roi_last))
    return Video('baseline/demo', root=root)


class ReaderTests(WatchdogTestCase):
    def test_step_two_keeps_odd_native_frames_and_maps_the_temporal_roi(self):
        with tempfile.TemporaryDirectory() as root:
            video = make_video(root)
            self.assertEqual(video.stepped(2), [1, 3, 5, 7, 9])
            self.assertEqual(video.stepped_roi(2), (2, 5))        # native 3..9
            masks = LazyMasks(video, 2)
            self.assertEqual(len(masks), 5)
            self.assertEqual(int(masks[1][0, 0]), 3)
            self.assertEqual(video.roi[:, :10].any(), False)
            self.assertTrue(video.roi[:, 10:].all())

    def test_processing_scale_matches_the_longest_side(self):
        self.assertEqual(scale_to((480, 720), 320), 320 / 720)
        self.assertEqual(scale_to((240, 320), 320), 1.0)


if __name__ == '__main__':
    unittest.main()
