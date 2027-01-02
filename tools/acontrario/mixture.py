"""One dictionary of Gaussians for the whole picture, own weights for every cell: density and p-value (Bou et al. 2025, eq. 4-11)."""
import numpy as np
from scipy.special import logsumexp

from tools.acontrario.tail import log_q


class Gaussians:
    """K Gaussians: ``mu`` K x d, ``cov`` K x d x d. Points are n x d, ``logw`` n x K: ln of the weights at each point's cell."""

    def __init__(self, mu, cov):
        self.mu, self.cov = np.asarray(mu, float), np.asarray(cov, float)
        self.count, self.dim = self.mu.shape
        root = np.linalg.inv(np.linalg.cholesky(self.cov))
        logdet = -2 * np.log(np.einsum('kii->ki', root)).sum(1)
        self.const = logdet + self.dim * np.log(2 * np.pi)
        self._turn = root.transpose(2, 0, 1).reshape(self.dim, -1)         # all K projections in one product
        self._shift = np.einsum('kij,kj->ki', root, self.mu).ravel()

    def distances(self, points):
        """Squared Mahalanobis distances, n x K."""
        far = np.asarray(points, float) @ self._turn - self._shift
        return np.einsum('nki,nki->nk', *(far.reshape(len(far), self.count, self.dim),) * 2)

    def log_density(self, points, logw):
        return logsumexp(logw - .5 * (self.distances(points) + self.const), axis=1)

    def log_pvalue(self, points, logw):
        """ln of the upper bound of P(a point of this mixture is less probable than this one)."""
        logp = self.log_density(points, logw)
        r2 = np.maximum(0, -2 * logp[:, None] + 2 * logw - self.const)
        return np.minimum(0, logsumexp(logw + log_q(r2, self.dim), axis=1))
