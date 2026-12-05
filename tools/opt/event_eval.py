"""Event-level evaluation for stages 4 and 5 (alerts of the whole pipeline).

Ground truth per clip, one format for both datasets:
  {'objects':  {frame: [[x1, y1, x2, y2, id], ...]},   every GT object box
   'dontcare': {frame: [[x1, y1, x2, y2], ...]},       unknown-motion zones
   'meta':     {id: {tier, kind, class, first, first_at_size, at_size, last}}}
- stage-1 clips (TUNE, VALIDATION): built from the exact object masks
  (object_masks); pixels of OTHER objects are objects 'other' (an alert on
  them is not a false alarm), DONTCARE pixels are don't-care zones;
- HOLDOUT clips (datasets/clips, Phase 0): gt.json boxes.
Both are cached as JSON (GT_CACHE).

Size and length rules (decisions after stage 3):
- a required object counts only on frames where it reaches
  size_spec.REQUIRED_MIN_SIZE; its time to alert starts at the first such
  frame (first_at_size);
- a required object never reaching the size is don't care (DONTCARE_TIER);
- a required object at size on fewer than SHORT_DONTCARE_FRAMES evaluated
  frames is don't care (DONTCARE_SHORT);
- one at size on SHORT_DONTCARE_FRAMES..SHORT_FRAMES-1 frames stays required
  and is reported in the 'short' column.
Alerts: attributed as in tools/opt/evaluate.py (GT of the alert frame and
ATTRIBUTION_SLACK frames before it; synthetic objects first; box centre
outside the ROI ignored).  Misses: strict (per event) and GROUP
(event_groups, groups of required objects within 1 s and the merge
distance; a group is caught if one member is detected).
"""

import base64
import json
from pathlib import Path

import cv2
import numpy as np

from tools.opt.attribution import FALSE_ALARM, IGNORED, OBJECT, classify_alert
from tools.opt.evaluate import ATTRIBUTION_SLACK
from tools.opt.event_groups import group_misses, groups
from tools.opt.mask_metrics import DESIRED_WEIGHTS, MIN_OBJECT_PX, SCORED_TIERS
from tools.opt.object_masks import DONTCARE, OTHER, MaskReader
from tools.opt.size_spec import DONTCARE_TIER, REQUIRED_MIN_SIZE, main_size

SHORT_DONTCARE_FRAMES = 3      # decision: visible < 3 frames at 15 FPS -> don't care
SHORT_FRAMES = 14              # 3..13 frames: real misses, reported as 'short'
DONTCARE_SHORT = 'dontcare_short'
DONTCARE_ZONE = 'dontcare_zone'  # in a don't-care zone / outside the ROI on every frame of its window
ZONE_SHARE = 0.5               # box share inside don't-care zones that puts it "in" the zone [ПРИПУЩЕННЯ]
ZONE_MIN_RATIO = 4.0           # a zone counts only if its box is >= 4x the object box: CDnet marks every
                               # object's boundary as unknown, that ring is not a don't-care region [ПРИПУЩЕННЯ]
CREDIT_IOU = 0.1               # an alert box credits every required object with IoU >= this or its centre inside
KIND_CLASS = {'person': 'person', 'car': 'vehicle', 'truck': 'vehicle', 'vehicle': 'vehicle'}
HIST_STEP_MS = 0.1
HIST_MAX_MS = 1000.0


# ------------------------------------------------------------------ ground truth

def _cache_file(cache, row):
    return Path(cache) / (row['clip'].replace('/', '__').replace('\\', '__') + '.gt.json')


def _components(mask):
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    return [[int(x), int(y), int(x + w), int(y + h)] for x, y, w, h, _ in stats[1:count]]


def _visit(meta, oid, frame, size_ok, visible, row):
    """Update the visibility record of one object on one frame."""
    if not visible:
        return
    record = meta[oid]
    record['first'] = frame if record['first'] is None else min(record['first'], frame)
    record['last'] = frame if record['last'] is None else max(record['last'], frame)
    if size_ok and int(row['eval_first']) <= frame <= int(row['eval_last']):
        record['at_size'] += 1
        if record['first_at_size'] is None:
            record['first_at_size'] = frame


def _size_ok(meta, height, width):
    minimum = REQUIRED_MIN_SIZE.get(meta.get('class')) if meta.get('tier') == 'required' else None
    return minimum is None or main_size(meta['class'], height, width) >= minimum


def _new_meta(tier, kind, cls):
    return {'tier': tier, 'kind': kind, 'class': cls, 'first': None, 'last': None,
            'first_at_size': None, 'at_size': 0}


STATIC_DONTCARE_SHARE = 0.9    # DONTCARE on >= 90 % of the labelled frames: outside the ROI


def _frame_keys(reader):
    return sorted((k for k in reader._present if k.startswith('f')), key=lambda k: int(k[1:]))


def mask_gt(row, root, cache):
    """GT of a stage-1 clip from its object masks (cached).

    DONTCARE pixels present on almost every labelled frame are the outside of
    the ROI: they become a pixel ROI ('roi', packed bits; an alert whose box
    centre lies outside is ignored, as in tools/opt/evaluate.py).  The other
    DONTCARE pixels (unknown motion) are per-frame boxes."""
    path = _cache_file(cache, row)
    if path.is_file():
        return json.loads(path.read_text(encoding='utf-8'))
    reader = MaskReader(Path(root) / row['masks'])
    try:
        instances = {int(k): v for k, v in reader.instances.items()}
        meta = {m['id']: _new_meta(m.get('tier'), m.get('kind'), m.get('class')) for m in instances.values()}
        keys = _frame_keys(reader)
        count = np.zeros(reader.shape, np.int32)
        for key in keys:
            count += reader.frame(int(key[1:])) == DONTCARE
        static = count >= max(1, STATIC_DONTCARE_SHARE * len(keys)) if keys else np.zeros(reader.shape, bool)
        objects, dontcare = {}, {}
        for key in keys:
            frame = int(key[1:])
            labels = reader.frame(frame)
            boxes, zones = [], []
            for label in np.unique(labels):
                label = int(label)
                if label == 0:
                    continue
                if label == DONTCARE:
                    zones.extend(_components((labels == label) & ~static))
                    continue
                if label == OTHER:
                    boxes.extend(b + ['other'] for b in _components(labels == label))
                    continue
                ys, xs = np.nonzero(labels == label)
                m = instances[label]
                height, width = int(ys.max() - ys.min() + 1), int(xs.max() - xs.min() + 1)
                boxes.append([int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1, m['id']])
                _visit(meta, m['id'], frame, _size_ok(m, height, width), ys.size >= MIN_OBJECT_PX, row)
            if boxes:
                objects[str(frame)] = boxes
            if zones:
                dontcare[str(frame)] = zones
    finally:
        reader.close()
    gt = {'objects': objects, 'dontcare': dontcare, 'meta': meta,
          'roi': {'shape': list(static.shape), 'bits': base64.b64encode(np.packbits(~static)).decode('ascii')}
          if static.any() else None}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gt), encoding='utf-8')
    return gt


def gt_roi(gt):
    """Bool ROI of a mask GT (None: the whole frame)."""
    packed = gt.get('roi')
    if not packed:
        return None
    shape = tuple(packed['shape'])
    bits = np.unpackbits(np.frombuffer(base64.b64decode(packed['bits']), np.uint8))
    return bits[:shape[0] * shape[1]].reshape(shape).astype(bool)


def json_gt(row, root, cache):
    """GT of a Phase-0 clip (HOLDOUT) from its gt.json and events (cached)."""
    path = _cache_file(cache, row)
    if path.is_file():
        return json.loads(path.read_text(encoding='utf-8'))
    if not row.get('gt'):
        return procedural_gt(row)
    raw = json.loads((Path(root) / row['gt']).read_text(encoding='utf-8'))
    meta = {}
    for index, event in enumerate(row['events'], start=1):
        oid = event.get('object_id', 'p{}'.format(index))
        oid = 'c{}'.format(oid) if isinstance(oid, int) else oid
        cls = event.get('class') or KIND_CLASS.get(event.get('kind'), event.get('kind'))
        meta[oid] = _new_meta(event['tier'], event.get('kind'), cls)
    for frame_key, boxes in raw.get('objects', {}).items():
        frame = int(frame_key)
        for box in boxes:
            record = meta.get(box[4])
            if record is None:
                continue
            height, width = int(box[3] - box[1]), int(box[2] - box[0])
            _visit(meta, box[4], frame, _size_ok(record, height, width), True, row)
    gt = {'objects': raw.get('objects', {}), 'dontcare': raw.get('dontcare', {}), 'meta': meta}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gt), encoding='utf-8')
    return gt


def procedural_gt(row):
    """Procedural clip (no boxes): one object from first_object_frame on; an
    alert before it (or on a negative clip) is a false alarm."""
    meta = {}
    first = int(row['first_object_frame']) if row.get('first_object_frame') else None
    if row['events'] and first is not None:
        event = row['events'][0]
        last = int(event.get('last_frame') or row['eval_last'])
        record = _new_meta(event['tier'], event.get('kind'), event.get('class') or KIND_CLASS.get(event.get('kind')))
        record.update(first=first, last=last, first_at_size=max(first, int(row['eval_first'])),
                      at_size=min(last, int(row['eval_last'])) - max(first, int(row['eval_first'])) + 1)
        meta['p1'] = record
    return {'objects': {}, 'dontcare': {}, 'meta': meta, 'procedural': {'first': first}}


def roi_mask(row, root):
    if not row.get('roi'):
        return None
    image = cv2.imread(str(Path(root) / row['roi']), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise IOError('cannot read ROI {}'.format(row['roi']))
    return image > 127


# ------------------------------------------------------------------ scoring

def tier_of(meta):
    if meta['tier'] != 'required':
        return meta['tier']
    if meta['first_at_size'] is None:
        return DONTCARE_TIER
    if meta['at_size'] < SHORT_DONTCARE_FRAMES:
        return DONTCARE_SHORT
    return 'required'


def _attribute(gt, frame, box, roi):
    if gt.get('procedural') is not None:
        first = gt['procedural']['first']
        return (FALSE_ALARM, None) if first is None or frame < first or not gt['meta'] else (OBJECT, 'p1')
    if box is None:
        return IGNORED, None
    if roi is not None:
        cx = int(min(max((box[0] + box[2]) / 2.0, 0), roi.shape[1] - 1))
        cy = int(min(max((box[1] + box[3]) / 2.0, 0), roi.shape[0] - 1))
        if not roi[cy, cx]:
            return IGNORED, None
    objects, zones = [], []
    for f in range(frame - ATTRIBUTION_SLACK, frame + 1):
        objects.extend(gt['objects'].get(str(f), []))
        zones.extend(gt['dontcare'].get(str(f), []))
    synthetic = [o for o in objects if str(o[4]).startswith('s')]
    if synthetic:
        kind, oid = classify_alert(box, synthetic, [])
        if kind == OBJECT:
            return kind, oid
    return classify_alert(box, objects, zones)


def _box_in_zone(box, zones, roi):
    """The box centre lies outside the ROI, or don't-care zones (>= ZONE_MIN_RATIO x the box) cover
    >= ZONE_SHARE of the box."""
    if roi is not None:
        cx = int(min(max((box[0] + box[2]) / 2.0, 0), roi.shape[1] - 1))
        cy = int(min(max((box[1] + box[3]) / 2.0, 0), roi.shape[0] - 1))
        if not roi[cy, cx]:
            return True
    area = max(1e-9, (box[2] - box[0]) * (box[3] - box[1]))
    zones = [z for z in zones if (z[2] - z[0]) * (z[3] - z[1]) >= ZONE_MIN_RATIO * area]
    covered = sum(max(0.0, min(box[2], z[2]) - max(box[0], z[0])) * max(0.0, min(box[3], z[3]) - max(box[1], z[1]))
                  for z in zones)
    return covered / area >= ZONE_SHARE


def _in_zone_whole_window(gt, oid, start, last, roi):
    frames = 0
    for frame in range(start, last + 1):
        for box in gt['objects'].get(str(frame), []):
            if box[4] == oid:
                frames += 1
                if not _box_in_zone(box[:4], gt['dontcare'].get(str(frame), []), roi):
                    return False
    return frames > 0


def _credits(box, objects):
    """Ids of the objects an alert box covers (IoU >= CREDIT_IOU or the object centre inside the box)."""
    out = set()
    for obj in objects:
        cx, cy = (obj[0] + obj[2]) / 2.0, (obj[1] + obj[3]) / 2.0
        ix = max(0.0, min(box[2], obj[2]) - max(box[0], obj[0]))
        iy = max(0.0, min(box[3], obj[3]) - max(box[1], obj[1]))
        union = (box[2] - box[0]) * (box[3] - box[1]) + (obj[2] - obj[0]) * (obj[3] - obj[1]) - ix * iy
        if (union > 0 and ix * iy / union >= CREDIT_IOU) or (box[0] <= cx <= box[2] and box[1] <= cy <= box[3]):
            out.add(obj[4])
    return out


def score(row, gt, alerts, merge_distance, roi=None):
    """Clip result: events with detection and TTA, false alarms, strict/group misses.

    An object in a don't-care zone / outside the ROI on every frame of its
    window is DONTCARE_ZONE.  An alert attributed to an object also counts
    for every other required object its box covers (_credits)."""
    fps = float(row['fps'])
    first_eval, last_eval = int(row['eval_first']), int(row['eval_last'])
    events = {}
    for oid, meta in gt['meta'].items():
        if meta['tier'] not in SCORED_TIERS or meta['first'] is None or meta['last'] < first_eval \
                or meta['first'] > last_eval:
            continue
        start = meta['first_at_size'] if meta['first_at_size'] is not None else max(meta['first'], first_eval)
        tier = tier_of(meta)
        if tier == 'required' and gt.get('procedural') is None and _in_zone_whole_window(
                gt, oid, max(start, first_eval), min(meta['last'], last_eval), roi):
            tier = DONTCARE_ZONE
        events[oid] = {'id': oid, 'tier': tier, 'kind': meta['kind'], 'class': meta['class'],
                       'first': start, 'at_size': meta['at_size'], 'alert': None, 'duplicates': 0}
    false_alarms = ignored = other = 0
    for frame, _track, box in alerts:
        if frame < first_eval or frame > last_eval:
            continue
        kind, oid = _attribute(gt, frame, box, roi)
        if kind == FALSE_ALARM:
            false_alarms += 1
        elif kind == IGNORED:
            ignored += 1
        else:
            if oid in events:
                event = events[oid]
                if event['alert'] is None:
                    event['alert'] = frame
                else:
                    event['duplicates'] += 1
            else:
                other += 1
            if box is not None and gt.get('procedural') is None:
                nearby = [o for f in range(frame - ATTRIBUTION_SLACK, frame + 1) for o in gt['objects'].get(str(f), [])]
                for extra in _credits(box, nearby) - {oid}:
                    event = events.get(extra)
                    if event is not None and event['tier'] == 'required' and event['alert'] is None:
                        event['alert'] = frame
    for event in events.values():
        event['detected'] = event['alert'] is not None
        event['tta_ms'] = None if event['alert'] is None else max(0, event['alert'] - event['first'] + 1) * 1000.0 / fps

    def boxes_at(oid, frame):
        for box in gt['objects'].get(str(frame), []):
            if box[4] == oid:
                return box[:4]
        return None

    listed = list(events.values())
    found = groups(listed, boxes_at, fps, merge_distance)
    strict, group = group_misses(listed, found)
    return {'clip': row['clip'], 'events': listed, 'false_alarms': false_alarms, 'ignored': ignored,
            'other_object_alerts': other, 'minutes': (last_eval - first_eval + 1) / fps / 60.0,
            'misses_strict': strict, 'misses_group': group, 'groups': len(found)}


# ------------------------------------------------------------------ timing histograms

def histogram(values):
    """Compact {bin: count} of ms values (HIST_STEP_MS bins)."""
    out = {}
    for value in values:
        key = int(min(float(value), HIST_MAX_MS) / HIST_STEP_MS)
        out[key] = out.get(key, 0) + 1
    return out


def merge_histograms(items):
    out = {}
    for item in items:
        for key, count in item.items():
            out[int(key)] = out.get(int(key), 0) + count
    return out


def percentile(hist, q):
    total = sum(hist.values())
    if not total:
        return float('nan')
    target, seen = q / 100.0 * total, 0
    for key in sorted(hist):
        seen += hist[key]
        if seen >= target:
            return (key + 0.5) * HIST_STEP_MS
    return (max(hist) + 0.5) * HIST_STEP_MS


# ------------------------------------------------------------------ aggregation

def summarize(clips):
    """Summary of one configuration over clip results (score() + 'track_hist', 'frame_hist')."""
    events = [e for c in clips for e in c['events']]
    required = [e for e in events if e['tier'] == 'required']
    detected = [e for e in required if e['detected']]
    short = [e for e in required if e['at_size'] < SHORT_FRAMES]
    desired = [e for e in events if e['kind'] in DESIRED_WEIGHTS]
    approaching = [e for e in desired if e['kind'] == 'bird_approaching']
    tta = sorted(e['tta_ms'] for e in detected)
    minutes = sum(c['minutes'] for c in clips)
    fa = sum(c['false_alarms'] for c in clips)
    alerted = [e for e in events if e['detected']]
    track = merge_histograms(c.get('track_hist', {}) for c in clips)
    frame = merge_histograms(c.get('frame_hist', {}) for c in clips)
    bird_tta = sorted(e['tta_ms'] for e in approaching if e['detected'])
    return {
        'clips': len(clips),
        'required_total': len(required),
        'misses_strict': sum(c['misses_strict'] for c in clips),
        'misses_group': sum(c['misses_group'] for c in clips),
        'misses_short': sum(1 for e in short if not e['detected']),
        'short_total': len(short),
        'dontcare_short': sum(1 for e in events if e['tier'] == DONTCARE_SHORT),
        'dontcare_small': sum(1 for e in events if e['tier'] == DONTCARE_TIER),
        'desired_weighted': sum(DESIRED_WEIGHTS[e['kind']] for e in desired if e['detected']),
        'desired_weighted_max': sum(DESIRED_WEIGHTS[e['kind']] for e in desired),
        'birds_approaching': '{}/{}'.format(sum(e['detected'] for e in approaching), len(approaching)),
        'bird_tta_ms_p50': float(np.percentile(bird_tta, 50)) if bird_tta else None,
        'bird_tta_ms_max': max(bird_tta) if bird_tta else None,
        'false_alarms': fa,
        'hours': minutes / 60.0,
        'fa_per_hour': fa / (minutes / 60.0) if minutes else float('nan'),
        'duplicates_per_event': (sum(e['duplicates'] for e in alerted) / len(alerted)) if alerted else 0.0,
        'tta_ms_p50': float(np.percentile(tta, 50)) if tta else None,
        'tta_ms_p90': float(np.percentile(tta, 90)) if tta else None,
        'track_ms_p95': percentile(track, 95),
        'frame_ms_p95': percentile(frame, 95),
    }
