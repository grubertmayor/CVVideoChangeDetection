"""Model-key cost table (B4): isolated frame p95 at the min and max of each
outer key (all other keys at defaults), default threading.  A key is
flagged when either end pushes p95 over SOFT_P95_MS (30 ms).  The default
is probed first and again last; the spread between the two shows the
run-to-run noise of the probe.

  python -m tools.opt.cost_table --out datasets/baseline/cost_table.json
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
from pathlib import Path

from params import default_settings
from tools.opt.objective import HARD_P95_MS, SOFT_P95_MS
from tools.opt.search import select_rows, timing_probe
from tools.opt.spaces import load_space


def ends(dim):
    if dim['type'] == 'choice':
        values = [v for v in dim['values'] if not isinstance(v, bool)]
        return (min(values), max(values)) if values and all(isinstance(v, (int, float)) for v in values) \
            else (dim['values'][0], dim['values'][-1])
    return dim['low'], dim['high']


def cost_table(rows, clips_root, algorithm, tracker='simple'):
    space = load_space(algorithm)
    base = dict(default_settings(), **space['fixed'], tracker_type=tracker)
    default_p95 = timing_probe(rows, clips_root, algorithm, tracker, base)
    table = []
    for key, dim in space['outer'].items():
        low, high = ends(dim)
        p_low = timing_probe(rows, clips_root, algorithm, tracker, dict(base, **{key: low}))
        p_high = timing_probe(rows, clips_root, algorithm, tracker, dict(base, **{key: high}))
        table.append({'key': key, 'min': low, 'max': high, 'p95_min': p_low, 'p95_max': p_high,
                      'flag_over_30': max(p_low, p_high) > SOFT_P95_MS,
                      'flag_over_40': max(p_low, p_high) > HARD_P95_MS})
    default_last = timing_probe(rows, clips_root, algorithm, tracker, base)
    return {'algorithm': algorithm, 'default_p95': default_p95, 'default_p95_last': default_last, 'keys': table}


def format_table(result):
    lines = ['{} default p95 {:.1f} ms (first) / {:.1f} ms (last)'.format(
                 result['algorithm'], result['default_p95'], result.get('default_p95_last', float('nan'))),
             'key                                      min        p95@min  max        p95@max  flag']
    for r in result['keys']:
        lines.append('{:<40} {:<10} {:>7.1f}  {:<10} {:>7.1f}  {}'.format(
            r['key'], str(r['min']), r['p95_min'], str(r['max']), r['p95_max'],
            '>40 ms' if r['flag_over_40'] else ('>30 ms' if r['flag_over_30'] else '')))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--labels', default='datasets/clips/labels.json')
    parser.add_argument('--algorithms', default='subsense,gsoc,mog2')
    parser.add_argument('--out', default='datasets/baseline/cost_table.json')
    args = parser.parse_args(argv)
    rows = [r for r in select_rows(args.labels, 'tune', 'day') if r['source'] == 'cdnet']
    results = [cost_table(rows, Path(args.labels).parent, algorithm) for algorithm in args.algorithms.split(',')]
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(results, indent=1), encoding='utf-8')
    for result in results:
        print(format_table(result))
        print()


if __name__ == '__main__':
    main()
