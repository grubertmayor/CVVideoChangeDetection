"""S15 D5: a box around more than half of the picture shows nobody where the object is."""

import unittest

from tests import WatchdogTestCase

from tools import missed, track_bench

PICTURE = (320, 240)
PERSON = (100, 50, 120, 110)


class WholePictureBoxTests(WatchdogTestCase):
    GT = {'objects': {'20': [[*PERSON, 'c1'], [10, 10, 300, 200, 'bus']]}}

    def test_a_box_over_half_the_picture_covers_nobody_small(self):
        self.assertTrue(missed.covers((60, 20, 200, 200), PERSON, PICTURE))                 # 33 % of the picture
        self.assertFalse(missed.covers((0, 0, 320, 130), PERSON, PICTURE))                  # 54 %
        self.assertFalse(missed.covers((-200, 0, 320, 240), PERSON, PICTURE))

    def test_only_what_is_inside_the_picture_counts(self):
        self.assertTrue(missed.covers((-400, 20, 130, 200), PERSON, PICTURE))               # 130 x 180 px of it: 30 %

    def test_a_bus_that_fills_the_picture_is_found_by_a_large_box(self):
        self.assertTrue(missed.covers((0, 0, 320, 220), (10, 10, 300, 200), PICTURE))
        self.assertEqual(missed.covered_objects([(20, 1, (0, 0, 320, 220))], self.GT, picture=PICTURE), {'bus'})

    def test_without_the_size_of_the_picture_nothing_changes(self):
        self.assertTrue(missed.covers((0, 0, 320, 240), PERSON))
        self.assertEqual(missed.covered_objects([(20, 1, (0, 0, 320, 240))], self.GT), {'c1', 'bus'})

    def test_the_tracker_bench_uses_it(self):
        truth = [[(0, 200, 100, 240, 220, 1.0)] for _ in range(20)]                         # 640 px; boxes are in 320 px
        steps = [(i, [(0, 0, 320, 235)], [3], [3] if i == 0 else []) for i in range(20)]
        row = track_bench.score(steps, truth, {'name': 'one', 'seed': 0, 'fps': 16, 'objects': 1})
        self.assertEqual([o['shown'] for o in row['objects']], [False])


if __name__ == '__main__':
    unittest.main()
