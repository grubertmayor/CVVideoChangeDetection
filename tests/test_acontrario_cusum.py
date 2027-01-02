"""S22, gate 5: CUSUM of ranks with a limit for every sprint length (Lang, Zoubir 2015)."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import rank_cusum as rc

SHORT_LIMITS = (0.415, 0.784, 1.074, 1.305, 1.496, 1.658, 1.805, 1.934)          # 1 alarm in 200 sights, table of the task
LONG_LIMITS = (0.42, 0.83, 1.21, 1.56, 1.86, 2.11, 2.34, 2.57)                   # 1 in 20 000


def first_alarm(x, limits):
    """Number of the value (from 1) at which the plain procedure of the paper alerts, else None."""
    c, t = rc.cusum(rc.sequential_ranks(x), rc.K)
    over = np.flatnonzero(rc.over(c, t, limits))
    return int(over[0]) + 1 if len(over) else None


def correlated(rng, count, rho):
    """Normal values whose neighbours correlate by ``rho``."""
    out = rng.normal(size=count)
    for i in range(1, count):
        out[i] = rho * out[i - 1] + np.sqrt(1 - rho * rho) * out[i]
    return out


class RankCusum(WatchdogTestCase):
    def test_by_hand(self):
        c, t = rc.cusum(np.array([0.9, 0.7, 0.1, 0.1, 0.8]), 0.5)
        np.testing.assert_allclose(c, [0.4, 0.6, 0.2, 0, 0.3])
        self.assertEqual(t.tolist(), [1, 2, 3, 0, 1])

    def test_sequential_ranks_by_hand(self):
        np.testing.assert_allclose(rc.sequential_ranks(np.array([5.0, 7, 6, 1])), [1 / 2, 2 / 3, 2 / 4, 1 / 5])

    def test_reference_value_for_a_mean_sprint_of_six(self):
        self.assertAlmostEqual(rc.reference_value(6), 0.5825, delta=0.001)

    def test_limits_for_one_alarm_in_200(self):
        np.testing.assert_allclose(rc.limits(rc.K, 200, 8), SHORT_LIMITS, atol=0.005)

    def test_limits_for_one_alarm_in_20000(self):
        got = rc.limits(rc.K, 20000, 24)
        np.testing.assert_allclose(got[:8], LONG_LIMITS, atol=0.02)          # drawn by the reviewer, here computed
        self.assertAlmostEqual(got[23], 4.56, delta=0.1)
        self.assertTrue((np.diff(got) >= 0).all())

    def test_beyond_the_last_length_the_last_limit_stays(self):
        limits = np.array([1.0, 2.0])
        self.assertEqual(rc.over(np.array([1.5, 1.5, 2.5, 0.0]), np.array([1, 2, 9, 0]), limits).tolist(), [True, False, True, False])

    def test_run_without_a_change_and_delay_of_the_paper(self):
        rng = np.random.default_rng(5)
        limits = np.array(SHORT_LIMITS)
        quiet = [first_alarm(rng.normal(size=500), limits) or 500 for _ in range(1000)]
        self.assertAlmostEqual(np.mean(quiet), 298, delta=18)            # chance of the mean of 1000 runs: 6
        found = {}
        for restart in (100, 150):
            shifted = [first_alarm(np.r_[rng.normal(size=20), rng.normal(1, 1, restart - 20)], limits) for _ in range(1000)]
            found[restart] = np.mean([n - 20 for n in shifted if n and n > 20])
            self.assertTrue(15.5 < found[restart] < 18.5, found)
        print('\ngate 5: mean run {:.0f}; delay {:.1f} (restart 100), {:.1f} (150)'.format(np.mean(quiet), found[100], found[150]))

    def test_dependent_values_alert_far_too_often(self):
        """Why the limits have to come from real noise tracks: neighbours alike, and the run is 4 and 6 times shorter."""
        rng, limits, runs = np.random.default_rng(6), np.array(SHORT_LIMITS), {}
        for rho, wanted in ((0.5, 81), (0.8, 49)):
            runs[rho] = np.mean([first_alarm(correlated(rng, 500, rho), limits) or 500 for _ in range(600)])
            self.assertAlmostEqual(runs[rho], wanted, delta=0.15 * wanted)
        print('\ngate 5: mean run with correlation 0.5 / 0.8: {:.0f} / {:.0f}'.format(*runs.values()))


if __name__ == '__main__':
    unittest.main()
