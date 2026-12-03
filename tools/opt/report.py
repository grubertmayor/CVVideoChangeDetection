"""Plain-text tables for the Phase 0 report (manifest, baseline, time).

  python -m tools.opt.report --manifest datasets/MANIFEST.json --baseline datasets/baseline
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import math
from pathlib import Path

from tools.opt.objective import SOFT_P95_MS


def _num(value, digits=1):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return 'n/a'
    return '{:.{}f}'.format(value, digits)


def _percent(share):
    text = _num(None if share is None else 100.0 * share, 0)
    return text if text == 'n/a' else text + '%'


def manifest_tables(manifest):
    report = manifest['report']
    lines = ['split/preset        clips  total min  real-bg min  object-free min  synth-neg min  robustness min']
    for key, part in report.items():
        lines.append('{:<19} {:>5} {:>10} {:>12} {:>16} {:>14} {:>15}'.format(
            key, part['clips'], _num(part['total_minutes']), _num(part['real_background_minutes']),
            _num(part['object_free_minutes']), _num(part['synthetic_negative_minutes']),
            _num(part['robustness_minutes'])))
    lines.append('')
    lines.append('split/preset        events per tier:class')
    for key, part in report.items():
        lines.append('{:<19} {}'.format(key, ', '.join('{} {}'.format(k, v) for k, v in part['events'].items())))
    lines.append('')
    lines.append('split/preset        size px p0/p25/p50/p75/p100 per class')
    for key, part in report.items():
        lines.append('{:<19} {}'.format(key, '; '.join(
            '{} {}'.format(k, '/'.join(_num(x, 0) for x in v)) for k, v in part['size_px_p0_25_50_75_100'].items() if v)))
    lines.append('')
    lines.append('split/preset        speed p0/p25/p50/p75/p100 (mps = m/s synthetic, pxps = px/s CDnet)')
    for key, part in report.items():
        lines.append('{:<19} {}'.format(key, '; '.join(
            '{} {}'.format(k, '/'.join(_num(x) for x in v)) for k, v in part['speed_p0_25_50_75_100'].items() if v)))
    lines.append('')
    lines.append('split/preset        real-background / object-free minutes per CDnet category')
    for key, part in report.items():
        cats = part['real_minutes_by_category']
        if cats:
            lines.append('{:<19} {}'.format(key, ', '.join(
                '{} {}/{}'.format(c, _num(v), _num(part['object_free_by_category'].get(c, 0.0))) for c, v in cats.items())))
    return '\n'.join(lines)


def baseline_tables(records):
    head = ('alg/tracker        preset split       req miss  desired  FA/h real  FA/h syn  FA/h comp '
            'TTA1 p50/p90 ms  TTAm p50/p90 ms  dup  p95 iso  p95 live  drop  lat p95')
    lines = [head]
    for r in records:
        s, live = r['summary'], r.get('live') or {}
        lines.append('{:<18} {:<6} {:<11} {:>4}/{:<4} {:>3}/{:<4} {:>9} {:>9} {:>9} {:>15} {:>15} {:>4} {:>8} {:>9} {:>5} {:>8}'.format(
            '{}/{}'.format(r['algorithm'], r['tracker']), r['preset'], r['split'],
            s['required_misses'], s['required_total'], s['desired_weighted'], s['desired_weighted_max'],
            _num(s['fa_per_hour_real']), _num(s['fa_per_hour_synthetic']), _num(s['fa_per_hour_composite_day']),
            '{}/{}'.format(_num(s['tta_first_ms_p50'], 0), _num(s['tta_first_ms_p90'], 0)),
            '{}/{}'.format(_num(s['tta_motion_ms_p50'], 0), _num(s['tta_motion_ms_p90'], 0)),
            s['duplicates'], _num(s.get('frame_ms_p95_isolated')), _num(live.get('frame_ms_p95')),
            _percent(live.get('dropped_share')),
            _num(live.get('latency_ms_p95'))))
    lines.append('')
    lines.append('alg/tracker        preset split       required misses by class        desired detected by kind      other    stage p95 ms')
    for r in records:
        s = r['summary']
        lines.append('{:<18} {:<6} {:<11} {:<31} {:<29} {:>3}/{:<4} {}'.format(
            '{}/{}'.format(r['algorithm'], r['tracker']), r['preset'], r['split'],
            json.dumps(s['required_misses_by_class']), json.dumps(s['desired_detected_by_kind']),
            s['other_detected'], s['other_total'],
            ' '.join('{}={}'.format(k, v) for k, v in s['stage_ms_p95'].items())))
    lines.append('')
    lines.append('alg/tracker        preset split       p95 iso  clips >{:.0f} ms  slowest clip (p95 iso ms)'
                 '                         live clips'.format(SOFT_P95_MS))
    for r in records:
        s, live = r['summary'], r.get('live') or {}
        by_clip = s.get('frame_ms_p95_isolated_by_clip') or {}
        slowest = max(by_clip, key=by_clip.get) if by_clip else None
        lines.append('{:<18} {:<6} {:<11} {:>7} {:>5}/{:<6} {:<50} {}'.format(
            '{}/{}'.format(r['algorithm'], r['tracker']), r['preset'], r['split'],
            _num(s.get('frame_ms_p95_isolated')), sum(v > SOFT_P95_MS for v in by_clip.values()), len(by_clip),
            'n/a' if slowest is None else '{} ({})'.format(slowest, _num(by_clip[slowest])),
            ', '.join(live.get('clips', [])) or 'n/a'))
    return '\n'.join(lines)


def time_table(estimates, outer=50, inner=300, workers=4):
    """Search time for `outer` x `inner` trials per algorithm and tracker.

    Outer trial = model recording over TUNE + one timing probe; inner trial
    = one replay over TUNE.  The last column assumes linear scaling over
    `workers` processes (not measured)."""
    lines = ['algorithm  tracker  TUNE frames  outer trial s  inner trial s  {}x{} h  all trackers h  '
             'all / {} workers h (assumed linear)'.format(outer, inner, workers)]
    for algorithm, e in estimates.items():
        totals = []
        for tracker, t in e['trackers'].items():
            record = t['record_s_per_frame'] * e['tune_frames'] + e['probe_s']
            replay = t['replay_s_per_frame'] * e['tune_frames']
            totals.append(outer * record + outer * inner * replay)
            lines.append('{:<10} {:<8} {:>11} {:>14} {:>14} {:>8}'.format(
                algorithm, tracker, e['tune_frames'], _num(record, 0), _num(replay, 0), _num(totals[-1] / 3600.0)))
        lines.append('{:<10} {:<8} {:>11} {:>14} {:>14} {:>8} {:>15} {:>20}'.format(
            algorithm, 'all', '', '', '', '', _num(sum(totals) / 3600.0), _num(sum(totals) / 3600.0 / workers)))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', default='datasets/MANIFEST.json')
    parser.add_argument('--baseline', default='datasets/baseline')
    args = parser.parse_args(argv)
    print(manifest_tables(json.loads(Path(args.manifest).read_text(encoding='utf-8'))))
    path = Path(args.baseline) / 'baseline.jsonl'
    if path.is_file():
        records = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        print()
        print(baseline_tables(records))
        from tools.opt.baseline import selection
        print()
        print('selection (best algorithm/tracker by the B2 rule):', json.dumps(selection(records)))
    times = Path(args.baseline) / 'trial_times.json'
    if times.is_file():
        print()
        print(time_table(json.loads(times.read_text(encoding='utf-8'))))


if __name__ == '__main__':
    main()
