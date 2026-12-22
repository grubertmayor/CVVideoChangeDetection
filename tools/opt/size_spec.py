"""Minimum size of a required object (decision after stage 3: min_area 80).

Blobs under 80 processing pixels are dropped on purpose (noise), so a
required object that never reaches the size of an ~80 px mask is DON'T CARE:
neither a miss nor a false alarm.  Size = height for a person, the longer
box side for a vehicle, in processing pixels (320 px clips).

REQUIRED_MIN_SIZE is measured on the stage datasets' object masks (TUNE and
VALIDATION, every 5th frame): median mask area 74 px at person height
14-16 px and 108 px at 16-18 px; 96 px at vehicle length 14-16 px.  The
sprites alone give 80 px at person height ~20 px and vehicle length ~14 px.

Frame level (stage metrics, mask_metrics and blob_metrics): a frame where a
required object is below its minimum size counts as a frame where it is not
visible, so its detection window starts when it first reaches the size; an
object that never does is not scored at all.  Event level (evaluate): an
event whose largest size over the clip is below the minimum is DONTCARE_TIER.
The object masks are the source; their instance ids are the event ids.
"""

import json
from pathlib import Path

import numpy as np

from tools.opt.object_masks import MaskReader

REQUIRED_MIN_SIZE = {'person': 16, 'vehicle': 14}
DONTCARE_TIER = 'dontcare_small'
SIZE_CACHE = Path(__file__).resolve().parents[2] / 'datasets' / 'stage_runs' / 'required_sizes.json'


def main_size(cls, height, width):
    return height if cls == 'person' else max(height, width)


def scored_pixels(meta, pixels, width):
    """Visible pixels of an instance in one frame; 0 for a required object below its minimum size."""
    minimum = REQUIRED_MIN_SIZE.get(meta.get('class')) if meta.get('tier') == 'required' else None
    if minimum is None or pixels.size == 0:
        return int(pixels.size)
    rows, cols = np.divmod(pixels, width)
    size = main_size(meta['class'], int(rows.max() - rows.min() + 1), int(cols.max() - cols.min() + 1))
    return int(pixels.size) if size >= minimum else 0


def classes(path):
    reader = MaskReader(path)
    try:
        return {m['id']: m.get('class') for m in reader.instances.values() if m.get('tier') == 'required'}
    finally:
        reader.close()


def instance_sizes(path):
    """{instance id: largest main size over the clip} of the required instances."""
    reader = MaskReader(path)
    try:
        required = {label: m for label, m in reader.instances.items() if m.get('tier') == 'required'}
        sizes = {m['id']: 0 for m in required.values()}
        for key in reader._present:
            if not key.startswith('f'):
                continue
            frame = reader.frame(int(key[1:]))
            for label in np.intersect1d(np.unique(frame), list(required)):
                ys, xs = np.nonzero(frame == label)
                meta = required[int(label)]
                size = main_size(meta.get('class'), int(ys.max() - ys.min() + 1), int(xs.max() - xs.min() + 1))
                sizes[meta['id']] = max(sizes[meta['id']], size)
        return sizes
    finally:
        reader.close()


def small_ids(sizes, classes_by_id):
    return {oid for oid, size in sizes.items()
            if classes_by_id.get(oid) in REQUIRED_MIN_SIZE and size < REQUIRED_MIN_SIZE[classes_by_id[oid]]}


def small_by_clip(rows, root, cache=SIZE_CACHE):
    """{clip: set of don't-care instance ids}; sizes cached per clip."""
    stored = json.loads(Path(cache).read_text(encoding='utf-8')) if Path(cache).is_file() else {}
    changed = False
    out = {}
    for row in rows:
        if row['clip'] not in stored:
            path = Path(root) / row['masks']
            stored[row['clip']] = {'sizes': instance_sizes(path), 'classes': classes(path)}
            changed = True
        entry = stored[row['clip']]
        out[row['clip']] = small_ids(entry['sizes'], entry['classes'])
    if changed:
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        Path(cache).write_text(json.dumps(stored, indent=1), encoding='utf-8')
    return out


def restamp(result, small):
    """A copy of a clip result with the small required instances moved to DONTCARE_TIER."""
    if not small:
        return result
    instances = [dict(i, tier=DONTCARE_TIER) if i.get('id') in small and i.get('tier') == 'required' else i
                 for i in result['instances']]
    return dict(result, instances=instances)
