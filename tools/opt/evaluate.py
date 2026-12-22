"""Evaluator (B1): run clips, attribute alerts, aggregate per preset.

Per clip (frames outside [eval_first, eval_last] are warm-up and ignored):
- an alert whose box centre lies outside the CDnet ROI is ignored;
- otherwise classify_alert against the GT objects of the alert frame and the
  ATTRIBUTION_SLACK frames before it (tracker boxes lag); synthetic objects
  win over CDnet objects in composites;
- an event is detected by the first alert attributed to its object; later
  alerts on the same object are duplicates.

Aggregation per preset (day / night), robustness clips apart:
required misses, weighted desired detections (approaching bird 2, passing
bird 1), false alarms per hour on real backgrounds (plain CDnet clips, all
frames) and on synthetic negatives (procedural clips, IR composites, night
negatives), time to alert from first visible frame and from motion start
(median, p90), duplicates, per-stage cost and frame p95.
"""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from tools.eval_events import create_processor, iter_frames, make_clip_transform
from tools.opt.attribution import FALSE_ALARM, IGNORED, OBJECT, classify_alert
from tools.opt.objective import DESIRED_WEIGHTS, Metrics
from tools.opt.size_spec import DONTCARE_TIER

ATTRIBUTION_SLACK = 2          # [ПРИПУЩЕННЯ] frames of tracker lag tolerated
REAL_FA_SOURCES = ('cdnet',)
SYNTHETIC_FA_SOURCES = ('procedural', 'composite_night', 'composite_nightneg')


@dataclass
class ClipRun:
    clip: str
    alerts: list = field(default_factory=list)       # (frame, track id, box)
    frame_ms: list = field(default_factory=list)
    apply_ms: list = field(default_factory=list)       # model time per frame (0 if none)
    stage_ms: dict = field(default_factory=dict)
    frames: int = 0


def run_clip(row, clips_root, algorithm, tracker, settings, max_frames=None):
    """Process one clip like eval_events (same transform, same processor)."""
    path = Path(clips_root) / row['clip']
    processor = create_processor(algorithm, tracker, settings)
    transform = make_clip_transform(settings, 0, processor)
    run = ClipRun(row['clip'])
    for number, frame in enumerate(iter_frames(path), start=1):
        if max_frames is not None and number > max_frames:
            break
        started = time.perf_counter()
        image = transform(frame) if transform is not None else frame
        if image is None:
            run.frame_ms.append((time.perf_counter() - started) * 1000.0)
            run.apply_ms.append(0.0)
            run.frames += 1
            continue
        result = processor.process_frame(image, use_artifact_filter=True, frame_idx=number)
        run.frame_ms.append((time.perf_counter() - started) * 1000.0)
        run.frames += 1
        alerted = {int(i) for i in result.get('new_tracks', [])}
        boxes = {}
        for detail in (result.get('alert_details') or getattr(processor, 'alert_details', None) or []):
            if detail.get('frame', number) == number and detail.get('box') is not None:
                boxes[int(detail.get('id', -1))] = tuple(float(v) for v in detail['box'][:4])
        confirmed = getattr(processor, 'confirmed_tracks', {}) or {}
        for track_id in sorted(alerted):
            box = boxes.get(track_id) or confirmed.get(track_id)
            run.alerts.append((number, track_id, None if box is None else tuple(float(v) for v in box[:4])))
        timings = result.get('timings') or {}
        run.apply_ms.append(float(timings.get('apply', 0.0)))
        for stage, ms in timings.items():
            run.stage_ms.setdefault(stage, []).append(float(ms))
    return run


def load_gt(row, clips_root):
    if not row.get('gt'):
        return None
    gt = json.loads((Path(clips_root) / row['gt']).read_text(encoding='utf-8'))
    roi = None
    if row.get('roi'):
        image = cv2.imread(str(Path(clips_root) / row['roi']), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise IOError('cannot read ROI {}'.format(row['roi']))
        roi = image > 127
    gt['roi_mask'] = roi
    return gt


def _object_id(event, index):
    """Event id as used in gt.json objects: CDnet GT ids are 'c<n>'."""
    oid = event.get('object_id', 'p{}'.format(index))
    return 'c{}'.format(oid) if isinstance(oid, int) else oid


def _attribute(row, gt, frame, box):
    """(kind, object id) for one alert."""
    if gt is None:
        # Procedural clip: one object from first_object_frame on.
        if row['negative'] or frame < row['first_object_frame']:
            return FALSE_ALARM, None
        return OBJECT, _object_id(row['events'][0], 1) if row['events'] else 'p1'
    if box is None:
        return IGNORED, None
    roi = gt.get('roi_mask')
    if roi is not None:
        cx = int(min(max((box[0] + box[2]) / 2.0, 0), roi.shape[1] - 1))
        cy = int(min(max((box[1] + box[3]) / 2.0, 0), roi.shape[0] - 1))
        if not roi[cy, cx]:
            return IGNORED, None
    objects, dontcare = [], []
    for f in range(frame - ATTRIBUTION_SLACK, frame + 1):
        objects.extend(gt['objects'].get(str(f), []))
        dontcare.extend(gt['dontcare'].get(str(f), []))
    synthetic = [obj for obj in objects if str(obj[4]).startswith('s')]
    if synthetic:
        kind, oid = classify_alert(box, synthetic, [])
        if kind == OBJECT:
            return kind, oid
    return classify_alert(box, objects, dontcare)


def score_clip(row, gt, run, small=None):
    """Per-clip attribution: events with detection/TTA, false alarms.
    small: ids of required events below size_spec.REQUIRED_MIN_SIZE (don't
    care: their alerts are object alerts, they are never misses)."""
    small = small or set()
    fps = float(row['fps'])
    events = []
    by_object = {}
    for index, event in enumerate(row['events'], start=1):
        record = {
            'object_id': _object_id(event, index),
            'tier': DONTCARE_TIER if event['tier'] == 'required' and _object_id(event, index) in small
            else event['tier'],
            'class': event.get('class', event.get('kind')), 'kind': event.get('kind'),
            'first': event['first_object_frame'], 'motion': event.get('motion_start_frame') or event['first_object_frame'],
            'last': event.get('last_frame'), 'alert_frame': None, 'duplicates': 0,
        }
        events.append(record)
        by_object[record['object_id']] = record
    false_alarms = ignored = other_object_alerts = 0
    fa_frames = []
    for frame, _track, box in run.alerts:
        if frame < row['eval_first'] or frame > row['eval_last']:
            continue
        kind, oid = _attribute(row, gt, frame, box)
        if kind == FALSE_ALARM:
            false_alarms += 1
            fa_frames.append(frame)
        elif kind == IGNORED:
            ignored += 1
        else:
            record = by_object.get(oid)
            if record is None:
                other_object_alerts += 1
            elif record['alert_frame'] is None:
                record['alert_frame'] = frame
            else:
                record['duplicates'] += 1
    for record in events:
        alert = record['alert_frame']
        record['detected'] = alert is not None
        record['tta_first_ms'] = None if alert is None else (alert - record['first'] + 1) * 1000.0 / fps
        record['tta_motion_ms'] = None if alert is None else max(0, alert - record['motion'] + 1) * 1000.0 / fps
    minutes = (row['eval_last'] - row['eval_first'] + 1) / fps / 60.0
    return {
        'clip': row['clip'], 'source': row['source'], 'night': row['night'],
        'robustness': bool(row.get('robustness')), 'events': events,
        'false_alarms': false_alarms, 'fa_frames': fa_frames, 'ignored': ignored,
        'other_object_alerts': other_object_alerts, 'minutes': minutes,
    }


def _pct(values, q):
    return float(np.percentile(values, q)) if values else float('nan')


def aggregate(scores, runs, name):
    """Metrics dict and objective.Metrics for one preset's clip scores."""
    events = [e for s in scores for e in s['events']]
    required = [e for e in events if e['tier'] == 'required']
    desired = [e for e in events if e['kind'] in DESIRED_WEIGHTS]
    other = [e for e in events if e['kind'] not in DESIRED_WEIGHTS and e['tier'] != 'required']

    def fa_rate(sources):
        chosen = [s for s in scores if s['source'] in sources]
        minutes = sum(s['minutes'] for s in chosen)
        count = sum(s['false_alarms'] for s in chosen)
        return (count / (minutes / 60.0) if minutes else float('nan')), count, minutes

    fa_real, fa_real_n, real_min = fa_rate(REAL_FA_SOURCES)
    fa_syn, fa_syn_n, syn_min = fa_rate(SYNTHETIC_FA_SOURCES)
    fa_comp, fa_comp_n, comp_min = fa_rate(('composite_day',))
    detected_required = [e for e in required if e['detected']]
    tta_first = [e['tta_first_ms'] for e in detected_required]
    tta_motion = [e['tta_motion_ms'] for e in detected_required]
    frame_ms = [ms for run in runs for ms in run.frame_ms]
    stages = {}
    for run in runs:
        for stage, values in run.stage_ms.items():
            stages.setdefault(stage, []).extend(values)
    desired_weighted = sum(DESIRED_WEIGHTS[e['kind']] for e in desired if e['detected'])
    summary = {
        'required_total': len(required),
        'required_misses': len(required) - len(detected_required),
        'required_misses_by_class': _count_by(e for e in required if not e['detected']),
        'desired_weighted': desired_weighted,
        'desired_weighted_max': sum(DESIRED_WEIGHTS[e['kind']] for e in desired),
        'desired_detected_by_kind': _detected_by(desired),
        'other_detected': sum(e['detected'] for e in other), 'other_total': len(other),
        'fa_per_hour_real': fa_real, 'fa_real': fa_real_n, 'real_minutes': real_min,
        'fa_per_hour_synthetic': fa_syn, 'fa_synthetic': fa_syn_n, 'synthetic_minutes': syn_min,
        'fa_per_hour_composite_day': fa_comp, 'composite_day_minutes': comp_min,
        'tta_first_ms_p50': _pct(tta_first, 50), 'tta_first_ms_p90': _pct(tta_first, 90),
        'tta_motion_ms_p50': _pct(tta_motion, 50), 'tta_motion_ms_p90': _pct(tta_motion, 90),
        'duplicates': sum(e['duplicates'] for e in events),
        'frame_ms_p50': _pct(frame_ms, 50), 'frame_ms_p95': _pct(frame_ms, 95),
        'stage_ms_p95': {k: round(_pct(v, 95), 2) for k, v in sorted(stages.items())},
        'frames': len(frame_ms),
    }
    metrics = Metrics(
        name=name,
        p95_ms=summary['frame_ms_p95'],
        required_misses=summary['required_misses'],
        desired_weighted=desired_weighted,
        fa_per_hour_real=0.0 if np.isnan(fa_real) else fa_real,
        fa_per_hour_synthetic=0.0 if np.isnan(fa_syn) else fa_syn,
        tta_p90_ms=summary['tta_first_ms_p90'],
    )
    return summary, metrics


def _count_by(events):
    counts = {}
    for e in events:
        counts[e['class']] = counts.get(e['class'], 0) + 1
    return counts


def _detected_by(events):
    out = {}
    for e in events:
        key = e['kind']
        done, total = out.get(key, (0, 0))
        out[key] = (done + int(e['detected']), total + 1)
    return {k: '{}/{}'.format(*v) for k, v in sorted(out.items())}
