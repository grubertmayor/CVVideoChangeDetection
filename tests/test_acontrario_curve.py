"""The curve of the learning time: time to peak, strength of a track, headroom."""
import unittest

import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import curve
from tools.acontrario.bare import Sights


def sights(tracks):
    """Sights of tracks of so many frames, one after another."""
    number = np.concatenate([np.full(count, track) for track, count in tracks.items()])
    total = len(number)
    return Sights(np.arange(total), number, np.tile([0, 0, 8, 8], (total, 1)), np.full(total, 64), np.arange(total + 1), np.zeros(total, int), 15.0, (1, 1), total)


class Peak(WatchdogTestCase):
    def test_from_there_on_for_all_longer_times(self):
        points = {5: (9, {'a'}), 15: (1, set()), 30: (4, set()), 60: (1, set()), 120: (0, set()), 240: (1, set())}
        self.assertEqual(curve.time_to_peak(points), 60)                     # 15 s is as good, but 30 s is worse again

    def test_an_object_more_is_no_peak(self):
        self.assertEqual(curve.time_to_peak({5: (0, {'a', 'b'}), 15: (1, {'a'}), 30: (1, {'a'})}), 15)
        self.assertEqual(curve.time_to_peak({5: (0, {'b'}), 15: (1, {'a'}), 30: (0, {'a'})}), 15)       # another one is missed
        self.assertIsNone(curve.time_to_peak({5: (0, set()), 15: (5, {'a'})}))                          # it got worse with time


class Tile(WatchdogTestCase):
    def test_where_the_middle_of_the_box_lies(self):
        self.assertEqual([curve.tile([x, y, x + 20, y + 40]) for x, y in ((10, 10), (200, 10), (10, 150), (200, 150), (155, 10))],
                         ['branches', 'snow', 'water', 'fountain', 'snow'])


class Strength(WatchdogTestCase):
    def test_three_of_five(self):
        found = sights({1: 6, 2: 5, 3: 2})
        x = np.array([1., 9., 2., 3., 9., .5, 4., 1., 1., 5., 6., 7., 8.])
        self.assertEqual(curve.strength(found, x), {1: 3., 2: 4., 3: -np.inf})     # two sights alone prove nothing

    def test_headroom(self):
        self.assertEqual(curve.headroom(2., .5), 4.)
        self.assertEqual(curve.headroom(2., -np.inf), np.inf)               # a calm scene: no noise at all


if __name__ == '__main__':
    unittest.main()
