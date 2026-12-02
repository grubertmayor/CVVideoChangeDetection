"""Selection rule for optimization candidates (B2) and its scalar form.

Lexicographic order:
 1) p95 <= HARD_P95_MS (absolute cap; above it a candidate never wins);
 2) fewest required misses;
 3) most weighted desired detections (bird approaching 2, passing 1);
 4) p95 <= SOFT_P95_MS preferred: a slower candidate wins only when it is
    strictly better in 2) or 3), never on false alarms or speed of alerts;
 5) fewest false alarms per hour on real backgrounds, then on synthetic ones;
 6) lowest time-to-alert p90.

The tuple in selection_key() is exactly this order (step 4 sits between 3
and 5).  scalar_score() packs the same tuple into one Python int (exact,
no float rounding), higher is better:

  score = -misses        * 10^19
          + desired      * 10^15
          - over_soft    * 10^14
          - fa_real_q    * 10^9     fa_real in 0.1/h units, capped at 99 999
          - fa_synth_q   * 10^4     fa_synth in 0.1/h units, capped at 99 999
          - tta_q                   tta p90 in 10 ms units, capped at 9 999
  over the hard cap: score = -10^24 - round(p95 * 1000).

misses and desired are capped at 9 999.  Within one quantum (0.1 FA/h,
10 ms) the score treats candidates as tied; selection_key() does not.
An undefined (NaN) or infinite metric ranks worst: no alert means no
time-to-alert, and that must never look fast.
"""

import math
from dataclasses import dataclass

HARD_P95_MS = 40.0
SOFT_P95_MS = 30.0
DESIRED_WEIGHTS = {'bird_approaching': 2, 'bird_passing': 1}


@dataclass
class Metrics:
    name: str = ''
    p95_ms: float = 0.0
    required_misses: int = 0
    desired_weighted: float = 0.0
    fa_per_hour_real: float = 0.0
    fa_per_hour_synthetic: float = 0.0
    tta_p90_ms: float = 0.0


def feasible(metrics):
    return math.isfinite(metrics.p95_ms) and metrics.p95_ms <= HARD_P95_MS


def _worst_if_undefined(value):
    """NaN or infinity (e.g. no alert, so no time-to-alert) ranks worst."""
    value = float(value)
    return value if math.isfinite(value) else math.inf


def selection_key(metrics):
    """Smaller is better; infeasible candidates sort after all feasible ones,
    among themselves by p95 only."""
    if not feasible(metrics):
        return (1, _worst_if_undefined(metrics.p95_ms))
    return (
        0,
        metrics.required_misses,
        -metrics.desired_weighted,
        0 if metrics.p95_ms <= SOFT_P95_MS else 1,
        _worst_if_undefined(metrics.fa_per_hour_real),
        _worst_if_undefined(metrics.fa_per_hour_synthetic),
        _worst_if_undefined(metrics.tta_p90_ms),
    )


def select_best(candidates):
    """The winning candidate, or None when no candidate meets the hard cap."""
    feasible_ones = [candidate for candidate in candidates if feasible(candidate)]
    if not feasible_ones:
        return None
    return min(feasible_ones, key=selection_key)


def _quantize(value, unit, cap):
    value = float(value)
    if not math.isfinite(value):
        return cap
    return min(int(round(max(0.0, value) / unit)), cap)


def scalar_score(metrics):
    if not feasible(metrics):
        return -10 ** 24 - _quantize(metrics.p95_ms, 0.001, 10 ** 9)
    misses = min(int(metrics.required_misses), 9999)
    desired = min(int(round(metrics.desired_weighted)), 9999)
    over_soft = 0 if metrics.p95_ms <= SOFT_P95_MS else 1
    return (
        -misses * 10 ** 19
        + desired * 10 ** 15
        - over_soft * 10 ** 14
        - _quantize(metrics.fa_per_hour_real, 0.1, 99999) * 10 ** 9
        - _quantize(metrics.fa_per_hour_synthetic, 0.1, 99999) * 10 ** 4
        - _quantize(metrics.tta_p90_ms, 10.0, 9999)
    )
