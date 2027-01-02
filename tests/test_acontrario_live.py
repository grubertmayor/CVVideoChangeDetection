"""The live run: the scene goes on learning while the objects of the exam piece pass."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import clips, evaluate, live, long_video

SIZE = (160, 120)


def pictures(count, seed, box_from=None):
    def frames():
        rng = np.random.default_rng(seed)
        for index in range(count):
            picture = np.clip(rng.normal(150, 2, (*SIZE[::-1], 3)), 0, 255).astype(np.uint8)
            if box_from is not None and index >= box_from:
                left = 3 * (index - box_from)
                picture[40:80, left:left + 20] = 40
            yield picture
    return frames


class GoingOn(WatchdogTestCase):
    def test_the_piece_follows_the_learning_part(self):
        """20 s to learn from, then a piece of 10 s whose first 4 s are only the run-up of the model; a box walks from frame 91 on."""
        boxes = {frame: [3 * (frame - 91), 40, 3 * (frame - 91) + 20, 80] for frame in range(91, 131)}
        whole = clips.Clip('M', 15.0, False, SIZE, 400, pictures(400, 0), clips.truth_of_boxes('M', 15.0, 400, SIZE, {}, 31), begins=(0,))
        piece = clips.Clip('M_v1', 15.0, False, SIZE, 150, pictures(150, 1, 90), clips.truth_of_boxes('M_v1', 15.0, 150, SIZE, {'s1': ('person', boxes)}, 61), begins=())
        setting = evaluate.Setting()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)), \
                mock.patch.object(clips, 'any_clip', lambda name: {'M': whole, 'M_v1': piece}[name]), \
                mock.patch.multiple(long_video, LEARN=300, LEAD=60):
            found, seen, known = live.going_on('M_v1', setting)
            again = live.going_on('M_v1', setting)[1]
        self.assertIsNone(known)                                                        # nothing is frozen
        self.assertEqual(found.sights.count, 300 + 90)
        self.assertEqual(found.sights.frame.min(), 300 + 90 - 60)                       # the box is the first thing ever seen
        self.assertGreater(np.nanmax(seen.x), 1.0)                                      # unlike what the first 20 s taught
        np.testing.assert_array_equal(again.x, seen.x)
        score = found.score({int(found.sights.track[0]): int(found.sights.frame[0]) + 2})
        self.assertEqual([(o['id'], o['shown'], o['tta_s']) for o in score['objects']], [('s1', True, .2)])
        self.assertEqual(score['false'], [])


if __name__ == '__main__':
    unittest.main()
