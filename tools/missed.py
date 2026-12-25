"""What a missed object is (S14 M, the user's definition): the alarm never went off on it.

During its whole life no box of an alerted identity ever covered it. A person who walks beside another one inside the same
alerted box is not missed: the operator was called and sees both. «No alert of its own» is the stricter, older number and
stays as a second column.
"""

COVERED_SHARE = 0.5            # of the smaller of the two boxes
SLACK_FRAMES = 2               # tracker boxes lag: the object may have been there this many frames ago

MISSED, NO_OWN = 'пропущено', 'без власної тривоги'


def covers(box, target):
    """The box is on the object: at least half of the smaller one lies inside the other (a box around two people, a box
    on the legs only)."""
    w = min(box[2], target[2]) - max(box[0], target[0])
    h = min(box[3], target[3]) - max(box[1], target[1])
    if w <= 0 or h <= 0:
        return False
    smaller = min((box[2] - box[0]) * (box[3] - box[1]), (target[2] - target[0]) * (target[3] - target[1]))
    return w * h >= COVERED_SHARE * max(smaller, 1e-6)


def covered_objects(shown, gt, slack=SLACK_FRAMES):
    """Ids of the objects that were ever under a box of an alerted identity.

    ``shown``: (frame, track id, box) for every frame an alerted identity has a box; ``gt['objects']``: {str(frame):
    [[x1, y1, x2, y2, object id], ...]}."""
    found = set()
    for frame, _track, box in shown:
        if box is None:
            continue
        for number in range(frame - slack, frame + 1):
            found.update(o[4] for o in gt['objects'].get(str(number), ()) if o[4] not in found and covers(box, o))
    return found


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
