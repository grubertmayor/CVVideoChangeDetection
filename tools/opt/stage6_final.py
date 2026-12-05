"""Stage 6: evaluation fixes, identity-reuse tracker fix, short tracker round, final choice.

Models are recorded once (model masks per model-key set and clip); every
later evaluation replays them through morphology, blobs, tracker and alerts.

  baseline  the stage-5 finals (and gsoc_night fallback candidates,
            pre_optimization_subsense on HOLDOUT) with the new evaluation and
            the OLD tracker (unrestricted identity reuse): "after step 1";
            records the masks that are missing (--only alg:preset limits it).
  tune      one coordinate-wise round of the tracker axes on TUNE per
            candidate (replay only), the new ranking.
  final     the automatic final choice per combination (HOLDOUT veto),
  override  raise the chosen tracker settings to MOTION_FLOOR (motion invariants) and re-score,
            results in tools/opt/results/stage6_summary.json.
"""

import mkl_compat  # noqa: F401  (before numpy)

import argparse
import hashlib
import json
import logging
import math
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from tools.opt import event_rule
from tools.opt.event_eval import summarize
from tools.opt.replay import model_keys, recording
from tools.opt.run_stage45 import (CLIPS_ROOT, COMBOS, RESULTS, RUNS, Runner, _ground_truth, _short, run_full,
                                   run_replay, settings_for, setup_logging)
from tools.opt.search import _init_worker, load_masks, save_masks
from tools.opt.stage1_beam import mask_path
from tools.opt.stage_search import params_key

LOG = logging.getLogger('stage45')
RUN_DIR = RUNS / 'stage6'
SUMMARY = RESULTS / 'stage6_summary.json'
SPLITS = ('tune', 'validation', 'holdout')
LEGACY_REUSE = -1                  # unrestricted identity reuse (the tracker before the fix)
TUNE_AXES = {                      # values from the user's request; windows in 25-FPS frames
    'tracker_identity_reuse_frames': (0, 3, 8, 15),
    'tracker_stat_window': ((4, 8), (4, 16), (4, 24), (6, 32)),
    'tracker_t_stat_min': (1.0, 3.0, 5.0, 7.0),
    'tracker_min_displacement_bodies': (0.15, 0.25, 0.4, 0.55),
    'tracker_max_age': (5, 10, 15, 25),
}
START_REUSE = 15                   # start of the round: closest to the old behaviour


# ------------------------------------------------------------------ ranking

def criteria6(summary):
    """GROUP misses -> weighted birds -> TTA p90 -> FA/h -> duplicates/event (event_rule tolerances)."""
    c = event_rule.criteria(summary)
    return [c[0], c[1], c[4], c[2], c[3]]


def better6(new, old):
    """new beats old beyond the tolerance on the first criterion where they differ."""
    for (a, higher, tolerance), (b, _, _) in zip(criteria6(new), criteria6(old)):
        if math.isinf(a) and math.isinf(b) and a == b:
            continue
        if abs(a - b) <= tolerance:
            continue
        return a > b if higher else a < b
    return False


def best6(named):
    """Name of the best of [(name, summary)]; on a tie the earlier entry (the incumbent) wins."""
    best_name, best = named[0]
    for name, summary in named[1:]:
        if better6(summary, best):
            best_name, best = name, summary
    return best_name


# ------------------------------------------------------------------ workers

def _task(task):
    kind, algorithm, row, root, gt_cache, path, items = task
    from tools.opt.event_eval import histogram, score
    gt, roi = _ground_truth(row, root, gt_cache)
    out = []
    raw = None
    for index, (key, settings) in enumerate(items):
        started = time.time()
        if kind == 'record' and index == 0:
            masks = []
            with recording(algorithm, masks):
                alerts, post, frame_ms = run_full(algorithm, settings, Path(root) / row['clip'], float(row['fps']))
            if len(masks) != len(post):
                raise RuntimeError('{}: {} masks for {} frames'.format(row['clip'], len(masks), len(post)))
            save_masks(Path(path), masks)
            raw = masks
        else:
            raw = raw if raw is not None else load_masks(Path(path))
            alerts, post, frame_ms = run_replay(algorithm, settings, raw, float(row['fps']))
        result = score(row, gt, alerts, int(settings['blob_merge_distance']), roi)
        result.update(track_hist=histogram(post), frame_hist=histogram(frame_ms), frames=len(post),
                      seconds=time.time() - started)
        out.append((key, result))
    return out


# ------------------------------------------------------------------ store and evaluation

def config_key(algorithm, config):
    return algorithm + '|' + params_key({'member': config['member'], 'full': bool(config.get('full')),
                                         **config['params']})


class Stage6:
    def __init__(self, workers=4, run_dir=RUN_DIR):
        self.runner = Runner(workers=workers, run_dir=RUNS / 'stage45')   # rows, GT cache, stage-3 inputs
        self.workers = workers
        self.run_dir = Path(run_dir)
        self.results_path = self.run_dir / 'results.jsonl'
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.clips = {}
        if self.results_path.is_file():
            for line in self.results_path.read_text(encoding='utf-8').splitlines():
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning('skipping a damaged stage-6 line (%d chars)', len(line))
                    continue
                self.clips[(record['key'], record['split'], record['clip'])] = record['result']

    def model_path(self, algorithm, preset, settings, split, row):
        keys = {k: settings[k] for k in sorted(model_keys(algorithm)) if k in settings}
        digest = hashlib.sha1(params_key(keys).encode('utf-8')).hexdigest()[:12]
        return self.run_dir / 'masks' / '{}_{}'.format(algorithm, preset) / digest / split / (
            Path(row['clip']).stem + '.masks')

    def evaluate(self, algorithm, preset, configs, split):
        """{config key: summary}; records the model masks it lacks."""
        rows = self.runner.rows(split, preset)
        root = CLIPS_ROOT if split == 'holdout' else self.runner.root
        groups = {}
        for row in rows:
            for config in configs:
                key = config_key(algorithm, config)
                if (key, split, row['clip']) in self.clips:
                    continue
                settings = settings_for(algorithm, config['params'])
                if config.get('full') or split == 'holdout':
                    path = self.model_path(algorithm, preset, settings, split, row)
                else:
                    path = mask_path(self.runner.beam / '{}_{}'.format(algorithm, preset), config['member'], split, row)
                groups.setdefault((row['clip'], str(path)), (row, path, []))[2].append((key, settings))
        tasks = []
        for row, path, items in groups.values():
            kind = 'replay' if Path(path).is_file() else 'record'
            tasks.append((kind, algorithm, row, str(root), str(self.runner.gt_cache), str(path), items))
        if tasks:
            started = time.time()
            records = sum(1 for t in tasks if t[0] == 'record')
            LOG.info('%s %s %s: %d configs, %d tasks (%d recordings)', algorithm, preset, split, len(configs),
                     len(tasks), records)
            tasks.sort(key=lambda t: (t[0] != 'record', -int(t[2].get('frames') or 3000)))
            with ProcessPoolExecutor(max_workers=self.workers, initializer=_init_worker, initargs=(True,)) as pool:
                futures = {pool.submit(_task, t): t for t in tasks}
                for future in as_completed(futures):
                    task = futures[future]
                    try:
                        results = future.result()
                    except Exception:
                        LOG.exception('task failed: %s %s', task[1], task[2]['clip'])
                        continue
                    for key, result in results:
                        self.clips[(key, split, task[2]['clip'])] = result
                        with self.results_path.open('a', encoding='utf-8') as stream:
                            stream.write(json.dumps({'key': key, 'split': split, 'clip': task[2]['clip'],
                                                     'result': result}) + '\n')
            LOG.info('  done in %.0f s', time.time() - started)
        out = {}
        for config in configs:
            key = config_key(algorithm, config)
            clips = [self.clips.get((key, split, r['clip'])) for r in rows]
            if any(c is None for c in clips):
                LOG.error('%s: %d clip results missing on %s', config['name'], sum(c is None for c in clips), split)
                continue
            out[key] = summarize(clips)
        return out

    def summary(self, algorithm, preset, config, splits=SPLITS):
        out = {}
        for split in splits:
            out[split] = self.evaluate(algorithm, preset, [config], split).get(config_key(algorithm, config))
        return out

    def combined(self, algorithm, preset, config, splits=('tune', 'validation')):
        self.summary(algorithm, preset, config, splits)
        key = config_key(algorithm, config)
        clips = [self.clips[(key, s, r['clip'])] for s in splits for r in self.runner.rows(s, preset)]
        return summarize(clips)

    # ---- configurations
    def candidates(self, algorithm, preset):
        """{label: config} with the old tracker (LEGACY_REUSE)."""
        record = json.loads((RESULTS / 'stage45_summary.json').read_text(encoding='utf-8'))['combos'][
            '{}_{}'.format(algorithm, preset)]
        final = record['final']
        base = final['name'].split('|')[0]
        member = next(c['member'] for c in self.runner.stage3_configs(algorithm, preset)
                      if base.startswith(c['name']))
        out = {'final': {'name': final['name'], 'member': member, 'full': final['full'],
                         'params': dict(final['params'], tracker_identity_reuse_frames=LEGACY_REUSE)}}
        if (algorithm, preset) == ('gsoc', 'night'):
            reference = self.runner.reference_config(algorithm)
            keys = [k for k in reference['params'] if k.startswith(('tracker_', 'alert_'))]
            for config in self.runner.stage3_configs(algorithm, preset):
                change = {k: reference['params'][k] for k in keys}
                change.update(min_area_px=80, tracker_identity_reuse_frames=LEGACY_REUSE)
                out['fallback:' + config['name']] = dict(config, name=config['name'] + '|pre_opt_tracking',
                                                         params=dict(config['params'], **change))
        return out

    def pre_optimization(self, algorithm):
        reference = self.runner.reference_config(algorithm)
        return dict(reference, params=dict(reference['params'], tracker_identity_reuse_frames=LEGACY_REUSE))


def set_axis(runner, config, axis, value):
    changed = runner.set_axis(config, axis, value)
    return changed


def axis_value(runner, config, axis):
    return runner.axis_value(config, axis)


# ------------------------------------------------------------------ commands

def _read_summary():
    return json.loads(SUMMARY.read_text(encoding='utf-8')) if SUMMARY.is_file() else {'combos': {}}


def _write_summary(data):
    SUMMARY.write_text(json.dumps(data, indent=1, default=float), encoding='utf-8')


def baseline(stage, combos):
    data = _read_summary()
    for algorithm, preset in combos:
        combo = '{}_{}'.format(algorithm, preset)
        record = data['combos'].setdefault(combo, {})
        record['step1'] = {}
        for label, config in stage.candidates(algorithm, preset).items():
            splits = SPLITS if label == 'final' else ('tune',)
            record['step1'][label] = {s: _short(v) for s, v in stage.summary(algorithm, preset, config, splits).items()}
        if algorithm == 'subsense':
            pre = stage.pre_optimization(algorithm)
            record['step1']['pre_optimization'] = {'holdout': _short(stage.summary(algorithm, preset, pre,
                                                                                    ('holdout',))['holdout'])}
        _write_summary(data)
        LOG.info('%s step 1: %s', combo, {k: {s: (v or {}).get('misses_group') for s, v in d.items()}
                                          for k, d in record['step1'].items()})


def tune(stage, combos):
    data = _read_summary()
    runner = stage.runner
    for algorithm, preset in combos:
        combo = '{}_{}'.format(algorithm, preset)
        record = data['combos'].setdefault(combo, {})
        cands = stage.candidates(algorithm, preset)
        if (algorithm, preset) == ('gsoc', 'night'):
            # the fallback: the best stage-3 combination with pre-opt tracking, chosen on TUNE (step 1)
            fallbacks = [(l, stage.summary(algorithm, preset, c, ('tune',))['tune']) for l, c in cands.items()
                         if l.startswith('fallback:')]
            chosen = best6(fallbacks)
            record['fallback_choice'] = chosen
            cands = {'final': cands['final'], 'fallback': cands[chosen]}
        record['tuned'] = {}
        for label, config in cands.items():
            config = runner.variant(config, {'tracker_identity_reuse_frames': START_REUSE},
                                    config['name'] + '|tracker_identity_reuse_frames={}'.format(START_REUSE))
            steps = []
            for axis, values in TUNE_AXES.items():
                current = axis_value(runner, config, axis)
                current = tuple(current) if isinstance(current, list) else current
                options = [config] + [set_axis(runner, config, axis, v) for v in values if v != current]
                summaries = stage.evaluate(algorithm, preset, options, 'tune')
                named = [(c['name'], summaries[config_key(algorithm, c)]) for c in options
                         if config_key(algorithm, c) in summaries]
                winner = best6(named)
                chosen = next(c for c in options if c['name'] == winner)
                steps.append({'axis': axis, 'from': current, 'to': axis_value(runner, chosen, axis),
                              'tune': {n: s['misses_group'] for n, s in named}})
                LOG.info('%s %s %s: %s -> %s', combo, label, axis, current, axis_value(runner, chosen, axis))
                config = chosen
            record['tuned'][label] = {'name': config['name'], 'member': config['member'],
                                      'full': bool(config.get('full')), 'params': config['params'], 'steps': steps}
        _write_summary(data)


def final(stage, combos):
    data = _read_summary()
    for algorithm, preset in combos:
        combo = '{}_{}'.format(algorithm, preset)
        record = data['combos'][combo]
        log = record['decision_log'] = []
        tuned = {label: dict(c) for label, c in record['tuned'].items()}
        untuned = stage.candidates(algorithm, preset)
        metrics = {}
        chosen_metrics = None   # the chosen configuration when it is not a tuned one
        for label, config in tuned.items():
            metrics[label] = stage.summary(algorithm, preset, config)
        if combo == 'gsoc_day':
            before = stage.combined(algorithm, preset, untuned['final'])
            after = stage.combined(algorithm, preset, tuned['final'])
            use_tuned = better6(after, before)
            log.append('gsoc_day: tuned vs current final on TUNE+VALIDATION: group {} vs {} -> {}'.format(
                after['misses_group'], before['misses_group'], 'tuned' if use_tuned else 'current'))
            chosen = tuned['final'] if use_tuned else untuned['final']
            if not use_tuned:
                chosen_metrics = stage.summary(algorithm, preset, chosen)
        elif combo == 'gsoc_night':
            a = stage.combined(algorithm, preset, tuned['final'])
            b = stage.combined(algorithm, preset, tuned['fallback'])
            first, second = ('final', 'fallback') if not better6(b, a) else ('fallback', 'final')
            log.append('gsoc_night ranking on TUNE+VALIDATION: final group {} / fallback group {} -> {}'.format(
                a['misses_group'], b['misses_group'], first))
            h1, h2 = metrics[first]['holdout'], metrics[second]['holdout']
            if event_rule.worse_on_required(h1, h2):
                log.append('HOLDOUT veto: {} {} vs {} {} GROUP misses -> {}'.format(
                    first, h1['misses_group'], second, h2['misses_group'], second))
                first = second
            chosen = tuned[first]
            record['chosen_label'] = first
        else:
            chosen = tuned['final']
            pre = stage.pre_optimization(algorithm)
            pre = dict(pre, params=dict(pre['params'], tracker_identity_reuse_frames=chosen['params'][
                'tracker_identity_reuse_frames']), name='pre_optimization_' + algorithm)
            pre_metrics = stage.summary(algorithm, preset, pre, ('holdout',))
            record['pre_optimization_holdout'] = _short(pre_metrics['holdout'])
            h = metrics['final']['holdout']
            if event_rule.worse_on_required(h, pre_metrics['holdout']):
                log.append('HOLDOUT veto: final {} vs pre_optimization {} GROUP misses -> pre_optimization'.format(
                    h['misses_group'], pre_metrics['holdout']['misses_group']))
                chosen = pre
                chosen_metrics = stage.summary(algorithm, preset, pre)
            else:
                log.append('HOLDOUT: final {} vs pre_optimization {} GROUP misses -> final kept'.format(
                    h['misses_group'], pre_metrics['holdout']['misses_group']))
        label = record.get('chosen_label', 'final')
        record['chosen'] = {'name': chosen['name'], 'member': chosen['member'], 'full': bool(chosen.get('full')),
                            'params': chosen['params'],
                            'metrics': {s: _short(v) for s, v in (chosen_metrics or metrics.get(label) or {}).items()}}
        record['tuned_metrics'] = {l: {s: _short(v) for s, v in m.items()} for l, m in metrics.items()}
        for line in log:
            LOG.info(line)
        _write_summary(data)


def causes(stage, combos):
    """First stage where each remaining GROUP miss of the chosen finals is lost (diag_stage45)."""
    from tools.opt.diag_stage45 import STAGE_ORDER, _run_diag, classify
    data = _read_summary()
    tasks = []
    for algorithm, preset in combos:
        combo = '{}_{}'.format(algorithm, preset)
        chosen = data['combos'][combo]['chosen']
        settings = settings_for(algorithm, chosen['params'])
        for split in SPLITS:
            root = CLIPS_ROOT if split == 'holdout' else stage.runner.root
            for row in stage.runner.rows(split, preset):
                if chosen.get('full') or split == 'holdout':
                    path = stage.model_path(algorithm, preset, settings, split, row)
                else:
                    path = mask_path(stage.runner.beam / '{}_{}'.format(algorithm, preset), chosen['member'], split, row)
                tasks.append((combo, split, ('replay', algorithm, row, str(root), str(stage.runner.gt_cache),
                                              str(path), settings)))
    counts = {}
    with ProcessPoolExecutor(max_workers=stage.workers, initializer=_init_worker, initargs=(True,)) as pool:
        futures = {pool.submit(_run_diag, t[2]): t for t in tasks}
        for future in as_completed(futures):
            combo, split, task = futures[future]
            try:
                out = future.result()
            except Exception:
                LOG.exception('causes failed: %s %s', combo, task[2]['clip'])
                continue
            missed, _ = classify(out, int(task[6]['min_area_px']))
            bucket = counts.setdefault(combo, {}).setdefault(split, {c: 0 for c in STAGE_ORDER})
            bucket.setdefault('misses_group', 0)
            bucket['misses_group'] += out['score']['misses_group']
            for m in missed:
                bucket[m['cause']] += 1
                key = 'detail:{}:{}'.format(m['cause'], m['detail']) if m['detail'] else None
                if key:
                    bucket[key] = bucket.get(key, 0) + 1
    for combo, item in counts.items():
        data['combos'][combo]['remaining_causes'] = item
        LOG.info('%s remaining causes: %s', combo, item)
    _write_summary(data)


# Motion invariants of tests/test_motion_confirmation.py override the ranking: a walker
# (0.027-0.033 body/frame) confirms within 20 frames and +-3 px sway never confirms. A max window of
# 8 frames fails the walker for every displacement that rejects the sway; (4, 16) with 0.25 passes both.
MOTION_FLOOR = {'tracker_stat_window_max': 16, 'tracker_min_displacement_bodies': 0.25}


def motion_override(stage, combos):
    """Raise the chosen tracker settings to MOTION_FLOOR and re-score them (replay)."""
    data = _read_summary()
    for algorithm, preset in combos:
        record = data['combos']['{}_{}'.format(algorithm, preset)]
        chosen = record['chosen']
        params = dict(chosen['params'])
        settings = settings_for(algorithm, params)
        changes = {}
        window_min = int(settings['tracker_stat_window_min'])
        if int(settings['tracker_stat_window_max']) < MOTION_FLOOR['tracker_stat_window_max']:
            changes['tracker_stat_window'] = [window_min, MOTION_FLOOR['tracker_stat_window_max']]
        if float(settings['tracker_min_displacement_bodies']) < MOTION_FLOOR['tracker_min_displacement_bodies']:
            changes['tracker_min_displacement_bodies'] = MOTION_FLOOR['tracker_min_displacement_bodies']
        if not changes:
            continue
        params.update(changes)
        config = {'name': chosen['name'] + '|motion_floor', 'member': chosen['member'], 'full': chosen['full'],
                  'params': params}
        metrics = stage.summary(algorithm, preset, config)
        record['decision_log'].append('motion floor {}: GROUP misses {} -> {}'.format(
            changes, {s: m['misses_group'] for s, m in chosen['metrics'].items()},
            {s: m['misses_group'] for s, m in metrics.items()}))
        record['chosen'] = dict(chosen, name=config['name'], params=params,
                                metrics={s: _short(v) for s, v in metrics.items()})
        LOG.info('%s %s', record['decision_log'][-1], algorithm + '_' + preset)
    _write_summary(data)


# ------------------------------------------------------------------ outputs

# blur: SuBSENSE ignores it (its value would only move GSOC and MOG2);
# blob_merge_distance: product decision in CLAUDE.md, default stays 16 (the preset carries its own value).
KEEP_DEFAULTS = ('preprocessing_blur_size', 'blob_merge_distance', 'min_area_px')
PARAMS_FILE = Path(__file__).resolve().parents[2] / 'params.py'


def preset_values(algorithm, params):
    """Registry values of a configuration; evaluation-only switches keep the pre-optimization values."""
    from params import PARAM_SPECS
    from tools.opt.run_stage45 import DISABLED, current_keys, pre_optimization
    settings = settings_for(algorithm, params)
    values = {k: settings[k] for k in PARAM_SPECS if k in settings}
    reference = current_keys(pre_optimization(algorithm))
    for key in DISABLED:
        if key in reference:
            values[key] = reference[key]
    return values


def patch_default(text, key, value):
    """params.py text with the literal default of ``key`` replaced (the 4th _spec argument)."""
    import re
    pattern = re.compile(r"(_spec\(\s*'" + re.escape(key) + r"',\s*'[^']*',\s*'\w+',\s*)([^,\n]+)(,)")
    match = pattern.search(text)
    if match is None:
        raise KeyError('no _spec default for ' + key)
    return text[:match.start(2)] + repr(value) + text[match.end(2):]


def write_outputs(stage, combos, speed):
    from params import PARAM_SPECS
    from tools.opt.run_stage45 import DISABLED, _commit, _now
    from tools.presets import write_preset
    data = _read_summary()
    written = {}
    for algorithm, preset in combos:
        combo = '{}_{}'.format(algorithm, preset)
        record = data['combos'][combo]
        chosen = record['chosen']
        values = preset_values(algorithm, chosen['params'])
        meta = {'commit': _commit(), 'date': _now(), 'algorithm': algorithm, 'preset': preset,
                'source': 'tools/opt/stage6_final.py', 'config': chosen['name'],
                'metrics': chosen['metrics'], 'p95_ms_clean': (speed.get(combo) or {}).get('whole', {}).get('95'),
                'decision': record.get('decision_log'), 'evaluated_with': dict(DISABLED),
                'note': 'evaluation-only switches (evaluated_with) are stored with the pre-optimization values'}
        path = Path(__file__).resolve().parents[2] / 'presets' / '{}.json'.format(combo)
        write_preset(path, values, meta)
        written[combo] = values
        LOG.info('preset written: %s', path)
    if 'subsense_day' in written:
        text = PARAMS_FILE.read_text(encoding='utf-8')
        changed = {}
        for key, value in written['subsense_day'].items():
            spec = PARAM_SPECS.get(key)
            if spec is None or key.startswith('mog2_') or key in KEEP_DEFAULTS or spec.default == value:
                continue
            if isinstance(spec.default, float) and not isinstance(value, bool):
                value = float(value)
            text = patch_default(text, key, value)
            changed[key] = {'old': spec.default, 'new': value}
        PARAMS_FILE.write_text(text, encoding='utf-8')
        data['params_defaults_changed'] = dict(data.get('params_defaults_changed') or {}, **changed)
        LOG.info('params.py defaults changed: %s', json.dumps(changed, default=str))
    _write_summary(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('baseline', 'tune', 'final', 'override', 'speed', 'causes', 'write'))
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--only', default=None, help='alg:preset[,alg:preset]')
    args = parser.parse_args(argv)
    setup_logging(RUNS / 'stage6.log')
    combos = COMBOS if not args.only else [tuple(c.split(':')) for c in args.only.split(',')]
    stage = Stage6(workers=args.workers)
    if args.command == 'speed':
        from tools.opt.diag_stage45 import speed as measure
        data = _read_summary()
        configs = {'{}_{}'.format(a, p): data['combos']['{}_{}'.format(a, p)]['chosen'] for a, p in combos}
        measure(stage.runner, combos, configs=configs, out_name='speed6.json', probe_repeat=False)
        return
    if args.command == 'write':
        speed_file = RUNS / 'diag' / 'speed6.json'
        speed = json.loads(speed_file.read_text(encoding='utf-8')) if speed_file.is_file() else {}
        write_outputs(stage, combos, speed)
        return
    {'baseline': baseline, 'tune': tune, 'final': final, 'override': motion_override, 'causes': causes}[args.command](stage, combos)


if __name__ == '__main__':
    main()
