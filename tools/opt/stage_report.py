"""Plain-text tables of the stage results (tools/opt/results/*.json).

  python -m tools.opt.stage_report [--stage 1|beam|2|3]
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import math
from pathlib import Path

from tools.opt.stages import RESULTS

ORDER = ('subsense', 'gsoc', 'mog2')       # report order: SuBSENSE and GSOC first


def _num(value, digits=1):
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return 'n/a'
    return '{:.{}f}'.format(value, digits)


def metric_cells(summary):
    if not summary:
        return ['n/a'] * 7
    return [
        '{}/{}'.format(summary['required_detected'], summary['required_total']),
        '{}/{}'.format(summary['desired_weighted'], summary['desired_weighted_max']),
        _num(summary['large_per_min']), _num(summary['coverage'], 3), _num(summary['small_per_min']),
        _num(100.0 * summary['false_pixel_ratio'], 3), _num(summary['minutes']),
    ]


HEAD = ('{:<10} {:<6} {:<5} {:<5} {:>8} {:>7} {:>8} {:>6} {:>8} {:>8} {:>5}  {}'.format(
    'algorithm', 'preset', 'row', 'split', 'required', 'desired', 'LARGE/m', 'cover', 'SMALL/m', 'falsepx%',
    'min', 'p95 ms'))


def result_rows(result):
    lines = []
    rows = [('dflt', result['defaults'])] + [('#{}'.format(i), c) for i, c in enumerate(result['candidates'], 1)]
    for name, entry in rows:
        for split in ('tune', 'validation'):
            lines.append('{:<10} {:<6} {:<5} {:<5} {:>8} {:>7} {:>8} {:>6} {:>8} {:>8} {:>5}  {}'.format(
                result['algorithm'], result['preset'], name, split[:5], *metric_cells(entry.get(split)),
                _num(entry.get('p95_ms')) if split == 'tune' else ''))
    return lines


def params_rows(result):
    lines = []
    defaults = result['defaults']['params']
    for index, candidate in enumerate(result['candidates'], 1):
        changed = {k: v for k, v in candidate['params'].items() if v != defaults.get(k)}
        lines.append('{} {} #{}: {}'.format(result['algorithm'], result['preset'], index,
                                            json.dumps(changed) if changed else '(= defaults)'))
    return lines


def neighbour_rows(result):
    lines = []
    for index, candidate in enumerate(result['candidates'], 1):
        worst = candidate.get('worst_neighbour')
        if not worst:
            lines.append('{} {} #{}: no neighbours'.format(result['algorithm'], result['preset'], index))
            continue
        lines.append('{:<10} {:<6} #{:<3} of {:>2}  {:<45} {:>8} {:>7} {:>8} {:>6} {:>8}'.format(
            result['algorithm'], result['preset'], index, worst['neighbours'], json.dumps(worst['changed']),
            *metric_cells(worst['tune'])[:5]))
    return lines


def timing_rows(result):
    seconds = result['seconds']
    speed = result.get('speedup') or {}
    return ['{:<10} {:<6} trials tune {:>4} val {:>2} probed {:>3}  per trial {:>6} s  evaluation {:>7} s  '
            'stage {:>7} s  speed-up {}'.format(
                result['algorithm'], result['preset'], result['trials']['tune'], result['trials']['validation'],
                result['trials']['probed'], _num(seconds.get('per_trial_wall')), _num(seconds.get('evaluation_total'), 0),
                _num(seconds.get('search'), 0),
                '{}x ({} trials: {} s / {} s with {})'.format(speed['speedup'], speed.get('trials', 1),
                                                              speed['seconds_1'], speed['seconds_n'],
                                                              speed['workers']) if speed else 'n/a')]


def load_results(folder=RESULTS):
    return [r for r in _load(folder, 'stage1_*_*.json') if r.get('stage') != 'stage1_beam']


def report(results):
    sections = [[HEAD] + [line for r in results for line in result_rows(r)],
                [line for r in results for line in params_rows(r)],
                ['worst one-step neighbour (TUNE): required desired LARGE/m cover SMALL/m']
                + [line for r in results for line in neighbour_rows(r)],
                [line for r in results for line in timing_rows(r)]]
    return '\n\n'.join('\n'.join(section) for section in sections)


ROW = '{:<9} {:<6} {:<11} {:<6} {:>8} {:>7} {:>8} {:>6} {:>8} {:>8}  {}'
ROW_HEAD = ROW.format('algorithm', 'preset', 'member', 'split', 'required', 'desired', 'LARGE/m', 'cover', 'SMALL/m',
                      'falsepx%', '{}')


def _load(folder, pattern):
    results = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(Path(folder).glob(pattern))]
    return sorted(results, key=lambda r: (ORDER.index(r['algorithm']), r['preset']))


def beam_report(beams):
    lines = [ROW_HEAD.format('p95 ms (median of 3; runs)  kept  edges')]
    notes = []
    for beam in beams:
        for member in beam['members']:
            for split in ('tune', 'validation'):
                extra = ''
                if split == 'tune':
                    runs = member.get('p95_runs')
                    extra = '{} ({})  {}  {}'.format(_num(member.get('p95_ms')),
                                                     ', '.join(_num(r) for r in runs) if runs else 'n/a',
                                                     'yes' if member.get('kept', True) else 'NO',
                                                     ', '.join('{}={}'.format(k, v) for k, v in
                                                               sorted(member['edges'].items())) or '-')
                lines.append(ROW.format(beam['algorithm'], beam['preset'], member['name'], split[:5],
                                        *metric_cells(member.get(split))[:6], extra))
            if member.get('dropped'):
                notes.append('{} {} {}: dropped, {}'.format(beam['algorithm'], beam['preset'], member['name'],
                                                            member['dropped']))
            if member.get('matches_stage1') is False:
                notes.append('{} {} {}: recorded metrics differ from the stage-1 search'.format(
                    beam['algorithm'], beam['preset'], member['name']))
    size = ['{:<9} {:<6} masks {:>7.1f} MB  record wall {:>6} s  cost {:>6} s'.format(
        b['algorithm'], b['preset'],
        sum(m[k]['bytes'] for m in b['members'] for k in ('recorded_tune', 'recorded_validation')
            if m.get(k)) / 2 ** 20,
        _num(b['seconds'].get('record_wall'), 0), _num(b['seconds'].get('cost'), 0)) for b in beams]
    return '\n'.join(lines + [''] + (notes or ['no member dropped']) + [''] + size)


def stage2_report(results):
    lines = [ROW_HEAD.format('open close  p95 ms (model+morph)  morph p95 ms')]
    neighbours, times = [], []
    for result in results:
        for index, chosen in enumerate(result['candidates'], 1):
            for label, summary, combo in (('before', chosen['before']['validation'], '0     0'),
                                          ('after', chosen['validation'], '{:<5} {:<5}'.format(
                                              chosen['morph_open_size'], chosen['morph_close_size']))):
                extra = combo
                if label == 'after':
                    extra += '  {:>8}  {:>6}'.format(_num(chosen['p95_ms']), _num(chosen['morph_ms']['p95'], 3))
                lines.append(ROW.format(result['algorithm'], result['preset'],
                                        '#{} {}'.format(index, chosen['member']), label,
                                        *metric_cells(summary)[:6], extra))
            worst = chosen['worst_neighbour']
            neighbours.append('{:<9} {:<6} #{} {:<8} open {} close {} -> worst of {}: open {} close {}  {}'.format(
                result['algorithm'], result['preset'], index, chosen['member'], chosen['morph_open_size'],
                chosen['morph_close_size'], worst['neighbours'], worst['morph_open_size'],
                worst['morph_close_size'], ' '.join(metric_cells(worst['tune'])[:5])))
        seconds = result['seconds']
        times.append('{:<9} {:<6} replay wall {:>6} s  (cpu {:>7} s)  morph cost {:>5} s'.format(
            result['algorithm'], result['preset'], _num(seconds['replay'], 0), _num(seconds['replay_total_cpu'], 0),
            _num(seconds['cost'], 0)))
    carried = []
    for r in results:
        budget = r.get('budget_ms', {'preferred': 25.0, 'hard': 40.0})    # results before the budgets: 25 / 40
        for c in r['candidates']:
            target = ''
            if budget['preferred'] < budget['hard']:
                target = '  (to the {:.0f} ms target: {} ms)'.format(budget['preferred'],
                                                                    _num(c.get('remaining_to_target_ms')))
            edges = '  GRID EDGE: ' + ', '.join(c['grid_edges']) if c.get('grid_edges') else ''
            carried.append('{:<9} {:<6} {:<9} open {:<2} close {:<2} via {:<6} p95 {:>5} ms  limit {:.0f}  '
                           'remaining {:>5} ms{}{}'.format(
                               r['algorithm'], r['preset'], c['member'], c['morph_open_size'], c['morph_close_size'],
                               c.get('carried', 'rule'), _num(c['p95_ms']), budget['hard'],
                               _num(c.get('remaining_ms')), target, edges))
    return '\n'.join(lines + ['', 'worst one-step grid neighbour (TUNE): required desired LARGE/m cover SMALL/m']
                     + neighbours + ['', 'carried to stage 3 (p95 = model + blur + morphology)'] + carried
                     + [''] + times)


def _pct(value):
    return 'n/a' if value is None or value != value else '{:.1f}%'.format(100.0 * value)


def _rates(summary):
    return 'merge {} ({}/{})  split {} ({}/{})'.format(
        _pct(summary['merge_rate']), summary['merged_blobs'], summary['object_blobs'],
        _pct(summary['split_rate']), summary['split_objects'], summary['covered_objects'])


SOURCE_PX_1080P = 36       # 1920x1080 processed at 320x180: one processing pixel = 36 source pixels


def _area(entry):
    """min_area of a result entry (processing pixels; older results used the key min_area)."""
    return entry.get('min_area_px', entry.get('min_area'))


def _events(candidate, split):
    misses = candidate['group_misses'][split]
    birds = candidate['birds'][split]
    tta = sorted(b['tta_ms'] for b in birds if b['tta_ms'] is not None)
    timing = '{} / {}'.format(tta[(len(tta) - 1) // 2], tta[-1]) if tta else '- / -'
    return 'misses {:>2} / {:>2}  birds {}/{} TTA {:>9}'.format(misses['strict'], misses['group'], len(tta),
                                                                len(birds), timing)


def stage3_report(results):
    lines = ['min_area in processing pixels (320 px clips); x{} = source pixels of a 1920x1080 camera'.format(
        SOURCE_PX_1080P), ROW_HEAD.format('dist area (1080p src) fill  p95 ms  blob p95 ms  VALIDATION merge / split')]
    neighbours, carried, checks, grids, times, events = [], [], [], [], [], []
    for r in results:
        budget = r['budget_ms']
        for index, c in enumerate(r['candidates'], 1):
            name = '#{} {}'.format(index, c['member'])
            lines.append(ROW.format(r['algorithm'], r['preset'], name, 'before', *metric_cells(c['before']['validation'])[:6],
                                    'open {} close {} (stage 2, mask level)'.format(c['morph_open_size'],
                                                                                   c['morph_close_size'])))
            lines.append(ROW.format(r['algorithm'], r['preset'], name, 'after', *metric_cells(c['validation'])[:6],
                                    '{:<4} {:<4} ({:>5}) {:<4}  {:>6}  {:>11}  {}'.format(
                                        c['blob_merge_distance'], _area(c), SOURCE_PX_1080P * _area(c),
                                        c['fill_ratio'], _num(c['p95_ms']),
                                        _num(c['blob_ms']['p95'], 3), _rates(c['validation']))))
            worst = c['worst_neighbour']
            neighbours.append('{:<9} {:<6} #{} {:<26} d{} a{} f{} -> worst of {}: d{} a{} f{}  {}'.format(
                r['algorithm'], r['preset'], index, c['combo'], c['blob_merge_distance'], _area(c),
                c['fill_ratio'], worst['neighbours'], worst['blob_merge_distance'], _area(worst),
                worst['fill_ratio'], ' '.join(metric_cells(worst['tune'])[:5])))
            target = ''
            if budget['preferred'] < budget['hard']:
                target = '  (to the {:.0f} ms target: {} ms)'.format(budget['preferred'],
                                                                    _num(c['remaining_to_target_ms']))
            edges = '  GRID EDGE: ' + ', '.join(c['grid_edges']) if c['grid_edges'] else ''
            events.append('{:<9} {:<6} #{} {:<26} d{:<2} f{:<3}  {}  |  {}'.format(
                r['algorithm'], r['preset'], index, c['combo'], c['blob_merge_distance'], c['fill_ratio'],
                *(_events(c, split) for split in ('tune', 'validation'))))
            carried.append('{:<9} {:<6} {:<26} d{:<2} a{:<2} f{:<3} via {:<6} p95 {:>5} ms  limit {:.0f}  '
                           'remaining {:>5} ms{}{}'.format(
                               r['algorithm'], r['preset'], c['combo'], c['blob_merge_distance'], _area(c),
                               c['fill_ratio'], c['carried'], _num(c['p95_ms']), budget['hard'],
                               _num(c['remaining_ms']), target, edges))
        for item in r['merge_check']:
            for point, by_split in item['points'].items():
                checks.append('{:<9} {:<6} {:<26} {:<4} {:<12} TUNE {}  |  VALIDATION {}  (frames with >= 2 objects: '
                              '{} / {}){}'.format(
                    r['algorithm'], r['preset'], item['combo'], 'ref' if item['reference'] else '', point,
                    _rates(by_split['tune']), _rates(by_split['validation']),
                    by_split['tune']['multi_object_frames'], by_split['validation']['multi_object_frames'],
                    '' if all(item['check_matches_stage2'].values()) else '  CHECK != STAGE 2'))
        grids.append('{:<9} {:<6} grid A best: {}; grid B: {}'.format(r['algorithm'], r['preset'],
                                                                      ', '.join(r['grid_a_best']),
                                                                      ', '.join(r['grid_b'])))
        seconds = r['seconds']
        times.append('{:<9} {:<6} replay wall {:>6} s  (cpu {:>7} s)  blob cost + selection {:>5} s'.format(
            r['algorithm'], r['preset'], _num(seconds['replay'], 0), _num(seconds['replay_total_cpu'], 0),
            _num(seconds['cost'], 0)))
    return '\n'.join(lines + ['', 'worst one-step neighbour (TUNE): required desired LARGE/m cover SMALL/m']
                     + neighbours
                     + ['', 'required events: strict / group misses (group = new objects within 1 s and the merge '
                            'distance; caught if one member is detected); approaching birds (desired): detected / '
                            'total, TTA ms median / max (from the first scored frame)', '{:<44}  {:<38}  |  {}'.format(
                                '', 'TUNE', 'VALIDATION')] + events
                     + ['', 'carried to stage 4 (p95 = model + blur + morphology + blobs; tracker and alerts not yet measured)'] + carried
                     + ['', 'merge / split per stage-2 combination (ref = same member and opening, closing 0; '
                            'd0 = no blob merging; CHECK != STAGE 2: stage 2 scored with the old instance-level '
                            'size rule, stage 3 with the frame-level one)'] + checks + [''] + grids + [''] + times)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', default=str(RESULTS))
    parser.add_argument('--stage', default='1', choices=('1', 'beam', '2', '3'))
    args = parser.parse_args(argv)
    if args.stage == '1':
        print(report(load_results(args.results)))
    elif args.stage == 'beam':
        print(beam_report(_load(args.results, 'stage1_beam_*.json')))
    elif args.stage == '2':
        print(stage2_report(_load(args.results, 'stage2_*.json')))
    else:
        print(stage3_report(_load(args.results, 'stage3_*.json')))


if __name__ == '__main__':
    main()
