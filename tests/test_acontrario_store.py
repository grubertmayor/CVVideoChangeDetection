"""S22: what is recorded once per clip is what a direct look at the pictures gives."""
import tempfile
import unittest
from dataclasses import replace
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


def blinking(count=150):
    """A box that shows for 4 frames and hides for 9."""
    rng = np.random.default_rng(0)
    for index in range(count):
        picture = np.clip(rng.normal(150, 2, (120, 160, 3)), 0, 255).astype(np.uint8)
        if index >= 60 and index % 13 < 4:
            picture[40:80, 60:90] = 40
        yield picture


class Extract(WatchdogTestCase):
    def test_other_values_of_the_tracker_need_no_second_look(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)):
            clip = clips.Clip('blinks', 15.0, False, (160, 120), 150, blinking, None)
            store.extract(clip, 'hand', [(25, 80)])
            usual, patient = store.Recorded(clip, 25, 80), store.Recorded(clip, 25, 80, tracker=(('tracker_max_age', 15),))
            np.testing.assert_array_equal(usual.sights.box, patient.sights.box)                 # the same blobs in the same order
            np.testing.assert_array_equal(usual.batch(0, 150).parts[0].looks, patient.batch(0, 150).parts[0].looks)
            self.assertGreater(len(usual.sights.tracks()), 3)
            self.assertLess(len(patient.sights.tracks()), len(usual.sights.tracks()))

    def test_looks_of_the_sights_and_pictures_to_learn_from(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)):
            clip = clips.Clip('made', 15.0, False, (160, 120), 150, pictures, None, begins=(0, 2))
            store.extract(clip, 'hand', [(25, 80)])
            got = store.Recorded(clip, 25, 80)
            every = [features.hand_made(p) for p in pictures()]
            self.assertGreater(len(got.sights), 20)
            whole = got.batch(0, 150)
            for i, frame in enumerate(whole.frame):
                cells, looks = whole.parts[0].of(i)
                np.testing.assert_array_equal(looks, every[frame][cells[:, 0], cells[:, 1]])
            for begin in (0, 30):
                for index in store.learned_frames(clip, begin=begin):
                    np.testing.assert_array_equal(got.picture(index)[0], every[index])
            dim = store.Recorded(clip, 25, 80, 'dim')                                  # the same record, brightness counts a quarter
            np.testing.assert_allclose(dim.batch(0, 150).parts[0].looks, whole.parts[0].looks * (.25, 1, 1, 1, 1, 1), rtol=1e-6)
            np.testing.assert_allclose(dim.picture(30)[0], every[30] * (.25, 1, 1, 1, 1, 1), rtol=1e-6)
            turn = np.arange(12).reshape(6, 2).astype(np.float32)
            with mock.patch.dict(store.VIEWS, two=replace(store.VIEWS['hand'], base='hand', weights=turn)), mock.patch.dict(store.LOOKS, two=('two',)):
                np.testing.assert_allclose(store.Recorded(clip, 25, 80, 'two').picture(30)[0], every[30] @ turn, rtol=1e-5)
            self.assertEqual(len(store.learned_frames(clip)), 12 + 10)                 # 12 in the first 5 s, then 2 a second
            self.assertEqual(bare.SMALLEST, 80)

    def test_a_clip_where_nothing_moves(self):
        def still():
            return (np.full((120, 160, 3), 150, np.uint8) for _ in range(120))
        turn = np.zeros((24, 2), np.float32)                                          # of a view with more numbers than the record guessed
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)), \
                mock.patch.dict(store.VIEWS, two=replace(store.VIEWS['hand'], base='hand', weights=turn)), mock.patch.dict(store.LOOKS, two=('two',)):
            clip = clips.Clip('still', 15.0, False, (160, 120), 120, still, None, begins=())
            store.extract(clip, 'two', [(25, 80)])
            self.assertEqual(len(store.Recorded(clip, 25, 80, 'two').sights), 0)

    def test_cells_of_a_stretched_picture(self):
        """320 x 240 seen as 256 x 256 in cells of 4: a blob of 40 x 30 px at (80, 60) is 8 x 8 cells from (16, 16) on."""
        rows_, cols = np.mgrid[15:23, 20:30]                       # 10 x 8 cells of 4 px: 40 x 32 px
        cells = np.stack([rows_.ravel(), cols.ravel()], 1).astype(np.int16)
        one = bare.Sights(np.array([7]), np.array([1]), np.array([[80, 60, 120, 92]]), np.array([1280]), np.array([0, 80]), cells, 15.0, (60, 80), 9)
        got = store.stretched(one, (320, 240), (64, 64))
        self.assertEqual((got.grid, got.begin.tolist(), len(got.cells)), ((64, 64), [0, 72], 72))       # 32 px are 8.5 rows: 9 with half or more
        self.assertEqual((got.cells.min(0).tolist(), got.cells.max(0).tolist()), ([16, 16], [24, 23]))
        thin = bare.Sights(np.array([7]), np.array([1]), np.array([[80, 60, 84, 64]]), np.array([16]), np.array([0, 1]), cells[:1], 15.0, (60, 80), 9)
        self.assertEqual(store.stretched(thin, (320, 240), (32, 32)).cells.tolist(), [[8, 8]])           # never nothing


class NightAndDay(WatchdogTestCase):
    def test_the_usual_threshold_is_that_of_our_preset(self):
        """25 by day is 30 at night; another threshold is taken as it is."""
        used = []
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(clips, 'WORK', Path(folder)), \
                mock.patch.object(bare, 'record', lambda path, frames, settings: used.append((path.name, settings['subsense_min_color_dist_threshold'])) or []):
            for night, colour in ((False, 25), (True, 25), (True, None), (True, 20)):
                store.masks(clips.Clip('one', 15.0, night, (160, 120), 0, list, None), colour)
        self.assertEqual(used, [('masks_25.pkl', 25), ('masks_30.pkl', 30), ('masks_30.pkl', 30), ('masks_20.pkl', 20)])


if __name__ == '__main__':
    unittest.main()
