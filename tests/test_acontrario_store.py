"""S22: what is recorded once per clip is what a direct look at the pictures gives."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import bare, clips, features, store


def pictures(count=150):
    rng = np.random.default_rng(0)
    for index in range(count):
        picture = np.clip(rng.normal(150, 2, (120, 160, 3)), 0, 255).astype(np.uint8)
        if index >= 60:
            picture[40:100, 2 * index - 110:2 * index - 90] = 40
        yield picture


class Extract(WatchdogTestCase):
    def test_looks_of_the_sights_and_pictures_to_learn_from(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)):
            clip = clips.Clip('made', 15.0, False, (160, 120), 150, pictures, None, begins=(0, 2))
            store.extract(clip, 'hand', [(25, 80)])
            got = store.Recorded(clip, 25, 80)
            every = [features.hand_made(p) for p in pictures()]
            self.assertGreater(len(got.sights), 20)
            for i in range(len(got.sights)):
                part = slice(got.sights.begin[i], got.sights.begin[i + 1])
                cells = got.sights.cells[part]
                np.testing.assert_array_equal(got.looks[part], every[got.sights.frame[i]][cells[:, 0], cells[:, 1]])
            for begin in (0, 30):
                for index in store.learned_frames(clip, begin=begin):
                    np.testing.assert_array_equal(got.picture(index), every[index])
            self.assertEqual(len(store.learned_frames(clip)), 12 + 10)                 # 12 in the first 5 s, then 2 a second
            self.assertEqual(bare.SMALLEST, 80)


if __name__ == '__main__':
    unittest.main()
