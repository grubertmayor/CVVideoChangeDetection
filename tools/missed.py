"""What a missed object is (S14 M, the user's definition): the alarm never went off on it.

During its whole life no box of an alerted identity ever covered it. A person who walks beside another one inside the same
alerted box is not missed: the operator was called and sees both. «No alert of its own» is the stricter, older number and
stays as a second column.

A box around more than half of the picture says «somewhere in the picture» and shows nobody (S15 D5): one false box of that
size hid 60 missed objects. It counts only for an object that fills half of the box itself.
"""

COVERED_SHARE = 0.5            # of the smaller of the two boxes
LARGEST_SHARE = 0.5            # of the picture
SLACK_FRAMES = 2               # tracker boxes lag: the object may have been there this many frames ago

MISSED, NO_OWN = 'пропущено', 'без власної тривоги'


def too_large(box, picture):
    """The part of the box inside the picture (width, height) is more than half of it."""
    if picture is None:
        return False
    w, h = min(box[2], picture[0]) - max(box[0], 0), min(box[3], picture[1]) - max(box[1], 0)
    return max(w, 0) * max(h, 0) > LARGEST_SHARE * picture[0] * picture[1]


def covers(box, target, picture=None):
    """The box is on the object: at least half of the smaller one lies inside the other (a box around two people, a box
    on the legs only). A box that is too large for ``picture`` must be filled by the object."""
    w = min(box[2], target[2]) - max(box[0], target[0])
    h = min(box[3], target[3]) - max(box[1], target[1])
    if w <= 0 or h <= 0:
        return False
    sizes = (box[2] - box[0]) * (box[3] - box[1]), (target[2] - target[0]) * (target[3] - target[1])
    smaller = sizes[0] if too_large(box, picture) else min(sizes)
    return w * h >= COVERED_SHARE * max(smaller, 1e-6)


def covered_objects(shown, gt, slack=SLACK_FRAMES, picture=None):
    """Ids of the objects that were ever under a box of an alerted identity.

    ``shown``: (frame, track id, box) for every frame an alerted identity has a box; ``gt['objects']``: {str(frame):
    [[x1, y1, x2, y2, object id], ...]}."""
    found = set()
    for frame, _track, box in shown:
        if box is None:
            continue
        for number in range(frame - slack, frame + 1):
            found.update(o[4] for o in gt['objects'].get(str(number), ()) if o[4] not in found and covers(box, o, picture))
    return found


def shown_objects(row, gt, run, shown, picture):
    """Ids of the objects the operator was shown: an alert on it, or ever inside the box of an alerted identity; boxes
    that are too large do not count."""
    from tools.opt import evaluate            # it imports the module that imports this one

    precise = evaluate.ClipRun(run.clip, alerts=[a for a in run.alerts if a[2] is None or not too_large(a[2], picture)])
    called = {e['object_id'] for e in evaluate.score_clip(row, gt, precise)['events'] if e['detected']}
    return called | covered_objects(shown, gt, picture=picture)


class ShownBoxes:
    """Collects ``shown`` while a clip runs: an identity counts from its alert on."""

    def __init__(self):
        self.rows, self._alerted = [], set()

    def add(self, frame, ids, boxes, new):
        self._alerted.update(int(i) for i in new)
        self.rows += [(frame, int(i), tuple(float(v) for v in box[:4])) for i, box in zip(ids, boxes)
                      if i is not None and int(i) in self._alerted]


def totals(objects):
    """{'day' | 'night': (events, missed, without an own alert)} of [(night, shown, own alert), ...]."""
    out = {}
    for part in ('day', 'night'):
        mine = [o for o in objects if bool(o[0]) == (part == 'night')]
        out[part] = (len(mine), sum(not o[1] for o in mine), sum(not o[2] for o in mine))
    return out


def _share(count, events):
    return '{} ({:.0f} %)'.format(count, 100.0 * count / events) if events else str(count)


def totals_text(counted):
    """«подій: день 178, ніч 203; день: пропущено 7 (4 %), без власної тривоги 56 (31 %); ніч: ...»."""
    parts = ['подій: день {}, ніч {}'.format(counted['day'][0], counted['night'][0])]
    for part, name in (('day', 'день'), ('night', 'ніч')):
        events, lost, no_own = counted[part]
        if events:
            parts.append('{}: {} {}, {} {}'.format(name, MISSED, _share(lost, events), NO_OWN, _share(no_own, events)))
    return '; '.join(parts)
