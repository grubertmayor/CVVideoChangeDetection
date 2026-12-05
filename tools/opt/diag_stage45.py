"""Stage 4-5 review diagnostics (no parameter changes).

  baseline  evaluate presets/pre_optimization.json separately per algorithm
            (full pipeline, TUNE / VALIDATION / HOLDOUT) and re-apply the
            safety guard and the HOLDOUT-regression check to the 4 finals.
  misses    first pipeline stage where every missed GROUP event is lost
            (--which final,pre; resumable: datasets/stage_runs/diag/misses.jsonl).
  speed     whole-pipeline and per-stage times of each final, one process.
  report    datasets/stage_runs/diag/report.txt and the example images.

Results go to datasets/stage_runs/diag/ and reuse the stage-45 result cache.
"""

import mkl_compat  # noqa: F401  (before numpy)

import argparse
import json
import logging
from pathlib import Path

from tools.opt import event_rule
from tools.opt.event_eval import SHORT_FRAMES
from tools.opt.run_stage45 import COMBOS, RUN_DIR, RESULTS, RUNS, Runner, _short, config_key, setup_logging

LOG = logging.getLogger('stage45')
DIAG = RUNS / 'diag'
SPLITS = ('tune', 'validation', 'holdout')
# the configuration the safety guard rejected for GSOC day (stage45_report.txt)
GSOC_DAY_GUARDED = ('search_open5_close13_d18_f0.2', [
    ('tracker_type', 'ocsort'), ('tracker_min_displacement_bodies', 0.15), ('tracker_t_stat_min', 3.0),
    ('tracker_stat_window', (6, 32)), ('tracker_max_age', 15), ('blob_merge_distance', 16), ('fill_ratio', 0.3)])


FAIL_ORDER = ('window', 'displacement', 't_stat', 'straightness', 'max_step')
CONDITION_NAMES = {'net_body': 'displacement', 't_stat': 't_stat', 'straightness': 'straightness',
                   'max_step': 'max_step'}


def first_lost_stage(frames, cover_share, min_area, confirmed_after=False, alert_fate=None):
    """(cause, detail): the first pipeline stage a missed object never passes.

    frames: one record per frame of the object's detection window:
      raw    share of the object's pixels in the model foreground
      pre    (area, fill) of the object's blob after morphology, before the
             size / fill / max-area filters, or None
      final  the blob survived the filters; merged: that blob also holds
             another object; track: id of the matched identity or None;
      confirmed: that identity is confirmed; fails: failed confirmation tests."""
    if not any(f['raw'] >= cover_share for f in frames):
        return 'model', ''
    blobs = [f for f in frames if f['pre'] is not None]
    if not blobs:
        return 'size', 'morphology'
    final = [f for f in frames if f['final']]
    if not final:
        small = all(f['pre'][0] < min_area for f in blobs)
        return 'size', 'min_area' if small else 'fill/max_area'
    if all(f['merged'] for f in final):
        return 'merged', ''
    if not any(f['confirmed'] for f in frames):
        if confirmed_after:
            return 'late', ''
        tracks = {f['track'] for f in frames if f['track'] is not None}
        if not tracks:
            return 'not_confirmed', 'not tracked'
        if len(tracks) > 1:
            return 'not_confirmed', 'track fragmented (new identity)'
        counts = {}
        for f in frames:
            for name in f['fails']:
                counts[name] = counts.get(name, 0) + 1
        if not counts:
            return 'not_confirmed', 'unknown'
        return 'not_confirmed', max(FAIL_ORDER, key=lambda n: (counts.get(n, 0), -FAIL_ORDER.index(n)))
    if alert_fate:
        return 'suppressed', alert_fate
    return 'other', ''


# ------------------------------------------------------------------ per-clip instrumentation

COVER_SHARE = 0.5          # mask_metrics.COVER_SHARE: share of the object's pixels
BOX_COVER_SHARE = 0.25     # HOLDOUT has boxes only: share of the box area [ПРИПУЩЕННЯ]
MERGE_SHARE = 0.5          # the object's blob holds >= half of another object's box [ПРИПУЩЕННЯ]
TRACK_IOU = 0.2            # identity box vs GT box (or GT centre inside) [ПРИПУЩЕННЯ]
CROP_PAD = 1.0             # crop = GT box grown by this many box sizes on each side


def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _inside_share(box, other):
    """Share of ``other``'s area inside ``box``."""
    ix = max(0.0, min(box[2], other[2]) - max(box[0], other[0]))
    iy = max(0.0, min(box[3], other[3]) - max(box[1], other[1]))
    area = max(1e-9, (other[2] - other[0]) * (other[3] - other[1]))
    return ix * iy / area


def _blob_of(blobs, ys, xs):
    """(blob, object pixels in its box) holding most of the object's foreground pixels."""
    best, count = None, 0
    for blob in blobs:
        inside = int(((xs >= blob.minX) & (xs < blob.maxX) & (ys >= blob.minY) & (ys < blob.maxY)).sum())
        if inside > count:
            best, count = blob, inside
    return best, count


def _fails(metrics):
    if metrics.get('reason') in ('insufficient_history', 'zero_time_span') or not metrics.get('conditions'):
        return ['window']
    return [CONDITION_NAMES[k] for k, ok in metrics['conditions'].items() if not ok and k in CONDITION_NAMES]


def _crop(image, box, shape):
    w, h = box[2] - box[0], box[3] - box[1]
    x0 = int(max(0, box[0] - CROP_PAD * w)); x1 = int(min(shape[1], box[2] + CROP_PAD * w))
    y0 = int(max(0, box[1] - CROP_PAD * h)); y1 = int(min(shape[0], box[3] + CROP_PAD * h))
    return [x0, y0, x1, y1], (None if image is None else image[y0:y1, x0:x1].copy())


def diag_clip(task):
    """Per-object stage records of one clip for one configuration."""
    import copy
    import zlib

    import numpy as np

    from frame_processor import BaseProcessor
    from library.Blob import extract_blobs
    from tools.eval_events import create_processor, iter_frames
    from tools.opt.event_eval import _attribute, score
    from tools.opt.event_groups import groups
    from tools.opt.object_masks import MaskReader
    from tools.opt.replay import replay_processor
    from tools.opt.run_stage45 import _alerts, _ground_truth, _prepare
    from tools.opt.search import load_masks

    kind, algorithm, row, root, gt_cache, mask_file, settings = task
    gt, roi = _ground_truth(row, root, gt_cache)
    first_eval, last_eval = int(row['eval_first']), int(row['eval_last'])
    watched = {oid: m for oid, m in gt['meta'].items() if m['tier'] == 'required' and m['first_at_size'] is not None
               and m['last'] >= first_eval and m['first'] <= last_eval}
    procedural = gt.get('procedural') is not None
    reader = MaskReader(Path(root) / row['masks']) if row.get('masks') else None
    label_of = {m['id']: int(k) for k, m in reader.instances.items()} if reader else {}
    raw_masks = load_masks(Path(mask_file)) if kind == 'replay' else None
    if kind == 'replay':
        processor, _check = replay_processor(algorithm, settings, raw_masks, tracker=settings['tracker_type'])
        frames = None
    else:
        processor = create_processor(algorithm, settings['tracker_type'], settings)
        frames = iter_frames(Path(root) / row['clip'])
    _prepare(processor, float(row['fps']))
    seen = {}
    model = processor._model

    class Capture:
        def apply(self, *args, **kwargs):
            mask = model.apply(*args, **kwargs)
            seen['raw'] = mask
            return mask

        def __getattr__(self, name):
            return getattr(model, name)

    processor._model = Capture()
    wrapper = processor._model

    def extract(mask, timer):
        seen['morph'] = mask
        BaseProcessor._extract_blobs(processor, mask, timer)
    processor._extract_blobs = extract
    min_distance = int(settings.get('blob_merge_distance', 16))
    min_area = int(settings['min_area_px'])
    records = {oid: [] for oid in watched}
    tracks_of = {oid: {} for oid in watched}       # identity id -> frames matched
    snapshots = {}
    alerts = []
    n_frames = len(raw_masks) if raw_masks is not None else None
    number = 0
    stand_in = None
    while True:
        if frames is not None:
            frame = next(frames, None)
            if frame is None:
                break
        else:
            if number >= n_frames:
                break
            if stand_in is None:
                stand_in = np.zeros(next(m.shape for m in raw_masks if m is not None)[:2] + (3,), np.uint8)
            frame = stand_in
        number += 1
        seen.clear()
        if processor._model is not wrapper:          # the processor recreated its model (reset)
            model = processor._model
            processor._model = wrapper = Capture()
        result = processor.process_frame(frame, use_artifact_filter=False, frame_idx=number)
        alerts.extend(_alerts(processor, result, number))
        if procedural or number < first_eval or number > last_eval or 'morph' not in seen:
            continue
        objects = gt['objects'].get(str(number), [])
        present = [b for b in objects if b[4] in watched]
        if not present:
            continue
        raw = seen.get('raw')
        raw = (raw > 127) if raw is not None else None
        morph = seen['morph'] > 127
        labels = reader.frame(number) if reader is not None else None
        pre_blobs = None
        sticky = processor._sticky
        for box in present:
            oid = box[4]
            meta = watched[oid]
            if number < meta['first_at_size']:
                continue
            if labels is not None and oid in label_of:
                pixels = labels == label_of[oid]
                share = COVER_SHARE
            else:
                pixels = np.zeros(morph.shape, bool)
                pixels[int(box[1]):int(box[3]), int(box[0]):int(box[2])] = True
                share = BOX_COVER_SHARE
            visible = int(pixels.sum())
            if not visible:
                continue
            cover = float((raw & pixels).sum()) / visible if raw is not None and raw.shape == pixels.shape else 0.0
            ys, xs = np.nonzero(morph & pixels)
            pre = final = None
            merged = False
            if ys.size:
                if pre_blobs is None:
                    pre_blobs = extract_blobs(seen['morph'], min_distance=min_distance, min_area=None)
                blob, _ = _blob_of(pre_blobs, ys, xs)
                if blob is not None:
                    pre = (int(blob.area), float(blob.fill))
                fblob, _ = _blob_of(processor.blobs, ys, xs)
                if fblob is not None:
                    fbox = (fblob.minX, fblob.minY, fblob.maxX, fblob.maxY)
                    final = fbox
                    merged = any(o[4] != oid and _inside_share(fbox, o[:4]) >= MERGE_SHARE for o in objects)
            track = None
            confirmed = False
            fails = []
            if sticky is not None:
                best = 0.0
                for identity in sticky.identities.values():
                    if identity['last_box_frame'] != number or identity['box'] is None:
                        continue
                    tb = identity['box']
                    iou = _iou(tb, box[:4])
                    cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
                    if iou < TRACK_IOU and tb[0] <= cx < tb[2] and tb[1] <= cy < tb[3]:
                        iou = TRACK_IOU            # GT centre inside the track box
                    if iou >= TRACK_IOU and iou > best:
                        best, track = iou, identity
                if track is not None:
                    confirmed = bool(track['ever_confirmed'])
                    if not confirmed:
                        confirmer = copy.copy(sticky.confirmer)
                        fails = _fails(StickyMetrics.metrics(sticky, confirmer, track['frames'], number))
                    tracks_of[oid][track['id']] = tracks_of[oid].get(track['id'], 0) + 1
            records[oid].append({'frame': number, 'raw': round(cover, 3), 'pre': pre, 'final': final is not None,
                                 'merged': merged, 'track': None if track is None else track['id'],
                                 'confirmed': confirmed, 'fails': fails, 'share': share})
            # one snapshot per object: the frame where it got furthest (ties: best coverage)
            level = (confirmed, track is not None, final is not None and not merged, final is not None,
                     pre is not None, cover)
            if oid not in snapshots or level > snapshots[oid]['level']:
                crop_box, mask_crop = _crop(seen['morph'], box, morph.shape)
                _, raw_crop = _crop(seen.get('raw'), box, morph.shape)
                snapshots[oid] = {'level': level, 'frame': number, 'box': [float(v) for v in box[:4]],
                                  'crop': crop_box, 'shape': list(mask_crop.shape),
                                  'morph': zlib.compress(np.packbits(mask_crop > 127).tobytes()).hex(),
                                  'raw': None if raw_crop is None else
                                  zlib.compress(np.packbits(raw_crop > 127).tobytes()).hex()}
    if reader is not None:
        reader.close()
    result = score(row, gt, alerts, min_distance, roi)

    def boxes_at(oid, frame_no):
        for b in gt['objects'].get(str(frame_no), []):
            if b[4] == oid:
                return b[:4]
        return None
    found = groups(result['events'], boxes_at, float(row['fps']), min_distance)
    # what happened to every alert of every identity
    fates = {}
    for frame_no, track_id, abox in alerts:
        if frame_no < first_eval or frame_no > last_eval:
            continue
        kind_, oid = _attribute(gt, frame_no, abox, roi)
        fates.setdefault(track_id, []).append((frame_no, kind_, oid))
    last_confirm = {}
    if processor._sticky is not None:
        for identity in processor._sticky.identities.values():
            last_confirm[identity['id']] = identity['ever_confirmed']
    for snap in snapshots.values():
        snap['level'] = [bool(v) if not isinstance(v, float) else v for v in snap['level']]
    return {'clip': row['clip'], 'fps': float(row['fps']), 'score': result, 'groups': found, 'records': records, 'tracks': tracks_of, 'fates': fates,
            'alerts': alerts, 'snapshots': snapshots, 'frames': number,
            'procedural': procedural}


class StickyMetrics:
    @staticmethod
    def metrics(sticky, confirmer, frames, frame_index):
        window = max(confirmer.stat_window_max, confirmer.min_hits)
        indices = list(range(int(frame_index) - window + 1, int(frame_index) + 1))
        return confirmer.metrics([frames.get(i) for i in indices], indices)


def summary_file():
    return json.loads((RESULTS / 'stage45_summary.json').read_text(encoding='utf-8'))


def guarded_gsoc_day(runner):
    base, changes = GSOC_DAY_GUARDED
    config = next(c for c in runner.stage3_configs('gsoc', 'day') if c['name'] == base)
    for axis, value in changes:
        config = runner.set_axis(config, axis, value) if axis != 'tracker_type' else \
            runner.variant(config, {axis: value}, config['name'] + '_' + value)
    return dict(config, full=True, name=config['name'] + '|guard')


def baseline(runner):
    summary = summary_file()
    out = {}
    for algorithm, preset in COMBOS:
        combo = '{}_{}'.format(algorithm, preset)
        record = summary['combos'][combo]
        reference = runner.reference_config(algorithm)
        ref = {s: runner.evaluate(algorithm, [reference], s, preset).get(config_key(reference)) for s in SPLITS}
        guard_val = record.get('guard_validation_full')
        holdout_final = (record.get('holdout') or {}).get('final')
        item = {'pre_optimization': {s: _short(v) for s, v in ref.items()},
                'old_pre_optimization': record.get('pre_optimization'),
                'guard_validation_full': guard_val,
                'guard_fails': bool(guard_val) and event_rule.worse_on_required(guard_val, ref['validation']),
                'old_fallback': bool(record.get('fallback')),
                'holdout_final': holdout_final,
                'holdout_regression': bool(holdout_final) and event_rule.worse_on_required(holdout_final, ref['holdout']),
                'old_holdout_regression': bool(record.get('holdout_regression'))}
        if combo == 'gsoc_day':
            guarded = guarded_gsoc_day(runner)
            key = config_key(guarded)
            if (key, 'validation', runner.rows('validation', 'day')[0]['clip']) not in runner.store.clips:
                LOG.warning('gsoc day guarded config not found in the cache; it will be re-run')
            item['guarded'] = {s: _short(runner.evaluate('gsoc', [guarded], s, 'day').get(key)) for s in SPLITS}
            item['guarded_name'] = guarded['name']
        out[combo] = item
        LOG.info('%s: guard fails %s (was fallback %s); holdout regression %s (was %s)', combo, item['guard_fails'],
                 item['old_fallback'], item['holdout_regression'], item['old_holdout_regression'])
    DIAG.mkdir(parents=True, exist_ok=True)
    (DIAG / 'baseline.json').write_text(json.dumps(out, indent=1), encoding='utf-8')
    return out


# ------------------------------------------------------------------ misses

STAGE_ORDER = ('model', 'size', 'merged', 'not_confirmed', 'late', 'suppressed', 'other')


def final_config(record):
    final = record['final']
    return {'name': final['name'], 'member': final['name'].split('_')[0], 'full': final['full'],
            'params': final['params']}


def _member(runner, algorithm, preset, config):
    """Stage-1 member of a carried configuration (its mask folder)."""
    base = config['name'].split('|')[0]
    for candidate in runner.stage3_configs(algorithm, preset):
        if base.startswith(candidate['name']):
            return candidate['member']
    raise KeyError('no stage-3 member for ' + config['name'])


def miss_tasks(runner, combos, which=('final', 'pre')):
    from tools.opt.run_stage45 import settings_for
    from tools.opt.stage1_beam import mask_path
    summary = summary_file()
    tasks = []
    for algorithm, preset in combos:
        record = summary['combos']['{}_{}'.format(algorithm, preset)]
        configs = {'final': final_config(record), 'pre': runner.reference_config(algorithm)}
        for label in which:
            config = configs[label]
            if label == 'final':
                config['member'] = _member(runner, algorithm, preset, config)
            settings = settings_for(algorithm, config['params'])
            for split in SPLITS:
                holdout = split == 'holdout'
                root = runner.clips_root if holdout else runner.root
                for row in runner.rows(split, preset):
                    if config.get('full') or holdout:
                        task = ('full', algorithm, row, str(root), str(runner.gt_cache), None, settings)
                    else:
                        path = mask_path(runner.beam / '{}_{}'.format(algorithm, preset), config['member'], split, row)
                        task = ('replay', algorithm, row, str(root), str(runner.gt_cache), str(path), settings)
                    frames = int(row.get('frames') or int(row['eval_last']) + 1)
                    tasks.append({'combo': '{}_{}'.format(algorithm, preset), 'which': label, 'split': split,
                                  'preset': preset, 'root': str(root), 'task': task, 'frames': frames,
                                  'cost': frames * (0.2 if task[0] == 'replay' else 1.0)
                                  * (2.0 if algorithm == 'subsense' else 1.0)})
    return tasks


def _run_diag(task):
    return diag_clip(task)


def classify(out, min_area):
    """[miss record] per missed GROUP and [tta record] per detected required event."""
    events = {e['id']: e for e in out['score']['events']}
    misses, ttas = [], []
    for group in out['groups']:
        members = [events[o] for o in group]
        if any(e['detected'] for e in members):
            continue
        best = None
        for event in members:
            oid = event['id']
            frames = out['records'].get(oid) or []
            if out['procedural'] or not frames:
                cause = ('other', 'procedural clip, no boxes' if out['procedural'] else 'no frames at size')
            else:
                first, last = frames[0]['frame'], frames[-1]['frame']
                matched = set(out['tracks'].get(oid, {}))
                after, fate = False, None
                before, inside = False, []
                for track in sorted(matched, key=str):
                    for frame_no, kind, target in out['fates'].get(track, []):
                        if frame_no > last:
                            after = True
                        elif frame_no < first:
                            before = True
                        else:
                            inside.append((frame_no, kind))
                if inside:                   # the first in-window alert of a matched identity
                    fate = {'ignored': 'ignored (ROI / dont-care)', 'false_alarm': 'attributed as false alarm'} \
                        .get(min(inside)[1], 'attributed to another object')
                elif before:
                    fate = 'identity alerted before the object'
                if fate is None and any(f['confirmed'] for f in frames):
                    fate = 'confirmed identity, no alert of its own'
                cause = first_lost_stage(frames, frames[0]['share'], min_area, after, fate)
            rank = STAGE_ORDER.index(cause[0])
            if best is None or rank > best[0]:
                best = (rank, cause, event)
        _, cause, event = best
        misses.append({'clip': out['clip'], 'group': group, 'cause': cause[0], 'detail': cause[1],
                       'short': max(e['at_size'] for e in members) < SHORT_FRAMES, 'object': event['id'],
                       'kind': event['kind'], 'snapshot': out['snapshots'].get(event['id'])})
    for event in events.values():
        if event['tier'] != 'required' or not event['detected']:
            continue
        frames = out['records'].get(event['id']) or []
        tracked = [f['frame'] for f in frames if f['track'] is not None and f['final']]
        blob = [f['frame'] for f in frames if f['final']]
        ttas.append({'clip': out['clip'], 'fps': out['fps'], 'object': event['id'], 'first': event['first'], 'alert': event['alert'],
                     'first_blob': blob[0] if blob else None, 'first_track': tracked[0] if tracked else None,
                     'tta_ms': event['tta_ms'], 'short': event['at_size'] < SHORT_FRAMES})
    return misses, ttas


def misses(runner, combos, which):
    from concurrent.futures import ProcessPoolExecutor, as_completed
    from tools.opt.search import _init_worker
    import time
    tasks = sorted(miss_tasks(runner, combos, which), key=lambda t: -t['cost'])
    LOG.info('miss diagnosis: %d clip tasks (%d frames)', len(tasks), sum(t['frames'] for t in tasks))
    DIAG.mkdir(parents=True, exist_ok=True)
    out_path = DIAG / 'misses.jsonl'
    done = set()
    if out_path.is_file():
        for line in out_path.read_text(encoding='utf-8').splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                LOG.warning('skipping a damaged diagnosis line (%d chars)', len(line))
                continue
            done.add((item['combo'], item['which'], item['split'], item['clip']))
    todo = [t for t in tasks if (t['combo'], t['which'], t['split'], t['task'][2]['clip']) not in done]
    started = time.time()
    with ProcessPoolExecutor(max_workers=runner.workers, initializer=_init_worker, initargs=(True,)) as pool:
        futures = {pool.submit(_run_diag, t['task']): t for t in todo}
        for index, future in enumerate(as_completed(futures), start=1):
            t = futures[future]
            try:
                out = future.result()
            except Exception:
                LOG.exception('diag failed: %s %s %s', t['combo'], t['which'], t['task'][2]['clip'])
                continue
            missed, ttas = classify(out, int(t['task'][6]['min_area_px']))
            score_ = out['score']
            item = {'combo': t['combo'], 'which': t['which'], 'split': t['split'], 'clip': out['clip'],
                    'root': t['root'], 'mode': t['task'][0], 'misses_group': score_['misses_group'],
                    'misses_strict': score_['misses_strict'], 'false_alarms': score_['false_alarms'],
                    'minutes': score_['minutes'], 'required': sum(1 for e in score_['events'] if e['tier'] == 'required'),
                    'misses': missed, 'tta': ttas}
            with out_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(item) + '\n')
            LOG.info('diag %d/%d %s %s %s %s: %d group misses (%.0f s)', index, len(todo), t['combo'], t['which'],
                     t['split'], out['clip'], score_['misses_group'], time.time() - started)


# ------------------------------------------------------------------ speed

SPEED_CLIPS = {
    'day': [('tune', 'composite/day_dynamicBackground_overpass.mp4'), ('tune', 'composite/day_dynamicBackground_boats.mp4'),
            ('holdout', 'composite/day_dynamicBackground_fall.mp4')],
    'night': [('tune', 'composite/nightcolor_nightVideos_streetCornerAtNight.mp4'),
              ('tune', 'composite/night_dynamicBackground_boats.mp4'),
              ('holdout', 'composite/night_nightVideos_tramStation.mp4')],
}
SPEED_FRAMES = 1000
SPEED_SKIP = 150           # frames after the processor's own warm-up that are not timed
STAGES = ('apply_prep', 'blur', 'apply', 'morph', 'blobs', 'filter', 'track', 'mask')


def _pct(values, q):
    import numpy as np
    return float(np.percentile(values, q)) if len(values) else float('nan')


def speed(runner, combos, configs=None, out_name='speed.json', probe_repeat=True):
    """Whole-pipeline and per-stage times of each final (or ``configs``: {combo: config}),
    one process, default OpenCV threads."""
    import time

    import cv2
    import numpy as np

    from tools.eval_events import configure_determinism, create_processor, iter_frames
    from tools.opt.run_stage45 import _prepare, settings_for
    configure_determinism(False)
    cv2.setNumThreads(-1)
    summary = summary_file()
    out = {}
    for algorithm, preset in combos:
        combo = '{}_{}'.format(algorithm, preset)
        config = configs[combo] if configs else final_config(summary['combos'][combo])
        settings = settings_for(algorithm, config['params'])
        whole, stages, per_clip = [], {s: [] for s in STAGES + ('other',)}, {}
        for split, clip in SPEED_CLIPS[preset]:
            root = runner.clips_root if split == 'holdout' else runner.root
            row = next(r for r in runner.rows(split, preset) if r['clip'] == clip)
            processor = create_processor(algorithm, settings['tracker_type'], settings)
            _prepare(processor, float(row['fps']))
            timed, after_warmup = [], 0
            for number, frame in enumerate(iter_frames(Path(root) / clip), start=1):
                started = time.perf_counter()
                result = processor.process_frame(frame, use_artifact_filter=False, frame_idx=number)
                ms = (time.perf_counter() - started) * 1000.0
                if result.get('warmup_reason') or result.get('calibrating'):
                    continue
                after_warmup += 1
                if after_warmup <= SPEED_SKIP:
                    continue
                timings = result.get('timings') or {}
                timed.append(ms)
                for stage in STAGES:
                    stages[stage].append(float(timings.get(stage, 0.0)))
                stages['other'].append(ms - sum(float(timings.get(s, 0.0)) for s in STAGES))
                if len(timed) >= SPEED_FRAMES:
                    break
            whole.extend(timed)
            windows = [_pct(timed[i:i + 300], 95) for i in range(0, max(1, len(timed) - 299), 50)]
            per_clip[clip] = {'frames': len(timed), 'p50': _pct(timed, 50), 'p95': _pct(timed, 95),
                              'p99': _pct(timed, 99), 'p95_300_min': min(windows), 'p95_300_max': max(windows)}
            LOG.info('speed %s %s: %d frames p50 %.1f p95 %.1f p99 %.1f (300-frame p95 %.1f..%.1f)', combo, clip,
                     len(timed), per_clip[clip]['p50'], per_clip[clip]['p95'], per_clip[clip]['p99'],
                     min(windows), max(windows))
        out[combo] = {'config': config['name'], 'whole': {q: _pct(whole, q) for q in (50, 95, 99)},
                      'frames': len(whole), 'stages': {s: {q: _pct(v, q) for q in (50, 95, 99)} for s, v in stages.items()},
                      'clips': per_clip,
                      'stored_p95': None if configs else summary['combos'][combo]['final']['p95_ms']}
    # the stage-4 probe repeated on the config with the 35.8 / 52.0 / 59.2 ms spread
    probe = {}
    if probe_repeat and ('subsense', 'day') in combos:
        config = next(c for c in runner.stage3_configs('subsense', 'day') if c['name'] == 'defaults_open7_close0_d16_f0.0')
        config = runner.variant(config, {'tracker_type': 'ocsort'}, config['name'] + '_ocsort')
        probe['runs'] = [runner_probe(runner, 'subsense', 'day', config) for _ in range(5)]
        LOG.info('probe repeat defaults_open7_close0_d16_f0.0_ocsort: %s', probe['runs'])
    out['probe'] = probe
    DIAG.mkdir(parents=True, exist_ok=True)
    (DIAG / out_name).write_text(json.dumps(out, indent=1), encoding='utf-8')
    return out


def runner_probe(runner, algorithm, preset, config):
    """The stage-4 p95 probe (run_stage45.Runner.p95) without its cache: one run."""
    import time

    import numpy as np

    from tools.eval_events import create_processor, iter_frames
    from tools.opt.run_stage45 import PROBE_FRAMES, PROBE_WARMUP, _prepare, settings_for
    rows = [r for r in runner.rows('tune', preset) if r['source'].startswith('stage1_')]
    row = max(rows, key=lambda r: int(r.get('frames') or 0))
    settings = settings_for(algorithm, config['params'])
    start = max(1, int(row['eval_first']) - PROBE_WARMUP)
    processor = create_processor(algorithm, settings['tracker_type'], settings)
    _prepare(processor, float(row['fps']))
    times = []
    for number, frame in enumerate(iter_frames(runner.root / row['clip']), start=1):
        if number < start:
            continue
        if number >= start + PROBE_WARMUP + PROBE_FRAMES:
            break
        started = time.perf_counter()
        processor.process_frame(frame, use_artifact_filter=False, frame_idx=number)
        if number >= start + PROBE_WARMUP:
            times.append((time.perf_counter() - started) * 1000.0)
    return round(float(np.percentile(times, 95)), 1)


# ------------------------------------------------------------------ report

def poisson_interval(count, hours, level=0.95):
    """Exact (Garwood) interval of a rate per hour."""
    from scipy.stats import chi2
    alpha = 1.0 - level
    low = 0.0 if count == 0 else chi2.ppf(alpha / 2, 2 * count) / 2.0
    high = chi2.ppf(1 - alpha / 2, 2 * count + 2) / 2.0
    return low / hours, high / hours


def _table(header, rows):
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows)] if rows else [len(h) for h in header]
    line = lambda r: '  '.join(str(v).ljust(w) for v, w in zip(r, widths)).rstrip()
    return [line(header), line(['-' * w for w in widths])] + [line(r) for r in rows]


def _unpack(hexdata, shape):
    import zlib

    import numpy as np
    bits = np.unpackbits(np.frombuffer(zlib.decompress(bytes.fromhex(hexdata)), np.uint8))
    return bits[:shape[0] * shape[1]].reshape(shape).astype(bool)


def render(item, path, scale=4):
    """Crop of the video frame: post-morphology mask red, raw model mask blue, GT box green."""
    import cv2
    import numpy as np

    from tools.eval_events import iter_frames
    snap = item['snapshot']
    frame = None
    for number, image in enumerate(iter_frames(Path(item['root']) / item['clip']), start=1):
        if number == snap['frame']:
            frame = image
            break
    if frame is None:
        return False
    x0, y0, x1, y1 = snap['crop']
    crop = frame[y0:y1, x0:x1].astype(np.float32)
    shape = tuple(snap['shape'])
    morph = _unpack(snap['morph'], shape)
    overlay = crop.copy()
    if snap.get('raw'):
        raw = _unpack(snap['raw'], shape)
        overlay[raw] = overlay[raw] * 0.5 + np.array([255, 0, 0]) * 0.5
    overlay[morph] = overlay[morph] * 0.4 + np.array([0, 0, 255]) * 0.6
    image = cv2.resize(overlay.clip(0, 255).astype(np.uint8), None, fx=scale, fy=scale,
                       interpolation=cv2.INTER_NEAREST)
    bx0, by0, bx1, by1 = snap['box']
    cv2.rectangle(image, (int((bx0 - x0) * scale), int((by0 - y0) * scale)),
                  (int((bx1 - x0) * scale), int((by1 - y0) * scale)), (0, 255, 0), 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    return bool(cv2.imwrite(str(path), image))


def report(runner):
    import numpy as np
    lines = ['Stage 4-5 review diagnostics', '']
    summary = summary_file()
    # 1. baseline
    base_path = DIAG / 'baseline.json'
    if base_path.is_file():
        base = json.loads(base_path.read_text(encoding='utf-8'))
        lines += ['1. Pre-optimization baseline per algorithm (full pipeline)', '']
        rows = []
        for combo, item in base.items():
            for split in SPLITS:
                old = (item['old_pre_optimization'] or {}).get(split) or {}
                new = item['pre_optimization'].get(split) or {}
                rows.append((combo, split, old.get('misses_group'), new.get('misses_group'), old.get('misses_strict'),
                             new.get('misses_strict'), '{}/{}'.format(new.get('misses_short'), new.get('short_total')),
                             _f(old.get('fa_per_hour')), _f(new.get('fa_per_hour')), _f(new.get('tta_ms_p90'), 0)))
        lines += _table(('combo', 'split', 'grp old', 'grp new', 'strict old', 'strict new', 'short new',
                         'FA/h old', 'FA/h new', 'TTA p90 new'), rows)
        lines.append('')
        rows = []
        for combo, item in base.items():
            gv = item['guard_validation_full'] or {}
            hv = item['holdout_final'] or {}
            rows.append((combo, gv.get('misses_group'), item['pre_optimization']['validation']['misses_group'],
                         'FALLBACK' if item['guard_fails'] else 'pass', 'FALLBACK' if item['old_fallback'] else 'pass',
                         hv.get('misses_group'), item['pre_optimization']['holdout']['misses_group'],
                         'REGRESSION' if item['holdout_regression'] else 'ok',
                         'REGRESSION' if item['old_holdout_regression'] else 'ok'))
        lines += _table(('combo', 'guard val grp', 'pre val grp', 'guard new', 'guard old', 'holdout grp',
                         'pre holdout grp', 'holdout new', 'holdout old'), rows)
        if 'gsoc_day' in base and base['gsoc_day'].get('guarded'):
            lines += ['', 'GSOC day: configuration rejected by the overnight guard: ' + base['gsoc_day']['guarded_name']]
            rows = [(s, v.get('misses_group'), v.get('misses_strict'), _f(v.get('fa_per_hour')), _f(v.get('tta_ms_p90'), 0))
                    for s, v in base['gsoc_day']['guarded'].items() if v]
            lines += _table(('split', 'grp', 'strict', 'FA/h', 'TTA p90'), rows)
        lines.append('')
    # 2. misses
    path = DIAG / 'misses.jsonl'
    items = [json.loads(l) for l in path.read_text(encoding='utf-8').splitlines()] if path.is_file() else []
    if items:
        lines += ['2. Missed required events (GROUP rule), first stage where lost', '']
        key = lambda i: (i['combo'], i['which'])
        rows, check = [], []
        for (combo, which) in sorted({key(i) for i in items}):
            for split in SPLITS:
                part = [i for i in items if key(i) == (combo, which) and i['split'] == split]
                if not part:
                    continue
                stored = _stored(summary, base if base_path.is_file() else {}, combo, which, split)
                got = sum(i['misses_group'] for i in part)
                check.append((combo, which, split, got, stored if stored is not None else '-'))
                for length in ('long', 'short'):
                    misses_ = [m for i in part for m in i['misses'] if m['short'] == (length == 'short')]
                    counts = [sum(1 for m in misses_ if m['cause'] == c) for c in STAGE_ORDER]
                    rows.append((combo, which, split, length, len(misses_)) + tuple(counts))
        lines += _table(('combo', 'config', 'split', 'events', 'misses') + STAGE_ORDER, rows)
        lines += ['', 'model: coverage < {} of the object pixels (HOLDOUT boxes: < {} of the box) in every frame; '
                  'size: no blob after morphology, or below min_area_px, or removed by fill/max area; '
                  'merged: the blob holds >= half of another GT object box; late: first alert of a matched identity after '
                  'the last frame of the object (score() has no other deadline); suppressed: a matched identity alerted '
                  'elsewhere or before the object (identity reuse; cooldown/dedup are not instrumented)'.format(COVER_SHARE, BOX_COVER_SHARE), '']
        lines += ['diagnosis run vs stored GROUP misses (same configuration, same split):']
        lines += _table(('combo', 'config', 'split', 'diag', 'stored'), check)
        lines.append('')
        details = {}
        for i in items:
            for m in i['misses']:
                if m['cause'] in ('not_confirmed', 'size', 'suppressed', 'other'):
                    k = (i['combo'], i['which'], m['cause'], m['detail'])
                    details[k] = details.get(k, 0) + 1
        lines += ['sub-causes (all splits):']
        lines += _table(('combo', 'config', 'cause', 'detail', 'count'), [k + (v,) for k, v in sorted(details.items())])
        lines.append('')
        night = [i for i in items if i['combo'].endswith('night')]
        rows = []
        for i in sorted(night, key=lambda i: (i['combo'], i['which'], i['split'], i['clip'])):
            counts = [sum(1 for m in i['misses'] if m['cause'] == c) for c in STAGE_ORDER]
            rows.append((i['combo'], i['which'], i['split'], Path(i['clip']).stem, i['required'], i['misses_group'])
                        + tuple(counts))
        lines += ['per night clip:']
        lines += _table(('combo', 'config', 'split', 'clip', 'req', 'grp') + STAGE_ORDER, rows)
        lines.append('')
        # examples: top 2 causes at night over the two night finals
        finals = [m for i in night if i['which'] == 'final' for m in i['misses']
                  for m in [dict(m, root=i['root'], combo=i['combo'], split=i['split'])] if m.get('snapshot')]
        tally = {}
        for m in finals:
            tally[m['cause']] = tally.get(m['cause'], 0) + 1
        top = sorted(tally, key=lambda c: -tally[c])[:2]
        lines += ['example images (night finals; red = mask after morphology, blue = raw model mask, '
                  'green = GT box, x4):']
        for cause in top:
            chosen, clips = [], {}
            for m in sorted((m for m in finals if m['cause'] == cause), key=lambda m: (m['clip'], m['object'])):
                if clips.get(m['clip'], 0) < 2:
                    chosen.append(m)
                    clips[m['clip']] = clips.get(m['clip'], 0) + 1
                if len(chosen) == 5:
                    break
            for n, m in enumerate(chosen, start=1):
                name = '{}_{}_{}_{}_{}_f{}.png'.format(cause, n, m['combo'], Path(m['clip']).stem, m['object'],
                                                       m['snapshot']['frame'])
                ok = render(m, DIAG / name)
                lines.append('  {} {} ({} {}, {}, detail {})'.format(DIAG / name, '' if ok else 'NOT WRITTEN',
                                                                   m['combo'], m['split'], m['kind'], m['detail'] or '-'))
        lines.append('')
    # 3. speed
    speed_path = DIAG / 'speed.json'
    if speed_path.is_file():
        data = json.loads(speed_path.read_text(encoding='utf-8'))
        lines += ['3. Speed: one process, idle machine, 3 clips x 1000 frames, warm-up + {} frames excluded'
                  .format(SPEED_SKIP), '']
        rows = []
        for combo, item in data.items():
            if combo == 'probe':
                continue
            rows.append((combo, item['frames'], _f(item['whole']['50']), _f(item['whole']['95']), _f(item['whole']['99']),
                         _f(item['stored_p95'])))
        lines += _table(('combo', 'frames', 'p50', 'p95', 'p99', 'overnight p95'), rows)
        lines.append('')
        rows = []
        for combo, item in data.items():
            if combo == 'probe':
                continue
            for stage, q in item['stages'].items():
                rows.append((combo, stage, _f(q['50'], 2), _f(q['95'], 2), _f(q['99'], 2)))
        lines += _table(('combo', 'stage', 'p50', 'p95', 'p99'), rows)
        lines.append('')
        rows = []
        for combo, item in data.items():
            if combo == 'probe':
                continue
            for clip, c in item['clips'].items():
                rows.append((combo, Path(clip).stem, c['frames'], _f(c['p50']), _f(c['p95']), _f(c['p99']),
                             '{}..{}'.format(_f(c['p95_300_min']), _f(c['p95_300_max']))))
        lines += _table(('combo', 'clip', 'frames', 'p50', 'p95', 'p99', 'p95 of 300-frame windows'), rows)
        if data.get('probe'):
            lines += ['', 'stage-4 probe repeated 5x (subsense day defaults_open7_close0_d16_f0.0_ocsort): {}'
                      .format(data['probe']['runs'])]
        lines.append('')
    # 4. statistics
    if items:
        lines += ['4. False alarms: footage, counts, exact Poisson 95 % interval', '']
        rows = []
        for (combo, which) in sorted({key(i) for i in items}):
            for split in SPLITS:
                part = [i for i in items if key(i) == (combo, which) and i['split'] == split]
                if not part:
                    continue
                fa = sum(i['false_alarms'] for i in part)
                minutes = sum(i['minutes'] for i in part)
                if minutes <= 0:
                    rows.append((combo, which, split, len(part), '0', fa, '-', '-'))
                    continue
                low, high = poisson_interval(fa, minutes / 60.0)
                rows.append((combo, which, split, len(part), _f(minutes, 1), fa, _f(fa / (minutes / 60.0)),
                             '{}..{}'.format(_f(low), _f(high))))
        lines += _table(('combo', 'config', 'split', 'clips', 'minutes', 'FA', 'FA/h', '95 % interval'), rows)
        lines += ['', 'TTA of detected required events (strict), ms; detection delay = first frame with a blob of '
                  'the object - first frame at size; confirmation = alert - first frame with a blob', '']
        clip_fps = {r['clip']: float(r['fps']) for p in ('day', 'night') for s in SPLITS for r in runner.rows(s, p)}
        rows = []
        for (combo, which) in sorted({key(i) for i in items}):
            ttas = [t for i in items if key(i) == (combo, which) for t in i['tta']]
            tta = [t['tta_ms'] for t in ttas]
            fps = lambda t: t.get('fps') or clip_fps.get(t['clip'], 15.0)
            delay = [(t['first_blob'] - t['first']) * 1000 / fps(t) for t in ttas if t['first_blob'] is not None]
            confirm = [(t['alert'] - t['first_blob'] + 1) * 1000 / fps(t) for t in ttas if t['first_blob'] is not None]
            share = sum(confirm) / max(1e-9, sum(confirm) + sum(delay))
            rows.append((combo, which, len(tta), _f(_pct(tta, 10), 0), _f(_pct(tta, 50), 0), _f(_pct(tta, 90), 0),
                         _f(max(tta) if tta else float('nan'), 0), _f(_pct(delay, 50), 0), _f(_pct(delay, 90), 0),
                         _f(_pct(confirm, 50), 0), _f(_pct(confirm, 90), 0), '{:.0f} %'.format(100 * share)))
        lines += _table(('combo', 'config', 'n', 'p10', 'p50', 'p90', 'max', 'delay p50', 'delay p90', 'confirm p50',
                         'confirm p90', 'confirm share'), rows)
    text = '\n'.join(lines) + '\n'
    (DIAG / 'report.txt').write_text(text, encoding='utf-8')
    print(text)


def _f(value, digits=1):
    if value is None or (isinstance(value, float) and value != value):
        return '-'
    return '{:.{}f}'.format(float(value), digits)


def _stored(summary, base, combo, which, split):
    if which == 'final':
        metrics = (summary['combos'][combo].get('metrics') or {}).get(split) or {}
        return metrics.get('misses_group')
    return ((base.get(combo) or {}).get('pre_optimization', {}).get(split) or {}).get('misses_group')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('baseline', 'misses', 'speed', 'report'))
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--only', default=None, help='alg:preset[,alg:preset]')
    parser.add_argument('--which', default='final,pre')
    args = parser.parse_args(argv)
    setup_logging(DIAG / 'diag.log')
    runner = Runner(workers=args.workers, run_dir=RUN_DIR)
    combos = COMBOS if not args.only else [tuple(c.split(':')) for c in args.only.split(',')]
    if args.command == 'baseline':
        baseline(runner)
    elif args.command == 'misses':
        misses(runner, combos, tuple(args.which.split(',')))
    elif args.command == 'speed':
        speed(runner, combos)
    elif args.command == 'report':
        report(runner)


if __name__ == '__main__':
    main()
