"""Robustness check (B6): one-step neighbours of a chosen configuration.

Every searched key is moved one step down and up (spaces.neighbours) with
all other keys kept; the worst neighbour under the selection rule is the
robustness verdict.  Inner neighbours replay the recorded masks of the
chosen outer params; outer neighbours need a model run each.
"""

import json
from pathlib import Path

from params import default_settings
from tools.opt.evaluate import aggregate
from tools.opt.objective import selection_key
from tools.opt.search import _map, _record_clip, _replay_clip, timing_probe
from tools.opt.spaces import load_space, neighbours


def _evaluate(rows, clips_root, algorithm, tracker, settings, mask_dir, workers, record):
    tasks = [(row, str(clips_root), algorithm, tracker, settings,
              str(Path(mask_dir) / (row['clip'].replace('/', '_') + '.pkl'))) for row in rows]
    if record:
        _map(_record_clip, tasks, workers)
    replayed = _map(_replay_clip, tasks, workers)
    summary, metrics = aggregate([s for s, _ in replayed], [r for _, r in replayed], '')
    return summary, metrics


def check(rows, clips_root, algorithm, tracker, outer_params, inner_params, work_dir,
          workers=1, outer_keys=None, inner_keys=None):
    """{'base': ..., 'neighbours': [...], 'worst': ...} for one configuration."""
    space = load_space(algorithm)
    inner_dims = dict(space['inner'], **space['inner_tracker'][tracker])
    outer_dims = {k: v for k, v in space['outer'].items() if outer_keys is None or k in outer_keys}
    inner_dims = {k: v for k, v in inner_dims.items() if inner_keys is None or k in inner_keys}
    base = dict(default_settings(), **space['fixed'], tracker_type=tracker)

    probes = {}

    def run(outer, inner, tag, record):
        settings = dict(base, **outer, **inner)
        mask_dir = Path(work_dir) / tag
        summary, metrics = _evaluate(rows, clips_root, algorithm, tracker, settings, mask_dir, workers, record)
        if tag not in probes:      # model cost: one probe per outer configuration
            probes[tag] = timing_probe(rows, clips_root, algorithm, tracker, settings)
        metrics.p95_ms = probes[tag]
        summary['frame_ms_p95_probe'] = metrics.p95_ms
        return summary, metrics

    base_summary, base_metrics = run(outer_params, inner_params, 'base', True)
    results = []
    for candidate in neighbours(inner_params, inner_dims):
        key = next(k for k in candidate if candidate[k] != inner_params[k])
        summary, metrics = run(outer_params, candidate, 'base', False)
        results.append({'key': key, 'value': candidate[key], 'summary': summary, 'metrics': metrics})
    for number, candidate in enumerate(neighbours(outer_params, outer_dims)):
        key = next(k for k in candidate if candidate[k] != outer_params[k])
        summary, metrics = run(candidate, inner_params, 'outer{}'.format(number), True)
        results.append({'key': key, 'value': candidate[key], 'summary': summary, 'metrics': metrics})
    worst = max(results, key=lambda r: selection_key(r['metrics'])) if results else None
    return {'base': {'summary': base_summary, 'metrics': base_metrics},
            'neighbours': results, 'worst': worst}


def report(result):
    lines = ['key / value                              req.miss  desired  FA/h real  FA/h syn  TTA p90  p95 ms']
    rows = [('base', result['base']['metrics'])] + [
        ('{} = {}'.format(r['key'], r['value']), r['metrics']) for r in result['neighbours']]
    for name, m in rows:
        lines.append('{:<40} {:>8} {:>8} {:>10.1f} {:>9.1f} {:>8.0f} {:>7.1f}'.format(
            name[:40], m.required_misses, m.desired_weighted, m.fa_per_hour_real,
            m.fa_per_hour_synthetic, m.tta_p90_ms, m.p95_ms))
    return '\n'.join(lines)


def dumps(result):
    def clean(r):
        return {k: (v.__dict__ if k == 'metrics' else v) for k, v in r.items()}
    return json.dumps({
        'base': clean(result['base']),
        'neighbours': [clean(r) for r in result['neighbours']],
        'worst': clean(result['worst']) if result['worst'] else None,
    }, default=float, indent=1)
