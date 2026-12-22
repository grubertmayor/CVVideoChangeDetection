"""Object events and negative segments from CDnet ground truth (A2, A3).

CDnet GT values: 0 static, 50 hard shadow, 85 outside ROI, 170 unknown
motion, 255 motion.  Only 255 inside the spatial ROI is foreground; 170 is
neither object nor background: a don't-care zone (unknown_boxes).

Events: connected components of foreground are linked over time into
instances by box overlap.  An instance is a NEW MOVING object when
- it is not present on the first frame of the temporal ROI,
- it was not born by splitting off another instance, and
- it moves: its centre travels >= MOVE_HEIGHT_FRACTION of its height, or its
  area changes monotonically by >= AREA_CHANGE_RATIO (approaching or
  receding the camera).
Frame numbers are 1-based indices into the given mask sequence.
"""

import cv2
import numpy as np

GT_STATIC = 0
GT_SHADOW = 50
GT_OUTSIDE_ROI = 85
GT_UNKNOWN = 170
GT_MOTION = 255

# [ПРИПУЩЕННЯ] values below are chosen, not measured.
MOVE_HEIGHT_FRACTION = 0.5      # centre travel / height for "moving"
AREA_CHANGE_RATIO = 1.5         # monotonic area change for "moving"
MONOTONIC_STEP_SHARE = 0.7      # share of area steps in the trend direction
MOTION_START_FRACTION = 0.1     # centre travel / height that marks motion start
MOTION_START_AREA = 1.1         # area ratio that marks motion start
MIN_COMPONENT_AREA = 10         # px; smaller GT specks are ignored
LINK_GAP_FRAMES = 5             # an instance survives this many missed frames
LINK_EXPAND = 0.5               # box expansion (of its size) for linking
# An instance missing while touching the frame border has left the scene.
# Initial-lineage instances that vanish inside the frame are remembered, and
# an object reappearing near one of them is the same (initial) object.
PERSON_ASPECT = 1.3             # height / width
VEHICLE_ASPECT = 1.2            # width / height
VEHICLE_MIN_AREA_SHARE = 0.003  # a compact blob this large is a vehicle head-on
EVENT_MIN_SECONDS = 0.5         # shorter instances are GT fragments, not objects
EVENT_MIN_HEIGHT = 8            # px (processing pixels in analyze())
TYPICAL_VEHICLE_SPEED = 12.0    # m/s, for the FPS outlier check only
CAR_LENGTH_M = 4.5
NEGATIVE_MIN_SECONDS = 10.0
NEGATIVE_MARGIN_SECONDS = 2.0   # after any object, before frames count as negative


def _roi(mask, roi):
    return np.ones(mask.shape[:2], bool) if roi is None else np.asarray(roi, bool)


def _components(mask, roi):
    foreground = ((mask == GT_MOTION) & roi).astype(np.uint8)
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(foreground, connectivity=8)
    found = []
    for index in range(1, count):
        x, y, w, h, area = (int(value) for value in stats[index])
        if area >= MIN_COMPONENT_AREA:
            found.append({
                'box': (x, y, x + w, y + h),
                'area': area,
                'center': (float(centroids[index][0]), float(centroids[index][1])),
                'mask': labels == index,
            })
    return found


def _expand(box, fraction):
    x1, y1, x2, y2 = box
    dx, dy = (x2 - x1) * fraction, (y2 - y1) * fraction
    return (x1 - dx, y1 - dy, x2 + dx, y2 + dy)


def _intersects(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _link_score(instance, component, frame):
    """Pixel overlap links across a gap; a consecutive frame may also link by
    proximity (fast objects whose masks do not overlap)."""
    if not _intersects(_expand(instance['box'], LINK_EXPAND), component['box']):
        return None
    overlap = int(np.count_nonzero(instance['mask'] & component['mask']))
    if overlap:
        return float(overlap)
    if frame - instance['last'] != 1:
        return None
    x1, y1, x2, y2 = instance['box']
    cx, cy = instance['center']
    reach = max(x2 - x1, y2 - y1)
    ox, oy = component['center']
    return 1e-3 if np.hypot(ox - cx, oy - cy) <= reach else None


def _touches_border(box, shape):
    x1, y1, x2, y2 = box
    return x1 <= 0 or y1 <= 0 or x2 >= shape[1] or y2 >= shape[0]


def _expire(active, frame, shape, ghosts):
    """Drop instances that left: unmatched at the border, or past the gap.

    Instances of the initial lineage that vanish inside the frame become
    ghosts, so the same object coming back later is not a new one.
    """
    kept = []
    for inst in active:
        missing = inst['last'] < frame - 1
        if missing and _touches_border(inst['box'], shape):
            continue
        if frame - inst['last'] > LINK_GAP_FRAMES + 1:
            if inst['initial']:
                ghosts.append(inst)
            continue
        kept.append(inst)
    return kept


def _haunted(component, ghosts):
    for ghost in ghosts:
        if _intersects(_expand(ghost['box'], LINK_EXPAND), component['box']):
            ghosts.remove(ghost)
            return True
    return False


def _track(masks, roi, first, last):
    instances, active, ghosts = [], [], []
    shape = masks[0].shape[:2]
    for frame in range(first, last + 1):
        components = _components(masks[frame - 1], roi)
        active = _expire(active, frame, shape, ghosts)
        previous_masks = [inst['mask'] for inst in active]
        pairs = []
        for i, inst in enumerate(active):
            for j, comp in enumerate(components):
                score = _link_score(inst, comp, frame)
                if score is not None:
                    pairs.append((score, i, j))
        pairs.sort(reverse=True)
        taken_inst, taken_comp = set(), set()
        for _, i, j in pairs:
            if i in taken_inst or j in taken_comp:
                continue
            taken_inst.add(i)
            taken_comp.add(j)
            inst, comp = active[i], components[j]
            inst.update(box=comp['box'], mask=comp['mask'], center=comp['center'], last=frame)
            inst['history'].append((frame, comp['box'], comp['area'], comp['center']))
        for j, comp in enumerate(components):
            if j in taken_comp:
                continue
            # Split: the piece overlaps the previous mask of an instance that
            # continued with another piece in this frame.
            split = any(
                np.any(previous_masks[i] & comp['mask']) for i in taken_inst
            )
            inst = {
                'first': frame,
                'last': frame,
                'box': comp['box'],
                'mask': comp['mask'],
                'center': comp['center'],
                'initial': frame == first or (not split and _haunted(comp, ghosts)),
                'split': split,
                'history': [(frame, comp['box'], comp['area'], comp['center'])],
            }
            instances.append(inst)
            active.append(inst)
    return instances


def _heights(history):
    return [box[3] - box[1] for _, box, _, _ in history]


def _area_trend(history):
    """+1 / -1 when the area changes monotonically by AREA_CHANGE_RATIO, else 0."""
    areas = np.array([area for _, _, area, _ in history], float)
    if len(areas) < 6:
        return 0
    third = max(1, len(areas) // 3)
    start, end = areas[:third].mean(), areas[-third:].mean()
    ratio = end / start if start > 0 else 0.0
    if ratio >= AREA_CHANGE_RATIO:
        direction = 1
    elif ratio > 0 and ratio <= 1.0 / AREA_CHANGE_RATIO:
        direction = -1
    else:
        return 0
    steps = np.sign(np.diff(areas))
    steps = steps[steps != 0]
    if not len(steps) or np.mean(steps == direction) < MONOTONIC_STEP_SHARE:
        return 0
    return direction


def _moves(history):
    height = float(np.median(_heights(history)))
    x0, y0 = history[0][3]
    travel = max(np.hypot(c[0] - x0, c[1] - y0) for _, _, _, c in history)
    return travel >= MOVE_HEIGHT_FRACTION * height or _area_trend(history) != 0


def _motion_start(history):
    """The frame before the first one that reaches the motion-start thresholds."""
    height = float(np.median(_heights(history)))
    x0, y0 = history[0][3]
    area0 = history[0][2]
    previous = history[0][0]
    for frame, _, area, center in history[1:]:
        travel = np.hypot(center[0] - x0, center[1] - y0)
        ratio = max(area / area0, area0 / area) if area0 and area else 1.0
        if travel >= MOTION_START_FRACTION * height or ratio >= MOTION_START_AREA:
            return previous
        previous = frame
    return history[0][0]


def _kind(history, frame_area):
    """Guess from the box with the largest area (least cut by the border)."""
    _, box, area, _ = max(history, key=lambda item: item[2])
    width, height = box[2] - box[0], box[3] - box[1]
    if height >= PERSON_ASPECT * width:
        return 'person'
    if width >= VEHICLE_ASPECT * height or area >= VEHICLE_MIN_AREA_SHARE * frame_area:
        return 'vehicle'  # wide, or a large compact blob (vehicle seen head-on)
    return 'unknown'


def _scaled(box, scale):
    return [int(round(value * scale)) for value in box]


def _speed(history):
    """Median centre travel per frame (px of the masks) and the main axis."""
    steps = []
    for (f0, _, _, c0), (f1, _, _, c1) in zip(history, history[1:]):
        steps.append(np.hypot(c1[0] - c0[0], c1[1] - c0[1]) / max(1, f1 - f0))
    (x0, y0), (x1, y1) = history[0][3], history[-1][3]
    return (float(np.median(steps)) if steps else 0.0), abs(x1 - x0) > abs(y1 - y0)


def _events(instances, fps, frame_area, min_seconds, min_height, scale):
    min_frames = max(2, int(round(min_seconds * fps)))
    events = []
    for inst in instances:
        history = inst['history']
        if inst['initial'] or inst['split'] or inst['last'] - inst['first'] + 1 < min_frames:
            continue
        if max(_heights(history)) * scale < min_height or not _moves(history):
            continue
        kind = _kind(history, frame_area)
        speed, horizontal = _speed(history)
        widest = max(history, key=lambda item: item[2])[1]
        events.append({
            'object_id': inst['id'],
            'first_object_frame': inst['first'],
            'motion_start_frame': _motion_start(history),
            'last_frame': inst['last'],
            'kind': kind,
            'tier': 'required' if kind in ('person', 'vehicle') else 'other',
            'first_box': _scaled(history[0][1], scale),
            'max_height': int(round(max(_heights(history)) * scale)),
            'speed_px': round(speed * scale, 3),
            'length_px': int(round((widest[2] - widest[0]) * scale)),
            'horizontal': bool(horizontal),
            'fps': float(fps),
        })
    events.sort(key=lambda event: (event['first_object_frame'], event['first_box']))
    return events


def _instances(masks, roi, first_frame, last_frame):
    last = len(masks) if last_frame is None else min(last_frame, len(masks))
    instances = _track(masks, _roi(masks[0], roi), first_frame, last)
    for number, inst in enumerate(instances, start=1):
        inst['id'] = number
    return instances, last


def derive_events(masks, fps, roi=None, first_frame=1, last_frame=None,
                  min_seconds=EVENT_MIN_SECONDS, min_height=EVENT_MIN_HEIGHT):
    """New moving objects as label events (frame numbers 1-based).

    ``min_height`` is in the pixels of ``masks``; callers working at another
    resolution use analyze() with ``scale``.
    """
    if not len(masks):
        return []
    instances, _ = _instances(masks, roi, first_frame, last_frame)
    frame_area = masks[0].shape[0] * masks[0].shape[1]
    return _events(instances, fps, frame_area, min_seconds, min_height, 1.0)


def analyze(masks, fps, roi=None, first_frame=1, last_frame=None, scale=1.0,
            min_seconds=EVENT_MIN_SECONDS, min_height=EVENT_MIN_HEIGHT, with_dontcare=True):
    """Events plus per-frame ground truth for alert attribution.

    Boxes are scaled by ``scale`` (masks -> processing pixels); ``min_height``
    is in processing pixels.  Returns {'events', 'objects', 'dontcare'}:
    objects = {frame: [[x1, y1, x2, y2, object_id], ...]} for EVERY GT
    instance (events, initial objects, split pieces and short fragments).
    """
    if not len(masks):
        return {'events': [], 'objects': {}, 'dontcare': {}}
    instances, last = _instances(masks, roi, first_frame, last_frame)
    frame_area = masks[0].shape[0] * masks[0].shape[1]
    objects = {}
    for inst in instances:
        for frame, box, _, _ in inst['history']:
            objects.setdefault(frame, []).append(_scaled(box, scale) + [inst['id']])
    dontcare = {} if not with_dontcare else {
        frame: [_scaled(box, scale) for box in boxes]
        for frame, boxes in unknown_boxes(masks, roi, first_frame, last).items()
    }
    return {
        'events': _events(instances, fps, frame_area, min_seconds, min_height, scale),
        'objects': objects,
        'dontcare': dontcare,
    }


def estimate_fps(events, speed_mps=TYPICAL_VEHICLE_SPEED, length_m=CAR_LENGTH_M,
                 min_vehicles=3):
    """Frame rate implied by lateral vehicles of known length, or None.

    fps = speed (m/s) * px per metre / px per frame.  Only for finding
    outliers: real speeds vary, so the estimate is rough.
    """
    estimates = [
        speed_mps * (event['length_px'] / length_m) / event['speed_px']
        for event in events
        if event['kind'] == 'vehicle' and event.get('horizontal')
        and event['speed_px'] > 0 and event['length_px'] > 0
    ]
    if len(estimates) < min_vehicles:
        return None
    return float(np.median(estimates))


def unknown_boxes(masks, roi=None, first_frame=1, last_frame=None):
    """{frame: [[x1, y1, x2, y2], ...]} of unknown-motion (170) regions in the ROI.

    These are don't-care zones: an alert overlapping one is neither a hit
    nor a false alarm.
    """
    if not len(masks):
        return {}
    last = len(masks) if last_frame is None else min(last_frame, len(masks))
    region = _roi(masks[0], roi)
    found = {}
    for frame in range(first_frame, last + 1):
        unknown = ((masks[frame - 1] == GT_UNKNOWN) & region).astype(np.uint8)
        if not unknown.any():
            continue
        count, _, stats, _ = cv2.connectedComponentsWithStats(unknown, connectivity=8)
        found[frame] = [
            [int(x), int(y), int(x + w), int(y + h)] for x, y, w, h, _ in stats[1:count]
        ]
    return found


def negative_segments(masks, fps, roi=None, first_frame=1, last_frame=None,
                      min_seconds=NEGATIVE_MIN_SECONDS, margin_seconds=NEGATIVE_MARGIN_SECONDS):
    """(start, end) frame runs with no object (255) inside the ROI.

    Unknown motion (170) does not end a run; it is a don't-care zone (see
    unknown_boxes).  Small 170 patches are frequent in CDnet (e.g. overpass),
    so excluding their frames would leave almost no negatives.
    """
    if not len(masks):
        return []
    last = len(masks) if last_frame is None else min(last_frame, len(masks))
    region = _roi(masks[0], roi)
    margin = int(round(margin_seconds * fps))
    minimum = max(1, int(round(min_seconds * fps)))
    blocked_until = first_frame - 1
    segments, start = [], None
    for frame in range(first_frame, last + 1):
        mask = masks[frame - 1]
        busy = bool(np.any((mask == GT_MOTION) & region))
        if busy:
            blocked_until = frame + margin
        clean = frame > blocked_until
        if clean and start is None:
            start = frame
        if not clean and start is not None:
            segments.append((start, frame - 1))
            start = None
    if start is not None:
        segments.append((start, last))
    return [(a, b) for a, b in segments if b - a + 1 >= minimum]
