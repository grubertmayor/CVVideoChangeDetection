"""Objects the operator was told about, kept through everything that interrupts their raw track (S13 T5).

A raw track (Simple or OC-SORT) ends when its blob is gone for a few frames: behind a pole, in a link pause, after an
exposure change, when the body splits in two. The object is still there. This module keeps every confirmed object for
``memory_s`` seconds of analysed time: last box, speed, size. A blob that appears near its last or predicted place with a
similar size gets the same id and its box at once, without a new proof and without a second alarm.

The rules, in the order they are applied to one frame:

1. A raw track that belongs to an object moves its box. If the raw tracker jumped to a blob that cannot be the object (too
   far; after a gap also another size), the two are separated and that blob has to prove itself.
2. A lost object takes the nearest free blob within ``REACH_BODIES`` body lengths, size ratio at most ``SIZE_RATIO``. The
   blob must be new since the loss, or have been a part of the object, or fill its place at nearly its size, or have
   swallowed it (legs that grew to the whole body): a leaf that was there all the time is not it.
3. The taken blob is still checked as any other. When it proves its own motion and that motion does not fit the object
   (it runs back against the object's way), it is another object: new id, own alarm.
4. A taken blob that stays where it is for ``STILL_S`` seconds without a proof is uncovered background or noise: the
   object ends, and that blob needs its own proof.
5. A confirmed track that overlaps a visible object and moves with it is a part of it (legs and body, a car and its
   shadow): no second box, no second id. The object's box covers both.
"""

import math

from motion_confirmer import body_size, center

DEFAULT_MEMORY_S = 3.0
REACH_BODIES = 1.0
SIZE_RATIO = 3.0
SAME_RATIO = 1.6                      # a blob of this size ratio in the object's place is the object
SHRINK_PER_S = 0.8                    # the remembered whole size: half of the object may be hidden
STILL_S = 2.5
STILL_BODIES = 0.35
GAP_S = 0.3                           # a shorter time without a box is not worth a word
BLIND_LIMIT_S = 12.0                  # real time without a box: a prediction over a longer way means nothing
AGAINST = -0.35                       # cosine between the old and the new way
MOVING_BODIES_S = 0.25                # slower than this has no direction to compare


def _ratio(first, second):
    a, b = max(body_size(first), 1.0), max(body_size(second), 1.0)
    return max(a, b) / min(a, b)


def _distance(first, second):
    a, b = center(first), center(second)
    return math.hypot(a[0] - b[0], a[1] - b[1])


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
        self._now = None
        self.confirmed_tracks, self.observed_tracks = {}, {}
        self.active_ids, self.alert_details, self.lost, self.returned = [], [], {}, []

    def forget_tracks(self):
        """The raw tracker starts over (its ids too); the objects stay and are looked for."""
        self._owner, self._parts, self._since, self._numbers = {}, {}, {}, {}
        for item in self.objects.values():
            item.update(raw=None, refused=set())

    # -- one frame

    def update(self, states, now, fps, frame=0):
        """``states``: the raw tracks (id, box, times, boxes, velocity, confirmed, coasting)."""
        elapsed = 0.0 if self._now is None else max(0.0, now - self._now)
        self._now = now
        # seconds in which nothing was analysed (a link pause, a warm-up) do not age an object
        aged = min(elapsed, 2.0 / max(fps, 1e-6))
        self.alert_details, self.returned = [], []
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
        for table in (self._owner, self._parts, self._since, self._numbers):
            for raw in [r for r in table if r not in states]:
                del table[raw]

    def _fits(self, item, box, now, any_size=False):
        """Distance in reach units when ``box`` can be the object, else None."""
        if not any_size and _ratio(item['full'], box) > SIZE_RATIO:
            return None
        gap = max(0.0, now - item['seen'])
        reach = REACH_BODIES * max(body_size(item['full']), body_size(box), 8.0)
        speed = math.hypot(*item['velocity'])
        ahead = _moved(item['full'], item['velocity'], gap)
        distance = min(_distance(item['full'], box), _distance(ahead, box))
        # the longer nobody looked, the less certain the place
        score = distance / (reach + 0.35 * speed * min(gap, 4.0))
        return score if score <= 1.0 else None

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
                old = state['times'][0] < item['seen'] - 1e-6 and self._since.get(raw, -1.0) < item['seen']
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
        since = self._since.get(raw)
        if since is None:
            return dict(state.get('metrics') or {}) if state['confirmed'] else None
        kept = [(t, b) for t, b in zip(state['times'], state['boxes']) if t >= since]
        metrics = self.confirmer.metrics([b for _, b in kept], [t for t, _ in kept])
        return metrics if metrics['confirmed'] else None

    def _judge(self, raw, state, now, frame):
        item = self.objects.get(self._owner.get(raw))
        if item is not None and item['taken'] is None:
            self._note(item, raw, state, frame, 'same object')
            return
        proof = self._proof(raw, state)
        if item is not None:
            if proof is not None:
                if self._other_way(item, state):
                    self._give_back(item, raw, now)
                    self._new(raw, state, now, frame, proof)
                    return
                item['taken'] = None
            elif now - item['taken'] >= STILL_S:
                body = max(body_size(item['full']), 1.0)
                if _distance(item['taken_box'], state['box']) < STILL_BODIES * body:
                    self._give_back(item, raw, now)          # rule 4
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
        old, new = item['before'][0], state['velocity']
        body = max(body_size(item['full']), 1.0)
        a, b = math.hypot(*old), math.hypot(*new)
        if min(a, b) < MOVING_BODIES_S * body:
            return False
        return (old[0] * new[0] + old[1] * new[1]) / (a * b) < AGAINST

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
            if item['aged'] > self.memory_s or now - item['seen'] > BLIND_LIMIT_S:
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
