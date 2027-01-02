"""What was really there: false alerts and missed objects by the rules of the program's own benches (tools.missed, S21).

The answer for a box does not depend on what is decided about its track, so every sight is judged once; the score of any
set of alerts is then a look into tables.
"""
from dataclasses import dataclass

import numpy as np

from tools import false_alerts, missed
from tools.opt import evaluate
from tools.opt.attribution import FALSE_ALARM, OBJECT

FALSE, HIT, IGNORED, SHADOW = range(4)


@dataclass
class Truth:
    row: dict                          # as in labels.json: fps, eval_first, eval_last, events
    gt: dict                           # objects and dontcare per frame (from 1), roi_mask
    size: tuple                        # width, height
    pixels: object = None              # index -> levels of the CDnet ground truth; None: nobody marked shadows

    def moved(self, seconds):
        """The objects at another time of the clip, around its end: what is found then is found by chance."""
        first, last = self.row['eval_first'], self.row['eval_last']
        length, shift = last - first + 1, int(round(seconds * self.row['fps']))
        objects = {str((int(f) - first + shift) % length + first): each for f, each in self.gt['objects'].items() if first <= int(f) <= last}
        return Truth(self.row, dict(self.gt, objects=objects), self.size, self.pixels)


def judge(sights, truth, mask_of=None):
    """``mask_of(index)``: the mask of a frame, for the rule about shadows."""
    row, gt = truth.row, truth.gt
    kind, hit, covers = np.full(len(sights), IGNORED, np.int8), [None] * len(sights), [()] * len(sights)
    levels = (None, None)
    for i, (index, box) in enumerate(zip(sights.frame.tolist(), sights.box.tolist())):
        frame, box = index + 1, tuple(float(v) for v in box)
        near = [o for f in range(frame - missed.SLACK_FRAMES, frame + 1) for o in gt['objects'].get(str(f), ())]
        covers[i] = tuple({o[4] for o in near if missed.covers(box, o, truth.size)})
        if not row['eval_first'] <= frame <= row['eval_last']:
            continue
        answer, number = evaluate._attribute(row, gt, frame, box)
        if answer == OBJECT:
            kind[i], hit[i] = HIT, number
        elif answer == FALSE_ALARM:
            kind[i] = FALSE
            if truth.pixels is not None and mask_of is not None:
                if levels[0] != index:
                    levels = index, truth.pixels(index)
                if false_alerts.kind_of(answer, false_alerts.truth_pixels(levels[1], mask_of(index), box)) == 'shadow':
                    kind[i] = SHADOW
    return Judged(sights, truth, kind, hit, covers)


class Judged:
    def __init__(self, sights, truth, kind, hit, covers):
        self.sights, self.truth, self.kind, self.hit, self.covers = sights, truth, kind, hit, covers
        self.events = [(evaluate._object_id(e, n), e) for n, e in enumerate(truth.row['events'], start=1) if e['tier'] == 'required']
        self._mine = sights.tracks()
        self._large = np.array([missed.too_large(box, truth.size) for box in sights.box.tolist()], bool)
        self._covered = {}

    def _shown_by(self, number, index):
        """Objects that a track covers from its alert on."""
        key = number, index
        if key not in self._covered:
            mine = self._mine[number]
            self._covered[key] = {o for i in mine[self.sights.frame[mine] >= index] for o in self.covers[i]}
        return self._covered[key]

    def score(self, alerts):
        """{'false': [(frame from 1, track)], 'shadow': [...], 'objects': [{id, shown, own, inherited, tta_s, ...}]} of {track: frame}.
        ``shown``: a box that has alerted covers it, the count of the program's bench. ``own``: an alert came on it. ``inherited``: shown,
        but only by alerts from before it came, a track that hopped over from somebody else."""
        out, first, called, latest = {FALSE: [], SHADOW: [], IGNORED: [], HIT: []}, {}, set(), {}
        for number, index in sorted(alerts.items(), key=lambda item: (item[1], item[0])):
            mine = self._mine[number]
            i = mine[np.searchsorted(self.sights.frame[mine], index)]
            out[self.kind[i]].append((index + 1, number))
            if self.kind[i] == HIT:
                first.setdefault(self.hit[i], index + 1)
                if not self._large[i]:
                    called.add(self.hit[i])
            latest.update({name: max(index + 1, latest.get(name, 0)) for name in self._shown_by(number, index)})
        fps = float(self.truth.row['fps'])
        objects = [{'id': name, 'shown': name in called or name in latest, 'own': name in first,
                    'inherited': name not in called and 0 < latest.get(name, 0) < e['first_object_frame'], 'first': e['first_object_frame'],
                    'last': e['last_frame'], 'kind': e['kind'],
                    'tta_s': round((first[name] - e['first_object_frame'] + 1) / fps, 3) if name in first else None} for name, e in self.events]
        return {'false': out[FALSE], 'shadow': out[SHADOW], 'objects': objects}
