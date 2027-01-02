"""S22, gate 2: the p-value of a point under a mixture of Gaussians."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np
from scipy.stats import chi2, multivariate_normal

from tests import WatchdogTestCase
from tools.acontrario.mixture import Gaussians


def drawn(rng, count, dim):
    """(means, covariances) of ``count`` Gaussians near enough to overlap."""
    turn = rng.normal(size=(count, dim, dim))
    return rng.normal(0, 2, (count, dim)), np.einsum('kij,klj->kil', turn, turn) / dim + 0.3 * np.eye(dim)


class PValue(WatchdogTestCase):
    def test_one_gaussian_is_the_chi_square_tail(self):
        rng = np.random.default_rng(1)
        for d in (2, 3, 6):
            mu, cov = drawn(rng, 1, d)
            points = rng.multivariate_normal(mu[0], 4 * cov[0], 500)
            far = points - mu[0]
            r2 = np.einsum('ni,ij,nj->n', far, np.linalg.inv(cov[0]), far)
            got = Gaussians(mu, cov).log_pvalue(points, np.zeros((500, 1)))
            np.testing.assert_allclose(got, chi2.logsf(r2, d), atol=1e-8)

    def test_density_equals_scipy(self):
        rng = np.random.default_rng(2)
        mu, cov = drawn(rng, 3, 4)
        weights, points = np.array([0.2, 0.5, 0.3]), rng.normal(0, 3, (50, 4))
        wanted = sum(w * multivariate_normal(m, c).pdf(points) for w, m, c in zip(weights, mu, cov))
        np.testing.assert_allclose(Gaussians(mu, cov).log_density(points, np.log(weights)[None]), np.log(wanted), atol=1e-9)

    def test_an_upper_bound_of_the_exact_value(self):
        """Exact: the share of 400 000 random points of the mixture that are less probable than this one."""
        rng = np.random.default_rng(3)
        weights = np.array([0.4, 0.3, 0.2, 0.1])
        mu, cov = drawn(rng, 4, 3)
        mixture, logw = Gaussians(mu, cov), np.log(weights)[None]
        which = rng.choice(4, 400000, p=weights)
        cloud = mu[which] + np.einsum('nij,nj->ni', np.linalg.cholesky(cov)[which], rng.normal(size=(400000, 3)))
        density = np.sort(mixture.log_density(cloud, logw))
        points = cloud[:2000]
        exact = np.searchsorted(density, mixture.log_density(points, logw), side='right') / 400000
        seen = exact > 1e-3
        ratio = np.exp(mixture.log_pvalue(points[seen], np.repeat(logw, seen.sum(), 0))) / exact[seen]
        chance = 3.5 * np.sqrt((1 - exact[seen]) / exact[seen] / 400000)
        self.assertGreater(seen.sum(), 200)
        self.assertGreaterEqual((ratio - 1 + chance).min(), 0)            # never below it, but for the chance in the draw
        self.assertLess(np.median(ratio), 1.3)
        print('\ngate 2: p-value / exact value {:.2f} ... {:.2f}, median {:.2f}'.format(ratio.min(), ratio.max(), np.median(ratio)))

    def test_far_away_stays_finite(self):
        mu, cov = drawn(np.random.default_rng(4), 5, 6)
        got = Gaussians(mu, cov).log_pvalue(np.full((1, 6), 1e4), np.log(np.full((1, 5), 0.2)))
        self.assertTrue(np.isfinite(got).all() and got[0] < -1e5)


if __name__ == '__main__':
    unittest.main()
