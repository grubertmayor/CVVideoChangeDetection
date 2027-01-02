"""The last question before an alert (S21).

The proof in ``motion_confirmer.py`` sees only boxes. When it has just said yes to a track that has not alerted yet, the picture
is asked too:

* **Does anything change there at all?** The blob now is compared with the same place ``AGO_S`` ago, without the smooth part of the
  difference. Where nothing changed, it is the old place of somebody who left, or a patch of sun the model dissolves slowly; where
  it is only darker and every detail of before is still there, it is a shade. A change of the size proves nothing there, only a
  way does, and twice the usual one. Somebody who came and stands changes nothing either, but hardly any detail of the empty scene is
  left there: that is an object, and no question is asked. A large blob, or one that came in through the edge, gets no instant alert either where the
  picture is what it was before the blob came: it may have come and stand already.
* **Does something always stir there?** (``second_look_restless``, off by default: it took 12 alerts from one fountain and made a few
  people later.) Tracks that end without ever becoming an object leave a mark on a map that fades within a
  minute: falling water, leaves, waves. A small track that never left such a place has to go three times the way.

A doubt is never a veto. It is asked again at every third sight, and whatever goes its way, or leaves the restless place, alerts.
"""

import math
from collections import deque

import cv2
import numpy as np

AGO_S, AGO_SLACK_S = 0.4, 0.15        # the earlier picture, and how far from that time it may be
AGAIN = 3                             # a held track is asked again at every third sight
KEPT_S, THINNED_S = 1.8, 0.1          # the time before a large new blob is asked about for 1.5 s; older pictures are kept apart
AROUND_PX = 12                        # of the picture around the box that is compared too
SMOOTH_PX = 9                         # smoother than this is light
WIDTH_PX = 320.0                      # all sizes are at this width; a smaller picture is taken as it is
FORGET_S = 5.0                        # a held track not seen for longer is gone
INSTANT = ('large', 'entered')        # proofs without a way
FLAT_LIGHT = 5.0                      # brightness levels a flat place may change as a whole and still be the same
SHADE_FINE, SHADE_SHARE = 7.0, 0.4    # fine change up to this, and up to this share of the detail of both pictures: a shade
LARGE_SHARE = 0.15                    # the same for a large blob that would alert at once: only an old place is that similar
STANDS_FINE, STANDS_SHARE = 5.0, 0.87 # fine difference from the empty scene and its share of the detail: an object stands there
CELL_PX = 4                           # of the map of restless places
FADES_S = 60.0                        # a mark on the map falls to a third in this time
SPLASH_SHARE = 0.02                   # of the picture; something larger is asked no question about its place
RESTLESS_LOW = 0.5                    # share of that the calmest box of the way must have
RESTLESS_USUAL = 1.4                  # times the average of the whole picture: rain is everywhere
DEFAULTS = {
    'second_look_enabled': True,
    'second_look_still': 2.5,         # brightness levels of fine change; less: the picture stands still
    'second_look_restless': 0.0,      # marks along the way of a track, on average; more: the place is restless; 0: not asked
}
STILL_WAY, RESTLESS_WAY = 2.0, 3.0    # times the usual way


class SecondLook:
    """Keeps the last pictures and the map of restless places. Per frame: ``see``, the tracker, ``learn``."""

    def __init__(self):
        self.still, self.restless = DEFAULTS['second_look_still'], DEFAULTS['second_look_restless']
        self.reset()

    def reset(self):
        """A new scene, or switched off."""
        self._pictures, self._mask, self._scale, self._empty = deque(), None, 1.0, None
        self._held, self._told = {}, set()
        self._marks, self._marked_at = None, 0.0        # the map of restless places and its time
        self._ways = {}                                 # number of a track that is no object yet -> [sights, cells it was in]

    def see(self, picture, mask, now, empty=None):
        """The frame the blobs of this frame were found in, their mask, and the picture of the empty scene, if there is one."""
        if self._marks is None or self._pictures and self._pictures[-1][1].shape != picture.shape:
            self.reset()
            height, width = picture.shape[:2]
            self._scale = max(1.0, width / WIDTH_PX)
            cell = CELL_PX * self._scale
            self._marks, self._marked_at = np.zeros((math.ceil(height / cell), math.ceil(width / cell)), np.float32), now
        self._pictures.append((now, picture.copy()))
        while self._pictures[0][0] < now - KEPT_S:
            self._pictures.popleft()
        self._thin(now - AGO_S - AGO_SLACK_S)
        self._mask, self._empty = mask, empty

    def _thin(self, until):
        """Of the pictures older than ``until`` the newest goes when it is close to the one before it."""
        old = sum(1 for then, _picture in self._pictures if then < until)
        if old > 1 and self._pictures[old - 1][0] - self._pictures[old - 2][0] < THINNED_S - 1e-6:
            del self._pictures[old - 1]

    def learn(self, states, now):
        """After the tracker: a track that ended without ever becoming an object leaves its mark where it was. Returns
        [(track number, why)] of the tracks that were kept back for the first time on this frame."""
        if now > self._marked_at:
            self._marks *= math.exp((self._marked_at - now) / FADES_S)
            self._marked_at = now
        alive, kept_back = set(), []
        for state in states:
            number = state['id']
            alive.add(number)
            why = (state['metrics'] or {}).get('why')
            if why is not None and number not in self._told:
                self._told.add(number)
                kept_back.append((number, why))
            if self.restless <= 0 or state['confirmed'] or number in self._told:      # an object, or one in doubt: a doubt must not feed the next one
                self._ways.pop(number, None)
            elif not state['coasting']:
                way = self._ways.setdefault(number, [0, np.zeros(self._marks.shape, bool)])
                way[0] += 1
                way[1][self._cells(state['box'])] = True
        for number in [number for number in self._ways if number not in alive]:
            sights, cells = self._ways.pop(number)
            if sights > 1:                              # one sight is noise
                self._marks[cells] += 1.0
        self._told &= alive
        self._held = {key: held for key, held in self._held.items() if now - held['at'] <= FORGET_S}
        return kept_back

    def judge(self, confirmer, result, boxes, times, key, small=False, born=math.inf):
        """``result`` of the proof, or a refusal while the track ``key``, first seen at ``born``, is in doubt."""
        held = self._held.get(key)
        if not result['confirmed']:
            if held is not None:
                held['sights'] += 1
            return result
        reason, now = result['reason'], times[-1]
        if held is None or held['sights'] % AGAIN == 0 or held['instant'] != (reason in INSTANT):
            doubt = self._doubt(reason, boxes, born)
            if doubt is None:
                self._held.pop(key, None)
                return result
            held = self._held.setdefault(key, {'sights': 0})
            held['doubt'], held['instant'] = doubt, reason in INSTANT
        held['sights'] += 1
        held['at'] = now
        way, size_counts, why = held['doubt']
        if reason not in INSTANT:
            far = confirmer.metrics(boxes, times, small, way)
            if far['confirmed'] and (size_counts or far['reason'] == 'motion'):
                del self._held[key]
                return far
        return dict(confirmer.refuse('held'), why=why)

    def nothing_changes(self, box):
        """Nearly all the detail at ``box`` is what it was ``AGO_S`` ago. Stricter than a doubt: night lights touch half of the
        picture."""
        change = self._change(box)
        return change is not None and change[0] < SHADE_FINE and change[1] < LARGE_SHARE and not self._stands(box)

    def _doubt(self, reason, boxes, born):
        """(times the usual way, whether a change of the size counts, why), or None."""
        change = self._change(boxes[-1], born if reason in INSTANT else math.inf)
        if reason in INSTANT:
            same = change is not None and change[0] < self.still and change[1] < LARGE_SHARE and not self._stands(boxes[-1])
            return (1.0, True, 'still') if same else None
        still = change is not None and self._same_picture(*change) and not self._stands(boxes[-1])
        if self._restless(boxes):
            return RESTLESS_WAY, not still, 'restless'
        return (STILL_WAY, False, 'still') if still else None

    def _same_picture(self, fine, share, light):
        """Nothing changed there, or it is only darker or brighter: a blurred hand has little detail too, but it takes away
        the detail that was there, and the light of a flat place."""
        return fine < self.still and light < FLAT_LIGHT or fine < SHADE_FINE and share < SHADE_SHARE

    def _restless(self, boxes):
        """The track never left a place where tracks keep ending without an object, and is no larger than a splash or a branch."""
        height, width = self._pictures[-1][1].shape[:2]
        x1, y1, x2, y2 = boxes[-1][:4]
        if self.restless <= 0 or (x2 - x1) * (y2 - y1) > SPLASH_SHARE * width * height:
            return False
        marks = [float(self._marks[self._cells(box)].mean()) for box in boxes]
        calmest = min(marks)
        return (calmest > RESTLESS_LOW * self.restless and sum(marks) / len(marks) > self.restless
                and calmest > RESTLESS_USUAL * float(self._marks.mean()))

    def _cells(self, box):
        x1, y1, x2, y2 = (int(max(0.0, float(v)) / (CELL_PX * self._scale)) for v in box[:4])
        return np.s_[y1:y2 + 1, x1:x2 + 1]

    def _earlier(self, born):
        """The picture of ``AGO_S`` ago, or the last one before ``born`` when that is older; None when it is not there."""
        ago = self._pictures[-1][0] - AGO_S
        then, picture = min(self._pictures, key=lambda each: abs(ago - each[0]))
        if then >= born - 1e-6:
            return next((picture for then, picture in reversed(self._pictures) if then < born - 1e-6), None)
        return picture if abs(ago - then) <= AGO_SLACK_S else None

    def _change(self, box, born=math.inf):
        """The blob against the same place earlier, or None: brightness levels of change without its smooth part, the same as a
        share of the detail of both pictures, and the whole change."""
        before = self._earlier(born)
        return None if before is None else self._difference(box, before)

    def _stands(self, box):
        """Hardly any detail of the empty scene is left at ``box``. Somebody's old place, sun and shade keep some of it."""
        found = None if self._empty is None else self._difference(box, self._empty)
        return found is not None and found[0] > STANDS_FINE and found[1] > STANDS_SHARE

    def _difference(self, box, other):
        """The blob in the picture of now against the same place of ``other``, which may have another size; None outside."""
        picture = self._pictures[-1][1]
        (height, width), around = picture.shape[:2], int(round(AROUND_PX * self._scale))
        x1, y1, x2, y2 = (int(round(float(v))) for v in box[:4])
        x1, y1, x2, y2 = max(0, x1 - around), max(0, y1 - around), min(width, x2 + around), min(height, y2 + around)
        if x1 >= x2 or y1 >= y2:
            return None
        inside = self._small(self._mask[y1:y2, x1:x2], cv2.INTER_NEAREST) > 0
        if not inside.any():
            return None
        now_grey = self._grey(self._small(picture[y1:y2, x1:x2], cv2.INTER_AREA))
        if other.shape == picture.shape:
            then = self._small(other[y1:y2, x1:x2], cv2.INTER_AREA)
        else:
            down, right = other.shape[0] / height, other.shape[1] / width
            then = other[int(y1 * down):max(int(y1 * down) + 1, round(y2 * down)), int(x1 * right):max(int(x1 * right) + 1, round(x2 * right))]
            then = cv2.resize(then, now_grey.shape[::-1], interpolation=cv2.INTER_AREA)
        then_grey = self._grey(then)
        whole = now_grey - then_grey
        fine = float(self._fine(whole)[inside].mean())
        detail = float((self._fine(now_grey) + self._fine(then_grey))[inside].mean())
        return fine, fine / max(detail, 1e-6), float(np.abs(whole)[inside].mean())

    def _small(self, part, how):
        if self._scale == 1.0:
            return part
        height, width = part.shape[:2]
        return cv2.resize(part, (max(1, round(width / self._scale)), max(1, round(height / self._scale))), interpolation=how)

    @staticmethod
    def _grey(part):
        return cv2.GaussianBlur(cv2.cvtColor(part, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)

    @staticmethod
    def _fine(values):
        return np.abs(values - cv2.blur(values, (SMOOTH_PX, SMOOTH_PX)))
