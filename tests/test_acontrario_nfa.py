"""S22, gate 4: the number of false alarms of a region and the one score made of it."""
import math
import unittest

import mkl_compat  # noqa: F401
import numpy as np
from scipy.special import gammaln, logsumexp

from tests import WatchdogTestCase
from tools.acontrario import nfa
from tools.acontrario.nfa import log_nfa, passes, score


class Nfa(WatchdogTestCase):
    def test_score_beats_the_limit_exactly_when_less_than_one_false_alarm_is_expected(self):
        rng = np.random.default_rng(1)
        both = 0
        for _ in range(1000):
            x_cells, y_cells = int(rng.integers(20, 120)), int(rng.integers(20, 90))
            logp = -rng.exponential(rng.uniform(0.5, 30), int(rng.integers(1, 200)))
            c_f = rng.uniform(0.5, 40)
            fewer = log_nfa(logp, x_cells, y_cells, c_f) < 0
            self.assertEqual(fewer, score(logp, x_cells, y_cells) > c_f)
            both += fewer
        self.assertTrue(100 < both < 900, both)                          # the 1000 cases hold many of either kind

    def test_what_a_cell_has_to_bring(self):
        """20 cells on a grid of 80 x 60: the mean -ln p at which the limit is reached (table of the task)."""
        for c_f, wanted in ((1, 2.0), (2, 4.1), (35, 71.5), (91, 186)):
            reached = np.full(20, -wanted)
            with self.subTest(c_f=c_f):
                self.assertAlmostEqual(score(reached, 80, 60) / c_f, 1, delta=0.03)

    def test_written_out_by_hand(self):
        """One cell, p = e^-10, grid 10 x 10: NFA = 10^4 * 0.317 * 4.06 * e^-10."""
        self.assertAlmostEqual(log_nfa(np.array([-10.0]), 10, 10, 1), math.log(1e4 * 0.317 * 4.06) - 10, places=9)

    def test_three_of_the_last_five(self):
        self.assertFalse(passes([9, 9], 3))
        self.assertTrue(passes([9, 0, 9, 0, 9], 3))
        self.assertFalse(passes([9, 9, 9, 0, 0, 0], 3))                  # the first ones are forgotten
        self.assertFalse(passes([3, 3, 3], 3))                           # above the limit, not on it


class Tail(WatchdogTestCase):
    """The product of n chances is small for every large blob, strange or not; how rare such a product is has to be asked."""

    def test_never_rarer_than_it_is(self):
        """Exact: minus the sum of ln p of n cells follows a gamma law."""
        for n in (1, 5, 30, 300):
            for per_cell in (1.2, 2, 5, 20):
                j = np.arange(n)                                              # fewer than n arrivals in the time n * per_cell
                exact = n * per_cell - logsumexp(j * np.log(n * per_cell) - gammaln(j + 1))
                got = nfa.tail(n * per_cell, n)
                self.assertLessEqual(got, exact + 1e-9)
                self.assertGreater(got, exact - np.log(n + 1) - 3.5)

    def test_usual_cells_are_no_evidence_at_any_size(self):
        np.testing.assert_allclose(nfa.tail(np.array([5., 200., .4]), np.array([5, 200, 1])), 0)
        self.assertGreater(nfa.score(np.full(200, -1.), 80, 60), .6)             # the product alone calls that strange


if __name__ == '__main__':
    unittest.main()
