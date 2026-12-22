"""Classify an alert against per-frame ground truth (B1, CDnet convention).

- overlaps a GT object (an event OR a short GT fragment that was filtered
  out of the events): not a false alarm, attributed to that object;
- overlaps only an unknown-motion (170) zone: ignored;
- anything else: a false alarm.
False alarms are counted on ALL frames of a clip, so "real-background
minutes" is the full clip duration.
"""

OBJECT = 'object'
IGNORED = 'ignored'
FALSE_ALARM = 'false_alarm'


def _overlap(a, b):
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _area(box, other):
    return max(0, min(box[2], other[2]) - max(box[0], other[0])) * max(
        0, min(box[3], other[3]) - max(box[1], other[1])
    )


def classify_alert(box, objects, dontcare):
    """(kind, object_id) for an alert box at one frame.

    objects: [[x1, y1, x2, y2, object_id], ...] of every GT object (events
    and fragments) on that frame; dontcare: [[x1, y1, x2, y2], ...] of 170
    zones.  The object with the largest overlap wins.
    """
    best, best_area = None, 0
    for obj in objects or ():
        area = _area(box, obj)
        if area > best_area:
            best, best_area = obj[4], area
    if best is not None:
        return OBJECT, best
    if any(_overlap(box, zone) for zone in dontcare or ()):
        return IGNORED, None
    return FALSE_ALARM, None
