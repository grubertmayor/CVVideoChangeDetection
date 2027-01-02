"""One dictionary of Gaussians for the whole picture, own weights for every cell: density and p-value (Bou et al. 2025, eq. 4-11)."""
import numpy as np

from tools.acontrario.tail import log_q


def log_sum(values):
    """ln of the sum of exp(values) along the last axis."""
    top = values.max(-1, keepdims=True)
    return np.log(np.exp(values - top).sum(-1)) + top[..., 0]


def spread_out(points):
    """n x (products of two numbers, the numbers, 1): a squared distance to any Gaussian is a linear function of this."""
    points = np.asarray(points, float)
    first, second = np.triu_indices(points.shape[1])
    return np.hstack([points[:, first] * points[:, second], points, np.ones((len(points), 1))])


def gathered(sums, dim):
    """(mass, sum of points, sum of products) per Gaussian out of a K x columns-of-``spread_out`` table."""
    pairs = dim * (dim + 1) // 2
    first, second = np.triu_indices(dim)
    square = np.empty((len(sums), dim, dim))
    square[:, first, second] = square[:, second, first] = sums[:, :pairs]
    return sums[:, -1], sums[:, pairs:-1], square


class Gaussians:
    """K Gaussians: ``mu`` K x d, ``cov`` K x d x d. Points are n x d, ``logw`` n x K: ln of the weights at each point's cell."""

    def __init__(self, mu, cov):
        self.mu, self.cov = np.asarray(mu, float), np.asarray(cov, float)
        self.count, self.dim = self.mu.shape
        root = np.linalg.inv(np.linalg.cholesky(self.cov))
        self.const = -2 * np.log(np.einsum('kii->ki', root)).sum(1) + self.dim * np.log(2 * np.pi)
        inverse = root.transpose(0, 2, 1) @ root
        first, second = np.triu_indices(self.dim)
        pull = np.einsum('kij,kj->ki', inverse, self.mu)
        self._form = np.hstack([inverse[:, first, second] * np.where(first == second, 1, 2), -2 * pull,
                                np.einsum('ki,ki->k', pull, self.mu)[:, None]]).T

    def distances(self, points, spread=None):
        """Squared Mahalanobis distances, n x K."""
        return np.maximum((spread_out(points) if spread is None else spread) @ self._form, 0)

    def log_density(self, points, logw):
        return log_sum(logw - .5 * (self.distances(points) + self.const))

    def log_pvalue(self, points, logw):
        """ln of the upper bound of P(a point of this mixture is less probable than this one)."""
        logp = self.log_density(points, logw)
        r2 = np.maximum(0, -2 * logp[:, None] + 2 * logw - self.const)
        return np.minimum(0, log_sum(logw + log_q(r2, self.dim)))
