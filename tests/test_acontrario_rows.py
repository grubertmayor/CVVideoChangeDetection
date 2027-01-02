"""S22: what each row of the table alerts on, from the same scores."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import rank_cusum, rows
from tools.acontrario.bare import Sights
from tools.acontrario.scene import LEVELS, SceneOptions, Seen

H = rank_cusum.limits()


def track(x, rank, middle=0.6, known=200, number=1, first=100, tail=0.6):
    """(Sights, Seen) of one track seen in every frame."""
    n = len(x)
    sights = Sights(np.arange(first, first + n), np.full(n, number), np.tile([10, 10, 30, 30], (n, 1)), np.full(n, 400), np.arange(n + 1),
                    np.zeros((n, 2), int), 15.0, (60, 80), first + n)
    return sights, Seen(np.array(x, float), np.array(rank, float), np.tile([middle, tail, tail, tail], (n, 1)), np.full(n, known))


def alerts(x, rank, rule=rows.Rule(), factor=1.0, **about):
    """{row: number of the sight (from 1) that alerts}"""
    sights, seen = track(x, rank, **about)
    return {name: found.get(1) and found[1] - 99 for name, found in rows.decide(sights, seen, rule, factor).items()}


class Rows(WatchdogTestCase):
    def test_a_strange_lasting_track_alerts_everywhere(self):
        got = alerts([10] * 30, [1] * 30)
        self.assertEqual(got, {'A': 3, 'A15': 15, 'B': 3, 'C': 3, 'D': 3, 'E': 3})

    def test_usual_leaves_alert_only_in_the_bare_rows(self):
        ranks = np.tile([0.2, 0.9, 0.5, 0.4], 10)
        self.assertEqual(alerts([0.6] * 40, ranks), {'A': 3, 'A15': 15, 'B': None, 'C': None, 'D': None, 'E': None})

    def test_weak_but_lasting_evidence_passes_the_soft_form_only(self):
        """Never above c_f = 3, but stranger than all the noise: C grows by 1 - k and passes 2 h at the first T where T (1 - k) > 2 h_T."""
        needed = next(t for t in range(1, 99) if t * (1 - rank_cusum.K) > 2 * H[min(t, 24) - 1])
        got = alerts([2.0] * 40, [1] * 40)
        self.assertEqual((got['B'], got['D'], got['E']), (None, None, needed))
        self.assertEqual(got['C'], 3)
        self.assertEqual(alerts([2.0] * 40, [1] * 40, rows.Rule(soft=1.0))['E'], 3)

    def test_the_veto_needs_both(self):
        got = alerts([10] * 30, [0.5] * 30)                              # strange by chance's measure, usual for this place
        self.assertEqual((got['B'], got['C'], got['D'], got['E']), (3, None, None, None))

    def test_limit_follows_the_median_of_the_noise(self):
        self.assertEqual(alerts([5] * 9, [1] * 9, middle=0.6)['B'], 3)                     # c_f = 3
        self.assertIsNone(alerts([5] * 9, [1] * 9, middle=1.1)['B'])                       # c_f = 5.5
        self.assertEqual(alerts([5] * 9, [1] * 9, rows.Rule(factor=3), middle=1.1)['B'], 3)
        self.assertEqual(alerts([5] * 9, [1] * 9, middle=1.1, known=99)['B'], 3)           # too little noise so far: 3

    def test_limit_may_follow_a_higher_part_of_the_noise(self):
        """Shadows: half of the noise is weak, the rest is not. c_f = 1.5 x the 80 % quantile = 3, not 1.5 x the median."""
        rule = rows.Rule(factor=1.5, level=.8, scene=SceneOptions(limit_range=(.3, 6)))
        self.assertIsNone(alerts([2.9] * 9, [1] * 9, rule, middle=0.4, tail=2.0)['B'])
        self.assertEqual(alerts([3.1] * 9, [1] * 9, rule, middle=0.4, tail=2.0)['B'], 3)

    def test_three_of_the_last_five(self):
        self.assertEqual(alerts([9, 0, 9, 0, 9, 0], [1] * 6)['B'], 5)
        self.assertIsNone(alerts([9, 0, 0, 9, 0, 0, 9, 0], [1] * 8)['B'])

    def test_phases(self):
        nan = np.nan
        self.assertEqual(alerts([nan] * 9, [nan] * 9, known=0), {'A': 3, 'A15': None, 'B': 3, 'C': 3, 'D': 3, 'E': 3})  # no model
        young = alerts([10] * 9, [0.5] * 9, known=19)                    # a model, nearly no noise: a contrario alone
        self.assertEqual((young['B'], young['D'], young['E']), (3, 3, 3))
        self.assertIsNone(alerts([1] * 40, [1] * 40, known=19)['E'])

    def test_row_f_waits_for_the_proof_of_motion(self):
        sights, seen = track([10] * 30, [1] * 30)
        for proof, frame in (({1: 90}, 102), ({1: 110}, 110), ({}, None)):
            self.assertEqual(rows.decide(sights, seen, rows.Rule(), 1.0, ('F',), proof)['F'].get(1), frame)

    def test_factor_raises_every_limit(self):
        got = alerts([10] * 60, [1] * 60, factor=2.0)
        needed = next(t for t in range(1, 99) if t * (1 - rank_cusum.K) > 2 * H[min(t, 24) - 1])
        self.assertEqual((got['C'], got['D']), (needed, needed))


class Seconds(WatchdogTestCase):
    def test_of_every_phase(self):
        """300 frames at 15 a second: a blob per frame, a model from frame 75 on, 20 noise sights from frame 150 on."""
        frames = np.arange(300)
        given = Sights(frames, frames, np.tile([10, 10, 30, 50], (300, 1)), np.ones(300, int), np.arange(301), np.zeros((300, 2), int),
                            15.0, (60, 80), 300)
        seen = Seen(np.where(frames < 75, np.nan, 1.), np.full(300, .5), np.ones((300, len(LEVELS))), np.where(frames < 150, 3, 20))
        self.assertEqual(rows.phases(given, seen, rows.Rule()), {'no model': 5.0, 'little noise': 5.0, 'full': 10.0})
        self.assertEqual(rows.phases(given, seen, rows.Rule(least=50)), {'no model': 5.0, 'little noise': 15.0, 'full': 0.0})


class NoiseFactor(WatchdogTestCase):
    def test_from_the_noise_tracks_known_by_then(self):
        """Ten tracks of 4 sights with ranks of 0.9 ... and one that walked through with ranks of 1."""
        parts = []
        for number in range(30):
            rank = np.full(6, 0.60 + 0.01 * number)
            parts.append(track([1] * 6, rank, number=number, first=30 + 2 * number))
        box = np.array([(20 * i, 10, 20 * i + 10, 20) for i in range(8)])
        walker = track([9] * 8, [1] * 8, number=99, first=90)
        walker[0].box[:] = box
        parts.append(walker)
        sights = Sights(*(np.concatenate([getattr(s, name) for s, _ in parts]) for name in ('frame', 'track', 'box', 'area')),
                        np.arange(sum(len(s) for s, _ in parts) + 1), np.zeros((188, 2), int), 15.0, (60, 80), 1000)
        seen = Seen(*(np.concatenate([getattr(s, name) for _, s in parts]) for name in ('x', 'rank', 'noise', 'known')))
        order = np.argsort(sights.frame, kind='stable')
        sights = Sights(sights.frame[order], sights.track[order], sights.box[order], sights.area[order], sights.begin, sights.cells, 15.0, (60, 80), 1000)
        seen = Seen(*(getattr(seen, name)[order] for name in ('x', 'rank', 'noise', 'known')))
        rule = rows.Rule(ratio=1.5)
        worst = [max(t * (r - rank_cusum.K) / H[t - 1] for t in range(1, 7)) for r in 0.60 + 0.01 * np.arange(30)]
        factor = rows.noise_factor(sights, seen, rule, at=[0, 60])
        self.assertEqual(factor[0], 1)                                   # nothing known yet
        self.assertAlmostEqual(factor[1], max(1, 1.5 * np.quantile(worst, 0.8)), places=6)


if __name__ == '__main__':
    unittest.main()
