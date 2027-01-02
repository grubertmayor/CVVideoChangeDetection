"""ln of the chi-square tail: how improbable is a point this far from the centre of a Gaussian (Bou et al. 2025, eq. 9, 10)."""
import numpy as np
from scipy.special import gammaln, log_ndtr, logsumexp


def log_q(r2, d):
    """ln P(chi-square with ``d`` degrees of freedom > r2); finite for every r2."""
    x = np.maximum(np.asarray(r2, float), 0) / 2
    if d % 2 == 0:
        total = np.ones_like(x)                          # 1 + x + x^2/2! + ..., from the inside out
        for j in range(d // 2 - 1, 0, -1):
            total = 1 + total * x / j
        return np.minimum(0, np.log(total) - x)
    out = np.log(2) + log_ndtr(-np.sqrt(2 * x))
    if d > 1:
        j = np.arange(1, (d - 1) // 2 + 1)
        lx = np.log(np.maximum(x, 1e-300))[..., None]
        out = np.logaddexp(out, -x + logsumexp((j - .5) * lx - gammaln(j + .5), axis=-1))
    return np.minimum(0, out)
