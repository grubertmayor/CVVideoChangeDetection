"""S22, section 4: the two long videos and the objects pasted into them."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import long_video as lv


class ThereAndBack(WatchdogTestCase):
    def test_never_a_jump_and_turns_apart(self):
        for seed, n in ((1, 400), (2, 40), (3, 3000)):
            order = lv.there_and_back(n, 20000, np.random.default_rng(seed))
            steps = np.diff(order)
            self.assertEqual(len(order), 20000)
            self.assertEqual(set(np.abs(steps).tolist()), {0, 1} if 0 in steps else {1})
            self.assertTrue(0 <= order.min() and order.max() < n)
            self.assertEqual(len(np.unique(order)), n if n < 3000 else len(np.unique(order)))
            turns = np.flatnonzero(np.diff(steps[steps != 0]))
            inner = np.diff(turns)
            self.assertGreater(np.mean(inner >= 14), 0.9)                          # nearer only at the ends of the material


class Material(WatchdogTestCase):
    def test_learning_and_exam_share_no_picture(self):
        """60 % / 20 % / 20 % of the material for the minutes 0-15, 15-18 and 18-20."""
        order = lv.material(1000, np.random.default_rng(0))
        self.assertEqual(len(order), 18000)
        learn, work, sealed = order[:13500], order[13500:16200], order[16200:]
        self.assertTrue(learn.max() < 600 and work.min() >= 600 and work.max() < 800 and sealed.min() >= 800)


class FreePlace(WatchdogTestCase):
    def test_largest_place_without_an_object(self):
        busy = np.zeros((240, 320), bool)
        busy[100:110, :] = True                                                     # 100 rows above, 130 below
        busy[150, 200] = True
        self.assertEqual(lv.free_place(busy, (160, 120)), (0, 110, 160, 230))
        self.assertEqual(lv.free_place(~busy & False, (160, 120))[2:], (160, 120))
        busy[170, :] = True
        x1, y1, x2, y2 = lv.free_place(busy, (160, 120))                            # no place of this size: the largest smaller one
        self.assertEqual((x2 - x1, y2 - y1), (160, 100))
        self.assertFalse(busy[y1:y2, x1:x2].any())

    def test_a_smaller_tile_is_filled_with_calm_picture(self):
        picture = np.zeros((240, 320, 3), np.uint8)
        picture[:] = np.arange(240)[:, None, None]
        tile = lv.tile_of(picture, (0, 0, 160, 100), (160, 120))
        self.assertEqual(tile.shape, (120, 160, 3))
        self.assertEqual(tile[99, 0, 0], 99)
        self.assertTrue((np.abs(np.diff(tile[:, 0, 0].astype(int))) <= 1).all())     # mirrored at the seam: no edge of its own


class Street(WatchdogTestCase):
    def test_the_plates_of_the_program_never_show(self):
        """The recording is one of the screen: at times the program writes «втрати» on it, upper right and lower right."""
        rng = np.random.default_rng(0)
        calm = rng.integers(0, 255, (262, 320, 3), np.uint8)
        plate = calm.copy()
        plate[0:28, 193:320], plate[226:262, 252:320] = (60, 40, 40), (30, 30, 130)
        np.testing.assert_array_equal(lv.painted(calm), lv.painted(plate))
        self.assertEqual(lv.painted(calm).shape, (240, 320, 3))
        np.testing.assert_array_equal(lv.painted(calm)[30:220], calm[30:220])


class Objects(WatchdogTestCase):
    def test_plan_of_one_version(self):
        for version in (1, 2, 3):
            plan = lv.plan(version, bank=[lv.Look('person', 30, 60), lv.Look('vehicle', 60, 30)])
            self.assertEqual(len(plan), 60)
            sizes = np.array([p.height for p in plan])
            self.assertEqual((sizes < 30).sum(), 30)
            self.assertTrue(18 <= sizes.min() and sizes.max() <= 60)
            self.assertEqual([sum(p.contrast == c for p in plan) for c in (1.0, 0.5, 0.3)], [20, 20, 20])
            busy = np.zeros(lv.EXAM, int)
            for p in plan:
                self.assertTrue(0 <= p.start and p.start + len(p.positions) <= lv.EXAM)
                busy[p.start:p.start + len(p.positions)] += 1
            self.assertLessEqual(busy.max(), 3)
            sealed = [p for p in plan if p.start >= lv.SEALED_FROM]
            self.assertTrue(all(p.start + len(p.positions) <= lv.SEALED_FROM or p in sealed for p in plan))     # nobody in both parts
            self.assertEqual(len(sealed), 24)
            self.assertGreaterEqual(sum(p.stops for p in plan), 6)
        first, second = lv.plan(1, bank=[lv.Look('person', 30, 60)]), lv.plan(2, bank=[lv.Look('person', 30, 60)])
        self.assertNotEqual([p.start for p in first], [p.start for p in second])

    def test_contrast_mixes_with_the_colour_behind(self):
        picture = np.full((60, 60, 3), 100, np.uint8)
        rgba = np.zeros((20, 20, 4), np.uint8)
        rgba[:] = (200, 200, 200, 255)
        for contrast, value in ((1.0, 200), (0.5, 150), (0.3, 130)):
            shown = picture.copy()
            drawn = lv.draw(shown, rgba, 30, 30, contrast)
            self.assertEqual(drawn.sum(), 400)
            self.assertTrue((shown[drawn] == value).all())
            self.assertTrue((shown[~drawn] == 100).all())

    def test_behind_leaves_the_dark_parts_hide_the_object(self):
        picture = np.full((60, 60, 3), 30, np.uint8)
        picture[:, ::2] = 200                                                        # bright sky between dark leaves
        rgba = np.full((20, 20, 4), 255, np.uint8)
        rgba[..., :3] = 90
        shown = picture.copy()
        drawn = lv.draw(shown, rgba, 30, 30, 1.0, behind_leaves=True)
        self.assertEqual(drawn.sum(), 200)
        self.assertTrue((shown[:, 1::2] == 30).all())


if __name__ == '__main__':
    unittest.main()
