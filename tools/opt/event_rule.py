"""Selection rule for stages 4 and 5 (event level, fixed, applied automatically).

1. Hard limit on the MEASURED whole-pipeline p95 (stage_rule.BUDGETS hard_ms:
   SuBSENSE 50 ms, GSOC 40 ms): a configuration above it is discarded.
2. Lexicographic, values within the tolerance of the best are tied:
   GROUP misses (min; 1 event or 1 % of the required events)
   -> weighted desired detections (max; 1 point)
   -> false alarms per hour (min; 1 alarm over the evaluated hours or 1 %)
      [ПРИПУЩЕННЯ]
   -> duplicates per alerted event (min; 0.01) [ПРИПУЩЕННЯ]
   -> TTA p90 (min; one frame at 15 FPS) [ПРИПУЩЕННЯ]
   -> stability: the best worst one-step neighbour under the same criteria
      (when every tied candidate has one)
   -> GSOC: p95 <= preferred_ms (30 ms) first
   -> faster, then the name (deterministic).
Values are chosen on TUNE.  drop_beyond() is the beam rule: a candidate is
dropped only when worse than the best on required misses beyond the
tolerance on BOTH TUNE and VALIDATION.
"""

import math
from dataclasses import dataclass
from typing import Optional

from tools.opt.stage_rule import budget_for

FRAME_MS = 1000.0 / 15.0


@dataclass(eq=False)
class Option:
    name: str
    summary: dict                  # TUNE summary (event_eval.summarize)
    p95: Optional[float] = None    # measured whole-pipeline p95 (ms)
    worst: Optional[dict] = None   # worst one-step neighbour's TUNE summary
    payload: object = None


def _num(summary, key, default):
    value = summary.get(key)
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return default
    return float(value)


def criteria(summary):
    """[(value, higher is better, tolerance)]."""
    hours = max(_num(summary, 'hours', 0.0), 1e-9)
    fa = _num(summary, 'fa_per_hour', math.inf)
    return [
        (_num(summary, 'misses_group', math.inf), False, max(1.0, 0.01 * _num(summary, 'required_total', 0.0))),
        (_num(summary, 'desired_weighted', -math.inf), True, 1.0),
        (fa, False, max(1.0 / hours, 0.01 * fa if math.isfinite(fa) else 0.0)),
        (_num(summary, 'duplicates_per_event', math.inf), False, 0.01),
        (_num(summary, 'tta_ms_p90', math.inf), False, FRAME_MS),
    ]


def _ties(pool, summary_of):
    for index in range(5):
        if len(pool) <= 1:
            break
        values = [(criteria(summary_of(o))[index], o) for o in pool]
        best, higher, tolerance = max((v for v, _ in values), key=lambda v: v[0] if v[1] else -v[0])
        pool = [o for (value, _, _), o in values
                if abs(value - best) <= tolerance or (math.isinf(value) and value == best)]
    return pool


def allowed(option, algorithm):
    return option.p95 is None or option.p95 <= budget_for(algorithm).hard_ms


def best(options, algorithm):
    pool = [o for o in options if allowed(o, algorithm)]
    if not pool:
        return None
    pool = _ties(pool, lambda o: o.summary)
    if len(pool) > 1 and all(o.worst is not None for o in pool):
        pool = _ties(pool, lambda o: o.worst)
    preferred = budget_for(algorithm).preferred_ms
    pool.sort(key=lambda o: (0 if o.p95 is None or o.p95 <= preferred else 1,
                             o.p95 if o.p95 is not None else 0.0, o.name))
    return pool[0]


def rank(options, algorithm, k=None):
    remaining, out = list(options), []
    while remaining and (k is None or len(out) < k):
        chosen = best(remaining, algorithm)
        if chosen is None:
            break
        out.append(chosen)
        remaining.remove(chosen)
    return out


def worse_on_required(summary, reference):
    """summary has more GROUP misses than reference beyond the tolerance."""
    value, _, tolerance = criteria(reference)[0]
    return _num(summary, 'misses_group', math.inf) > value + tolerance


def drop_beyond(tune, validation):
    """Names to drop: worse than the best on required beyond tolerance on BOTH splits.
    tune, validation: {name: summary}."""
    def best_of(summaries):
        return min(summaries.values(), key=lambda s: _num(s, 'misses_group', math.inf))
    best_tune, best_val = best_of(tune), best_of(validation)
    return {name for name in tune if name in validation
            and worse_on_required(tune[name], best_tune) and worse_on_required(validation[name], best_val)}
