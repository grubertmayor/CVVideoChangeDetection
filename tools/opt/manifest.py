"""MANIFEST.json and the per-split dataset report (A7).

Per split and day/night: events per tier and class, size and speed
distributions, real-background minutes (all frames of plain CDnet clips,
the new false-alarm basis), object-free minutes (the old basis), synthetic
negative minutes, total duration.
"""

import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from tools.opt.gt_events import NEGATIVE_MARGIN_SECONDS, NEGATIVE_MIN_SECONDS
from tools.opt.splits import CDNET_SPLITS, SPLIT_SEEDS

CITATION = (
    'CDnet 2014 (www.changedetection.net): Y. Wang, P.-M. Jodoin, F. Porikli, J. Konrad, '
    'Y. Benezeth, P. Ishwar, "CDnet 2014: An Expanded Change Detection Benchmark Dataset", '
    'CVPR Workshops 2014, pp. 387-394.'
)


def object_free_frames(busy, fps, min_seconds=NEGATIVE_MIN_SECONDS, margin_seconds=NEGATIVE_MARGIN_SECONDS):
    """Frames in runs with no object (plus a margin after each), runs >= min_seconds."""
    margin = int(round(margin_seconds * fps))
    minimum = max(1, int(round(min_seconds * fps)))
    blocked_until = -1
    total = run = 0
    for index, flag in enumerate(busy):
        if flag:
            blocked_until = index + margin
        if index > blocked_until:
            run += 1
        else:
            total += run if run >= minimum else 0
            run = 0
    total += run if run >= minimum else 0
    return total


def _percentiles(values):
    if not values:
        return None
    values = np.asarray(values, float)
    return [round(float(np.percentile(values, q)), 1) for q in (0, 25, 50, 75, 100)]


def _event_size(event):
    return event.get('max_size', event.get('max_height'))


def _event_speed(event):
    """m/s for synthetic objects, px/s for CDnet GT objects."""
    if 'speed_mps' in event:
        return 'mps', event['speed_mps']
    if 'speed_px' in event:
        return 'pxps', event['speed_px'] * event['fps']
    return None, None


def summarize(rows, clips_root):
    report = defaultdict(lambda: {
        'events': Counter(), 'sizes': defaultdict(list), 'speeds': defaultdict(list),
        'real_minutes': 0.0, 'object_free_minutes': 0.0, 'synthetic_negative_minutes': 0.0,
        'total_minutes': 0.0, 'clips': 0, 'robustness_minutes': 0.0,
        'real_minutes_by_category': Counter(), 'object_free_by_category': Counter(),
    })
    for row in rows:
        key = '{}/{}'.format(row['split'], 'night' if row['night'] else 'day')
        part = report[key]
        minutes = (row['eval_last'] - row['eval_first'] + 1) / row['fps'] / 60.0
        if row.get('robustness'):
            part['robustness_minutes'] += minutes
            continue
        part['clips'] += 1
        part['total_minutes'] += minutes
        for event in row['events']:
            label = '{}:{}'.format(event['tier'], event.get('class', event['kind']))
            part['events'][label] += 1
            size = _event_size(event)
            if size is not None:
                part['sizes'][event.get('class', event['kind'])].append(size)
            unit, speed = _event_speed(event)
            if unit:
                part['speeds']['{}:{}'.format(event.get('class', event['kind']), unit)].append(speed)
        source = row['source']
        if source == 'cdnet':
            category = row['video'].split('/')[0]
            part['real_minutes'] += minutes
            part['real_minutes_by_category'][category] += minutes
            gt = json.loads((Path(clips_root) / row['gt']).read_text(encoding='utf-8'))
            objects = gt['objects']
            busy = [bool(objects.get(str(f))) for f in range(row['eval_first'], row['eval_last'] + 1)]
            free = object_free_frames(busy, row['fps']) / row['fps'] / 60.0
            part['object_free_minutes'] += free
            part['object_free_by_category'][category] += free
        elif source in ('composite_nightneg',) or (source == 'procedural' and row['negative']):
            part['synthetic_negative_minutes'] += minutes
    out = {}
    for key, part in sorted(report.items()):
        out[key] = {
            'clips': part['clips'],
            'total_minutes': round(part['total_minutes'], 1),
            'robustness_minutes': round(part['robustness_minutes'], 1),
            'events': dict(sorted(part['events'].items())),
            'size_px_p0_25_50_75_100': {k: _percentiles(v) for k, v in sorted(part['sizes'].items())},
            'speed_p0_25_50_75_100': {k: _percentiles(v) for k, v in sorted(part['speeds'].items())},
            'real_background_minutes': round(part['real_minutes'], 1),
            'object_free_minutes': round(part['object_free_minutes'], 1),
            'synthetic_negative_minutes': round(part['synthetic_negative_minutes'], 1),
            'real_minutes_by_category': {k: round(v, 1) for k, v in sorted(part['real_minutes_by_category'].items())},
            'object_free_by_category': {k: round(v, 1) for k, v in sorted(part['object_free_by_category'].items())},
        }
    return out


def write_manifest(labels_path, manifest_path, fps_table):
    labels_path = Path(labels_path)
    rows = json.loads(labels_path.read_text(encoding='utf-8'))
    manifest = {
        'citation': CITATION,
        'processing_side_px': 320,
        'splits': CDNET_SPLITS,
        'seeds': SPLIT_SEEDS,
        'fps_plan': fps_table,
        'clips': [
            {key: row.get(key) for key in (
                'clip', 'split', 'night', 'source', 'video', 'fps', 'step', 'seed',
                'eval_first', 'eval_last', 'robustness', 'night_noise',
            )} | {'events': len(row['events'])}
            for row in rows
        ],
        'report': summarize(rows, labels_path.parent),
    }
    Path(manifest_path).write_text(json.dumps(manifest, indent=1, sort_keys=False), encoding='utf-8')
    return manifest
