"""GROUP miss rule (decision after stage 3), reported next to the strict one.

New required objects that appear within GROUP_WINDOW_S of each other and
whose boxes, on the frame where the later one appears, are within the blob
merge distance (or overlap) form a group (transitively).  A group counts as
caught when at least one member is detected.  The selection rule from stage
4 on uses the GROUP miss count; the strict count is informational.

Events: dicts with 'id', 'tier', 'first' (first scored frame) and
'detected'; boxes_at(id, frame) -> (x1, y1, x2, y2) or None.
"""

import math

GROUP_WINDOW_S = 1.0


def box_gap(a, b):
    """Euclidean gap between two boxes (0 when they touch or overlap)."""
    dx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return math.hypot(dx, dy)


def groups(events, boxes_at, fps, distance, window_s=GROUP_WINDOW_S):
    """[[id, ...]] of the required events, in order of appearance."""
    required = sorted((e for e in events if e['tier'] == 'required'), key=lambda e: (e['first'], e['id']))
    parent = {e['id']: e['id'] for e in required}

    def root(oid):
        while parent[oid] != oid:
            parent[oid] = parent[parent[oid]]
            oid = parent[oid]
        return oid

    limit = window_s * float(fps)
    for index, later in enumerate(required):
        for earlier in required[:index]:
            if later['first'] - earlier['first'] > limit:
                continue
            frame = later['first']
            a, b = boxes_at(earlier['id'], frame), boxes_at(later['id'], frame)
            if a is not None and b is not None and box_gap(a, b) <= distance:
                parent[root(later['id'])] = root(earlier['id'])
    out = {}
    for e in required:
        out.setdefault(root(e['id']), []).append(e['id'])
    return list(out.values())


def group_misses(events, found):
    """(strict misses, group misses)."""
    detected = {e['id']: e['detected'] for e in events}
    strict = sum(1 for g in found for oid in g if not detected[oid])
    return strict, sum(1 for g in found if not any(detected[oid] for oid in g))
