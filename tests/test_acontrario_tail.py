"""S22, gate 1: the tail of the chi-square distribution in logarithms."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np
from scipy.stats import chi2

from tests import WatchdogTestCase
from tools.acontrario.tail import log_q


class Tail(WatchdogTestCase):
    def test_equals_scipy_for_every_dimension(self):
        r2 = np.concatenate([np.linspace(0.1, 200, 4000), np.geomspace(0.1, 200, 500)])
        for d in range(1, 17):
            with self.subTest(d=d):
                self.assertLess(np.abs(log_q(r2, d) - chi2.logsf(r2, d)).max(), 1e-10)

    def test_stays_finite_where_scipy_gives_up(self):
        self.assertEqual(chi2.logsf(1e5, 6), -np.inf)
        self.assertAlmostEqual(float(log_q(1e5, 6)), -49979.05, places=2)

    def test_nothing_is_certain_at_the_centre(self):
        for d in (1, 2, 5, 6):
            self.assertEqual(float(log_q(0.0, d)), 0.0)

    def test_keeps_the_shape(self):
        self.assertEqual(log_q(np.ones((3, 4)), 6).shape, (3, 4))


if __name__ == '__main__':
    unittest.main()
