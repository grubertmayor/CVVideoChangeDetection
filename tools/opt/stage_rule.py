"""Stage-1 selection rule (lexicographic with tolerances).

Criteria in order; values within the tolerance of the best count as a tie
and fall to the next criterion:
  1) max required object-level detections (tie: 1 object or 1 % recall);
  2) max weighted desired detections (tie: 1 point or 1 % of the maximum);
  3) min LARGE false components per minute (tie: 1 component over the
     evaluated minutes or 1 % relative) [ПРИПУЩЕННЯ];
  4) max object-frame coverage (tie: 1 % absolute);
  5) min SMALL false components per minute (tie as in 3);
  6) faster (model + blur p95).
A candidate may carry ``worst`` (the summary of its worst one-step
neighbour); then ties after 5) prefer the best worst neighbour under 1)-5)
(stability, stage 2) before speed.
Speed: p95 <= PREFERRED_P95_MS is preferred; a slower candidate wins only if
strictly better than the best preferred one in 1) or 2); never above
HARD_P95_MS.  A candidate whose cost is not measured yet (None) counts as
preferred.
"""

import math
from dataclasses import dataclass
from typing import Optional

from tools.opt.objective import HARD_P95_MS

PREFERRED_P95_MS = 25.0
TOLERANCE_SHARE = 0.01


@dataclass(eq=False)          # identity: two candidates may carry equal metrics
class Candidate:
    name: str
    summary: dict
    p95: Optional[float] = None
    worst: Optional[dict] = None      # worst one-step neighbour's summary (stability tie-break)


def _value(summary, key, default):
    value = summary.get(key)
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return default
    return float(value)


def _criteria(summary):
    """(value, higher is better, tolerance) per criterion."""
    minutes = max(_value(summary, 'minutes', 0.0), 1e-9)
    large = _value(summary, 'large_per_min', math.inf)
    small = _value(summary, 'small_per_min', math.inf)
    return (
        (_value(summary, 'required_detected', -math.inf), True,
         max(1.0, TOLERANCE_SHARE * _value(summary, 'required_total', 0.0))),
        (_value(summary, 'desired_weighted', -math.inf), True,
         max(1.0, TOLERANCE_SHARE * _value(summary, 'desired_weighted_max', 0.0))),
        (large, False, max(1.0 / minutes, TOLERANCE_SHARE * large if math.isfinite(large) else 0.0)),
        (_value(summary, 'coverage', -math.inf), True, TOLERANCE_SHARE),
        (small, False, max(1.0 / minutes, TOLERANCE_SHARE * small if math.isfinite(small) else 0.0)),
    )


def _ties(pool, summary_of, criteria=range(5)):
    """Keep the candidates tied with the best under each criterion in turn."""
    for index in criteria:
        if len(pool) <= 1:
            break
        values = [(_criteria(summary_of(c))[index], c) for c in pool]
        best_value, higher, tolerance = max((v for v, _ in values), key=lambda v: v[0] if v[1] else -v[0])
        pool = [c for (value, _, _), c in values if abs(value - best_value) <= tolerance
                or (math.isinf(value) and value == best_value)]
    return pool


def _chain(candidates):
    """Filter by each criterion keeping ties with the best; then the best
    worst neighbour (when given); then fastest."""
    pool = _ties(list(candidates), lambda c: c.summary)
    if len(pool) > 1 and all(c.worst is not None for c in pool):
        pool = _ties(pool, lambda c: c.worst)
    pool.sort(key=lambda c: (c.p95 if c.p95 is not None else 0.0, c.name))
    return pool[0] if pool else None


def _strictly_better(slow, fast):
    """slow beats fast beyond tolerance in 1), or ties 1) and beats in 2)."""
    (s1, _, _), (s2, _, _) = _criteria(slow.summary)[:2]
    (f1, _, t1), (f2, _, t2) = _criteria(fast.summary)[:2]
    if s1 > f1 + t1:
        return True
    return abs(s1 - f1) <= t1 and s2 > f2 + t2


def select_best(candidates):
    allowed = [c for c in candidates if c.p95 is None or c.p95 <= HARD_P95_MS]
    fast = [c for c in allowed if c.p95 is None or c.p95 <= PREFERRED_P95_MS]
    slow = [c for c in allowed if c not in fast]
    best_fast = _chain(fast)
    if best_fast is None:
        return _chain(slow)
    winners = [c for c in slow if _strictly_better(c, best_fast)]
    return _chain(winners) if winners else best_fast


def rank(candidates, k=3):
    """Top k by repeated selection (each pick removed before the next)."""
    remaining = list(candidates)
    ranked = []
    while remaining and len(ranked) < k:
        best = select_best(remaining)
        if best is None:
            break
        ranked.append(best)
        remaining.remove(best)
    return ranked
