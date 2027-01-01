"""Objects the operator was told about, kept through everything that interrupts their raw track (S13 T5).

A raw track (Simple or OC-SORT) ends when its blob is gone for a few frames: behind a pole, in a link pause, after an
exposure change, when the body splits in two. The object is still there. This module keeps every confirmed object for
``memory_s`` seconds of analysed time: last box, speed, size. A blob that appears near its last or predicted place with a
similar size gets the same id and its box at once, without a new proof and without a second alarm.

The rules, in the order they are applied to one frame:

1. A raw track that belongs to an object moves its box. If the raw tracker jumped to a blob that cannot be the object (too
   far; after a gap also another size), the two are separated and that blob has to prove itself.
2. A lost object takes the nearest free blob where its own way leads, within ``REACH_BODIES`` body lengths and a part of
   that way, size ratio at most ``SIZE_RATIO`` (``LONG_SIZE_RATIO`` after a longer gap). The blob must be new since the
   loss, or have been a part of the object, or fill its place at nearly its size, or have swallowed it (legs that grew to
   the whole body): a leaf that was there all the time is not it. An object whose way leads out of the picture has ended.
3. The taken blob is still checked as any other. When it proves its own motion and its speed differs from the object's (the
   next car, a person in the place of a false alarm), or its way walked back does not meet the object where that was lost
   (somebody who follows on the same path), it is another object: new id, own alarm. In doubt it is another one:
   a second alarm is better than none.
4. A taken blob that stays where it is for ``STILL_S`` seconds without a proof is uncovered background or noise: the
   object ends, and that blob needs its own proof.
5. A confirmed track that overlaps a visible object and moves with it is a part of it (legs and body, a car and its
   shadow): no second box, no second id. The object's box covers both.
6. With the second look (S21) a proof of motion does not outlive what has earned it. A raw track that hops to another
   place, not on its own way, is not believed for ``HOP_S`` unless it proves itself from there (a leaf or a wave is gone by
   then); one that is left where the picture stands still has to prove itself by what it does now. A large new object, or
   one that came in through the edge, may stand still: its proof is spent by a hop only.
"""

import math

from motion_confirmer import body_size, center, velocity
from second_look import INSTANT

DEFAULT_MEMORY_S = 3.0
REACH_BODIES = 0.5
SIZE_RATIO = 3.0
SAME_RATIO = 1.6                      # a blob of this size ratio in the object's place is the object
SHRINK_PER_S = 0.8                    # the remembered whole size: half of the object may be hidden
OLD_PROOF_S = 0.2                     # a younger proof belongs to what is seen now
HOP_S = 0.4
STILL_S = 2.5
STILL_BODIES = 0.35
GAP_S = 0.3                           # a shorter time without a box is not worth a word
BLIND_LIMIT_S = 12.0                  # real time without a box: a prediction over a longer way means nothing
LONG_GAP_S = 0.5                      # after a longer gap the size has to agree better
LONG_SIZE_RATIO = 2.0
OTHER_WAY = 0.4                       # another object: the speeds differ by this share of the faster one ...
OTHER_WAY_BODIES_S = 0.3              # ... and by this many bodies per second
OTHER_START_BODIES = 0.5              # ... or, walked back to the moment of the loss, it was this far from the object then


def _ratio(first, second):
    a, b = max(body_size(first), 1.0), max(body_size(second), 1.0)
    return max(a, b) / min(a, b)


def _distance(first, second):
    a, b = center(first), center(second)
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _apart(first, second):
    return first[2] < second[0] or second[2] < first[0] or first[3] < second[1] or second[3] < first[1]


def _moved(box, speed, seconds):
    dx, dy = speed[0] * seconds, speed[1] * seconds
    return box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy


def _whole(full, box, speed, seconds):
    """Where the whole object is when ``box`` is what can be seen of it: at least the box, each side shrinking slowly from
    the last whole size, as near to the predicted place as the visible part allows."""
    ahead, keep, sides = _moved(full, speed, seconds), SHRINK_PER_S ** max(0.0, min(seconds, 1.0)), []
    for low, high in ((0, 2), (1, 3)):
        size = max(box[high] - box[low], (full[high] - full[low]) * keep)
        start = (ahead[low] + ahead[high] - size) / 2.0
        start = min(max(start, box[high] - size), box[low])
        sides.append((start, start + size))
    return sides[0][0], sides[1][0], sides[0][1], sides[1][1]


def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _overlap(inner, outer):
    """Share of ``inner`` inside ``outer``."""
    w = min(inner[2], outer[2]) - max(inner[0], outer[0])
    h = min(inner[3], outer[3]) - max(inner[1], outer[1])
    area = max(1e-6, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return max(0.0, w) * max(0.0, h) / area


class ObjectMemory:
    def __init__(self, confirmer, memory_s=DEFAULT_MEMORY_S):
        self.confirmer = confirmer
        self.memory_s = float(memory_s)
        self._next_id = 1
        self.reset()

    def reset(self):
        """Another scene or another camera: nothing is remembered. Ids go on."""
        self.objects = {}
        self._owner = {}              # raw id -> object id
        self._parts = {}              # raw id -> object id, raw tracks that are a piece of a visible object
        self._since = {}              # raw id -> only observations from this time count as its own proof
        self._numbers = {}            # raw id -> the id it gets if it is confirmed (event pictures look back by it)
        self._proved, self._hops = {}, {}      # raw id -> when its proof was seen first, when it hopped after that (rule 6)
        self._now = None
        self.confirmed_tracks, self.observed_tracks = {}, {}
        self.active_ids, self.alert_details, self.lost, self.returned, self.ended = [], [], {}, [], []

    def forget_tracks(self):
        """The raw tracker starts over (its ids too); the objects stay and are looked for."""
        self._owner, self._parts, self._since, self._numbers, self._proved, self._hops = {}, {}, {}, {}, {}, {}
        for item in self.objects.values():
            item.update(raw=None, refused=set())

    # -- one frame

    def update(self, states, now, fps, frame=0):
        """``states``: the raw tracks (id, box, times, boxes, velocity, confirmed, coasting)."""
        elapsed = 0.0 if self._now is None else max(0.0, now - self._now)
        self._now = now
        # seconds in which nothing was analysed (a link pause, a warm-up) do not age an object
        aged = min(elapsed, 2.0 / max(fps, 1e-6))
        self.alert_details, self.returned, self.ended = [], [], []
        # before anything is matched: after a long outage a blob in the old place is not the old object
        for number in [n for n, item in self.objects.items() if now - item['seen'] > BLIND_LIMIT_S]:
            del self.objects[number]
        states = {int(s['id']): s for s in states}
        seen = {i: s for i, s in states.items() if not s['coasting'] and s['box'] is not None}
        self._forget_ended_tracks(states)
        for item in self.objects.values():
            item['shown'] = None
        for raw, state in seen.items():
            self._follow(raw, state, now, fps)
        self._take_blobs(seen, now, fps)
        for raw, state in seen.items():
            self._judge(raw, state, now, frame)
        self._close(states, seen, now, aged)
        return self.confirmed_tracks

    def _forget_ended_tracks(self, states):
        for table in (self._owner, self._parts, self._since, self._numbers, self._proved, self._hops):
            for raw in [r for r in table if r not in states]:
                del table[raw]

    def _fits(self, item, box, now, any_size=False):
        """Distance in reach units when ``box`` can be the object, else None."""
        if not any_size and _ratio(item['full'], box) > SIZE_RATIO:
            return None
        gap = max(0.0, now - item['seen'])
        if gap > LONG_GAP_S and not any_size and _ratio(item['full'], box) > LONG_SIZE_RATIO:
            return None
        reach = REACH_BODIES * max(body_size(item['full']), body_size(box), 8.0)
        # Only where its own way leads: what comes out where a fast object was lost is the next one behind it. The longer
        # nobody looked, the less certain the place; a slow object may also still be where it was.
        score = _distance(_moved(item['full'], item['velocity'], gap), box) / (
            reach + 0.35 * math.hypot(*item['velocity']) * min(gap, 4.0))
        return score if score <= 1.0 else None

    def _left(self, item, now):
        """The way of a lost object leads out of the picture."""
        size = self.confirmer.frame_size
        if size is None:
            return False
        x, y = center(_moved(item['full'], item['velocity'], now - item['seen']))
        return not (0 <= x <= size[0] and 0 <= y <= size[1])

    def _follow(self, raw, state, now, fps):
        item = self.objects.get(self._owner.get(raw))
        if item is None:
            return
        gap = now - item['seen']
        if self._fits(item, state['box'], now, any_size=gap <= 2.5 / max(fps, 1e-6)) is None:
            del self._owner[raw]                             # rule 1: the raw tracker jumped to something else
            self._since[raw] = now
            self._numbers.pop(raw, None)
            return
        self._show(item, raw, state, now, fps)

    def _show(self, item, raw, state, now, fps):
        box = tuple(float(v) for v in state['box'])
        if now - item['seen'] > max(GAP_S, 2.5 / max(fps, 1e-6)):
            self.returned.append((item['id'], now - item['seen'], dict(item['why'])))
        item['full'] = _whole(item['full'], box, item['velocity'], now - item['seen'])
        item.update(raw=raw, box=box, shown=box, seen=now, aged=0.0, why={})
        times = [t for t in state['times'] if t >= self._since.get(raw, -math.inf)]
        if len(times) >= 4:
            item['velocity'] = tuple(state['velocity'])

    # -- rule 2

    def _take_blobs(self, seen, now, fps):
        free = {raw: s for raw, s in seen.items() if self.objects.get(self._owner.get(raw)) is None}
        pairs = []
        for item in self.objects.values():
            if item['shown'] is not None:
                continue
            for raw, state in free.items():
                old = state.get('born', state['times'][0]) < item['seen'] - 1e-6 and self._since.get(raw, -1.0) < item['seen']
                if old and self._parts.get(raw) != item['id']:
                    place = _moved(item['full'], item['velocity'], min(now - item['seen'], 0.5))
                    fills = _overlap(state['box'], place) >= 0.6 and _ratio(place, state['box']) <= SAME_RATIO
                    if not fills and not self._swallowed(item, state):
                        continue
                if raw in item['refused']:
                    continue
                score = self._fits(item, state['box'], now)
                if score is not None:
                    pairs.append((score, item['id'], raw))
        for _score, number, raw in sorted(pairs):
            item = self.objects[number]
            if item['shown'] is not None or self.objects.get(self._owner.get(raw)) is not None:
                continue
            before = (item['velocity'], item['seen'], item['box'], item['full'])
            self._owner[raw] = number
            self._parts.pop(raw, None)
            self._show(item, raw, free[raw], now, fps)
            item.update(taken=now, taken_box=item['box'], before=before)

    @staticmethod
    def _swallowed(item, state):
        """The blob covers the object's last box now and did not while the object was still seen."""
        if _overlap(item['box'], state['box']) < 0.6:
            return False
        then = [box for t, box in zip(state['times'], state['boxes']) if t <= item['seen'] + 1e-6]
        return bool(then) and _overlap(item['box'], then[-1]) < 0.3

    # -- rules 3 and 5, new objects

    def _proof(self, raw, state):
        """The raw track's own proof, or None. One that was separated proves itself from there on."""
        if raw in self._since:
            metrics = self._since_reset(raw, state)
        elif not state['confirmed']:
            return None
        elif self._spent(raw, state):
            hop = self._hops.get(raw, -math.inf)
            times, boxes = self._after(hop if self._now - hop < HOP_S else -math.inf, state)
            metrics = self.confirmer.prove_again(boxes, times, ('again', raw))
        else:
            metrics = dict(state.get('metrics') or {}, confirmed=True)
        return metrics if metrics['confirmed'] else None

    def _spent(self, raw, state):
        """Rule 6: what has earned the proof is gone."""
        look = self.confirmer.second_look
        if look is None or self._now - self._proved.setdefault(raw, self._now) <= OLD_PROOF_S:
            return False
        if self._hopped(raw, state):
            self._hops[raw] = self._now
        if self._now - self._hops.get(raw, -math.inf) < HOP_S:
            return True
        return (state.get('metrics') or {}).get('reason') not in INSTANT and look.nothing_changes(state['box'])

    def _hopped(self, raw, state):
        """The last step is neither short nor on the way the track has gone since its last hop: a thin runner, or anybody after
        a pause of the link, leaves no two boxes that touch."""
        times, boxes = self._after(self._hops.get(raw, -math.inf), state)
        if len(boxes) < 3 or not _apart(boxes[-2], boxes[-1]):   # two boxes show no way yet
            return False
        ahead = _moved(boxes[-2][:4], velocity(times[:-1], boxes[:-1]), times[-1] - times[-2])
        return _apart(ahead, boxes[-1])

    def _moves(self, raw, state):
        """The proof that a track confirmed by its size or at the edge really goes somewhere: the tracker does not judge it again."""
        metrics = self._since_reset(raw, state)
        return metrics if metrics['confirmed'] and metrics['reason'] == 'motion' else None

    def _since_reset(self, raw, state):
        times, boxes = self._after(self._since.get(raw, -math.inf), state)
        return self.confirmer.metrics(boxes, times)

    @staticmethod
    def _after(since, state):
        kept = [(t, b) for t, b in zip(state['times'], state['boxes']) if t >= since]
        return [t for t, _ in kept], [b for _, b in kept]

    def _judge(self, raw, state, now, frame):
        item = self.objects.get(self._owner.get(raw))
        if item is not None and item['taken'] is None:
            self._note(item, raw, state, frame, 'same object')
            return
        proof = self._proof(raw, state)
        if item is not None:
            large = proof if proof is not None and proof.get('reason') in ('large', 'entered') else None
            if large is not None:
                proof = self._moves(raw, state)              # its size or its coming in says nothing about its way
            if proof is not None:
                if self._other_way(item, state):
                    self._give_back(item, raw, now)
                    self._new(raw, state, now, frame, proof)
                    return
                item['taken'] = None
            elif now - item['taken'] >= STILL_S:
                body = max(body_size(item['full']), 1.0)
                if _distance(item['taken_box'], state['box']) < STILL_BODIES * body:
                    came_later = state.get('born', state['times'][0]) > item['before'][1]
                    self._give_back(item, raw, now)          # rule 4
                    if large is not None and came_later:     # not the lost object, large and new: in doubt an alert (S14 H)
                        item['aged'] = math.inf
                        self._new(raw, state, now, frame, large)
                        return
                    self._since[raw] = now                   # it is not new any more: only its motion counts
                    item['aged'] = math.inf
                    return
                item.update(taken=now, taken_box=item['box'])
            self._note(item, raw, state, frame, 'same object')
            return
        owner = self._piece_of(raw, state)
        if owner is not None:
            self._parts[raw] = owner
            return
        self._parts.pop(raw, None)
        if proof is not None:
            self._new(raw, state, now, frame, proof)
        else:
            self._detail(None, raw, state, frame, 'candidate', False, False, {})

    def _other_way(self, item, state):
        old, seen, _box, full = item['before']
        new, body = state['velocity'], max(body_size(item['full']), 1.0)
        first = state['times'][0]
        if first > seen and _distance(_moved(state['boxes'][0], new, seen - first), full) > OTHER_START_BODIES * body:
            return True
        apart = math.hypot(old[0] - new[0], old[1] - new[1])
        return apart > max(OTHER_WAY * max(math.hypot(*old), math.hypot(*new)), OTHER_WAY_BODIES_S * body)

    def _give_back(self, item, raw, now):
        """The blob was not the object: it is lost again, from where it was before."""
        velocity, seen, box, full = item['before']
        item.update(raw=None, shown=None, box=box, full=full, velocity=velocity, seen=seen, taken=None)
        item['aged'] = now - seen
        item['refused'].add(raw)
        self._owner.pop(raw, None)
        self._numbers.pop(raw, None)

    def _piece_of(self, raw, state):
        for item in self.objects.values():
            if item['shown'] is None or item['raw'] == raw:
                continue
            body = max(body_size(item['full']), 1.0)
            pad = 0.15 * body
            around = item['full']
            around = (around[0] - pad, around[1] - pad, around[2] + pad, around[3] + pad)
            if _overlap(state['box'], around) < 0.6:
                continue
            speed = state['velocity']
            apart = math.hypot(speed[0] - item['velocity'][0], speed[1] - item['velocity'][1])
            if apart <= 0.5 * math.hypot(*item['velocity']) + 0.6 * body:
                return item['id']
        return None

    def _number(self, raw):
        if raw not in self._numbers:
            self._numbers[raw] = self._next_id
            self._next_id += 1
        return self._numbers[raw]

    def _new(self, raw, state, now, frame, metrics):
        number = self._number(raw)
        box = tuple(float(v) for v in state['box'])
        item = self.objects[number] = {
            'id': number, 'raw': raw, 'box': box, 'full': box, 'shown': box, 'velocity': tuple(state['velocity']),
            'seen': now, 'aged': 0.0, 'why': {}, 'taken': None, 'taken_box': None, 'before': None,
            'refused': set()}
        self._owner[raw] = number
        self._detail(item, raw, state, frame, 'new object', True, True, metrics)

    def _note(self, item, raw, state, frame, reason):
        self._detail(item, raw, state, frame, reason, True, False, {})

    def _detail(self, item, raw, state, frame, reason, confirmed, new, metrics):
        body = float(metrics.get('body', 0.0))
        speed = float(metrics.get('speed', 0.0))
        self.alert_details.append({
            'frame': frame, 'id': item['id'] if item else self._number(raw), 'raw_id': raw,
            'box': item['box'] if item else tuple(state['box']), 'reason': reason, 'confirmed': confirmed, 'new': new,
            'active_ids': [], 'metrics': {
                't_stat': float(metrics.get('t_stat', 0.0)), 'net_body': float(metrics.get('net_body', 0.0)),
                'straightness': float(metrics.get('straightness', 0.0)), 'max_step': float(metrics.get('max_step', 0.0)),
                'speed': speed, 'body': body, 'speed_body_s': speed / body if body > 0 else 0.0,
                'conditions': dict(metrics.get('conditions') or {}), 'reason': metrics.get('reason', ''),
                'window': float(metrics.get('window', 0.0)), 'points': int(metrics.get('points', 0))}})

    # -- the end of a frame

    def _close(self, states, seen, now, aged):
        pieces = {}
        for raw, number in self._parts.items():
            if raw in seen:
                pieces.setdefault(number, []).append(tuple(seen[raw]['box']))
        self.confirmed_tracks, self.lost = {}, {}
        for number, item in list(self.objects.items()):
            if item['shown'] is not None:
                self.confirmed_tracks[number] = _union([item['shown']] + pieces.get(number, []))
                continue
            item['aged'] += aged
            left = self._left(item, now)
            if item['aged'] > self.memory_s or left:
                if item['why'] and not left:
                    self.ended.append((number, now - item['seen'], dict(item['why'])))
                del self.objects[number]
                continue
            self.lost[number] = _moved(item['full'], item['velocity'], now - item['seen'])
        self.observed_tracks = dict(self.confirmed_tracks)
        for raw, state in seen.items():
            if raw not in self._owner and raw not in self._parts:
                self.observed_tracks[self._number(raw)] = tuple(state['box'])
        # the banner names an object while its raw track lives, not for the whole memory
        self.active_ids = sorted(n for n, i in self.objects.items() if i['shown'] is not None or i['raw'] in states)
        for detail in self.alert_details:
            detail['active_ids'] = list(self.active_ids)

    def why_lost(self, number, reason, seconds):
        """The processor's finding for one frame of a lost object (S13 T7)."""
        item = self.objects.get(number)
        if item is not None:
            item['why'][reason] = item['why'].get(reason, 0.0) + seconds
