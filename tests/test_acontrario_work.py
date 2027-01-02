"""S22, section 6: the sums over the work data and the four targets."""
import unittest

import mkl_compat  # noqa: F401

from tests import WatchdogTestCase
from tools.acontrario import work


def score(false, shown):
    return {'false': [(1, i) for i in range(false)], 'shadow': [], 'objects': [{'id': str(i), 'shown': s, 'tta_s': .4} for i, s in enumerate(shown)]}


def scores(**rows):
    return {row: score(*each) for row, each in rows.items()}


class Targets(WatchdogTestCase):
    def results(self, **changed):
        out = {'shadow/cubicle': scores(A=(40, [1, 1]), E=(1, [1, 1]), G=(3, [1, 1])), 'S': scores(A=(100, []), E=(2, []), G=(2, [])),
               'S_v1': scores(A=(9, [1, 0]), E=(9, [1, 0]), G=(9, [0, 0])), 'hand': scores(A=(0, [1]), E=(0, [1]), G=(0, [1])),
               'light': scores(A=(50, []), E=(50, []), G=(0, []))}
        out.update(changed)
        return out

    def test_groups_are_counted_apart(self):
        sums = work.sums(self.results())
        self.assertEqual(sums['E'], {'false': 3, 'missed': {'CDnet': 0, 'pasted': 1, 'hands': 0}, 'objects': {'CDnet': 2, 'pasted': 2, 'hands': 1}, 'light': 50})

    def test_all_three_met(self):
        """Light is counted apart; false alerts of a piece with objects do not count, those of the clean one do."""
        self.assertEqual([t.met for t in work.targets(self.results())], [True, True, True])

    def test_each_one_can_fail(self):
        lost = work.targets(self.results(hand=scores(A=(0, [1]), E=(0, [0]), G=(0, [1]))))
        self.assertEqual([t.met for t in lost], [False, True, True])         # E loses 2 in all, as many as G
        one_video = work.targets(self.results(**{'shadow/cubicle': scores(A=(10, [1, 1]), E=(3, [1, 1]), G=(9, [1, 1]))}))
        self.assertEqual([t.met for t in one_video], [True, False, True])       # 3 of 10 on one video


if __name__ == '__main__':
    unittest.main()
