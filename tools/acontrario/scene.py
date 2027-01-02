"""What the scene itself teaches while the detector runs: how every cell usually looks, and how strange its usual noise is.

Two steps a second. A picture waits 5 s; then the cells under tracks that *went through* the picture are left out and the rest
is learned, false blobs too. The blobs of all other tracks are the noise: every new blob gets its rank among the noise of its
own place, and the limit c_f of a contrario follows the median of the noise. Nothing here looks into the future, and what is
learned serves later frames only.
"""
import bisect
import copy
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from tools.acontrario import nfa
from tools.acontrario.learner import Learner, Options

SIGHTS_THROUGH, WAY_THROUGH = 6, 1.5            # a track went through: so many sights, so many times its longer side
LEVELS = (.5, .8, .9, .95)                      # quantiles of the noise that are kept
MARGIN = 1                                      # cells around it that are not learned either


@dataclass(frozen=True)
class SceneOptions:
    gmm: Options = field(default_factory=Options)
    wait_s: float = 5.0                         # what is learned is known this much later
    start_s: float = 5.0                        # the dictionary starts on the pictures of the first seconds ...
    start_pictures: int = 12                    # ... this many of them
    every_s: float = 0.5                        # one learned picture, and one noise sight per track
    history_s: float = 900.0
    place_px: int = 40
    place_least: int = 30                       # a place with fewer noise sights uses those of the whole picture
    limit_least: int = 100                      # fewer noise sights in all: c_f is ``limit_first``
    limit_first: float = 3.0
    limit_range: tuple = (1.5, 6.0)
    side: str = 'now'                           # of a track, by which its way is measured, see ``went_through``
    chance: str = 'product'                     # of the cells' p-values, as in the paper, or its 'tail': how rare such a product is


@dataclass
class Part:
    """The sights in one view: a grid of cells with its own kind of features."""
    begin: np.ndarray                           # the cells of sight i: begin[i]:begin[i + 1]
    cells: np.ndarray
    looks: np.ndarray                           # features of these cells

    def of(self, i):
        part = slice(self.begin[i], self.begin[i + 1])
        return self.cells[part], self.looks[part]


@dataclass
class Batch:
    """Sights of one or more frames between two learned pictures."""
    frame: np.ndarray
    track: np.ndarray
    box: np.ndarray
    parts: tuple                                # one Part per view


@dataclass
class Seen:
    """Per sight: the score, its rank in the noise, the noise itself (its quantiles ``LEVELS``) and how many noise sights there are.
    NaN: no model yet."""
    x: np.ndarray
    rank: np.ndarray
    noise: np.ndarray
    known: np.ndarray


def went_through(boxes, side='now'):
    """Number of the sight at which a track counts as having gone through the picture, or None. ``side``: the way is measured by the
    longer side it has now, or by the ``smaller`` of that and its first one: then who comes nearer counts as much as who leaves."""
    boxes = np.asarray(boxes, float)
    centres = (boxes[:, :2] + boxes[:, 2:]) / 2
    way = np.hypot(*(centres - centres[0]).T)
    longer = (boxes[:, 2:] - boxes[:, :2]).max(1)
    far = np.flatnonzero(way > WAY_THROUGH * (longer if side == 'now' else np.minimum(longer, longer[0])))
    far = far[far >= SIGHTS_THROUGH - 1]
    return int(far[0]) if len(far) else None


class Noise:
    """Scores of the blobs that were not objects, by place."""

    def __init__(self, options):
        self.options = options
        self.entries = deque()                  # (time, place, one (cells, looks) per view, or None)
        self.values = deque()
        self._sorted, self._all, self._quantiles = None, None, None

    def __len__(self):
        return len(self.entries)

    def add(self, when, place, x, look):
        self.entries.append((when, place, look))
        self.values.append(float(x))
        self._sorted = None

    def forget(self, now):
        while self.entries and self.entries[0][0] < now - self.options.history_s:
            self.entries.popleft()
            self.values.popleft()
            self._sorted = None

    def measured_again(self, score):
        """The dictionary has moved: old scores are measured with the new ruler, ``score`` of a list of looks."""
        if self.entries:
            self.values = deque(score([look for _when, _place, look in self.entries]).tolist())
            self._sorted = None

    def _sort(self):
        if self._sorted is None:
            self._sorted, self._all, self._quantiles = {}, sorted(self.values), None
            for (_when, place, _look), x in zip(self.entries, self.values):
                self._sorted.setdefault(place, []).append(x)
            for each in self._sorted.values():
                each.sort()

    def rank(self, place, x):
        """Evenly spread between 0 and 1 for noise, near 1 for what this place has never shown."""
        self._sort()
        mine = self._sorted.get(place, ())
        if len(mine) < self.options.place_least:
            mine = self._all
        below = bisect.bisect_left(mine, x)
        return (1 + below + (bisect.bisect_right(mine, x) - below) / 2) / (len(mine) + 1)

    @property
    def quantiles(self):
        self._sort()
        if self._quantiles is None:
            self._quantiles = np.quantile(self._all, LEVELS) if self._all else np.full(len(LEVELS), np.nan)
        return self._quantiles

    def limit(self, factor):
        return float(limit(self.quantiles[0], len(self), factor, self.options))


def limit(level, known, factor, options=SceneOptions()):
    """c_f of the scene: ``factor`` times the median of the noise, or times another of its quantiles."""
    return np.where(np.asarray(known) >= options.limit_least, np.clip(factor * np.nan_to_num(level), *options.limit_range), options.limit_first)


class Schedule:
    """When a picture is taken to learn from: ``start_pictures`` in the first seconds, then one every ``every_s``."""

    def __init__(self, options):
        self.options, self.begin, self.number = options, None, 0

    def _due(self):
        o = self.options
        early = self.number < o.start_pictures
        return self.begin + (self.number * o.start_s / o.start_pictures if early else o.start_s + (self.number - o.start_pictures) * o.every_s)

    def wants(self, now):
        return self.begin is None or now >= self._due() - 1e-6

    def took(self, now):
        self.begin = now if self.begin is None else self.begin
        self.number += 1

    @classmethod
    def frames(cls, options, fps, begin, end):
        """The frames begin ... end - 1 that are taken."""
        plan, out = cls(options), []
        for index in range(begin, end):
            if plan.wants(index / fps):
                plan.took(index / fps)
                out.append(index)
        return out


class _Track:
    __slots__ = ('frames', 'boxes', 'through', 'noted')

    def __init__(self):
        self.frames, self.boxes, self.through, self.noted = [], [], False, -np.inf


class Scene:
    """``grids``: rows and columns of every view; ``cells``: width and height of their cells in pixels, whole ones if not given."""

    def __init__(self, grids, size, fps, options=SceneOptions(), cells=None):
        self.grids, self.size, self.fps, self.options = grids, size, fps, options
        self.cells = cells or [(np.ceil(size[0] / cols), np.ceil(size[1] / rows)) for rows, cols in grids]
        self.learners, self.noise = None, Noise(options)
        self.tracks = {}
        self._pictures = deque()                # (time, features) not learned yet
        self._blobs = deque()                   # (time, track, place, looks) not known yet
        self._plan = Schedule(options)
        self._learned_at = None

    # -- pictures

    def wants(self, now):
        """Is this the time of the next picture to learn from?"""
        return self._plan.wants(now)

    def picture(self, now, features):
        """A picture to learn from, its features in every view, later; what has waited long enough is learned now."""
        self._plan.took(now)
        self._pictures.append((now, [np.asarray(view) for view in features]))
        if self.learners is None:
            if now - self._plan.begin >= self.options.start_s - 1e-6:
                self._start(now)
        else:
            self._learn(now)
        self._note_noise(now)

    def _start(self, now):
        kept = [item for item in self._pictures if item[0] < self._plan.begin + self.options.start_s - 1e-6]
        self.learners = [Learner(*grid, self.options.gmm) for grid in self.grids]
        for view, each in enumerate(self.learners):
            each.start([features[view] for _when, features in kept], [self._left_out(when, view) for when, _features in kept])
        self._learned_at = kept[-1][0]
        while self._pictures and self._pictures[0][0] <= self._learned_at:
            self._pictures.popleft()

    def _learn(self, now):
        moved = False
        while self._pictures and self._pictures[0][0] <= now - self.options.wait_s + 1e-6:
            when, features = self._pictures.popleft()
            for view, each in enumerate(self.learners):
                moved |= each.learn(features[view], when - self._learned_at, self._left_out(when, view))
            self._learned_at = when
        if moved:
            self.noise.measured_again(self._scores)

    def _scores(self, looks):
        """One score per blob out of all views: NFA is the geometric mean of theirs, each counted in its own cells."""
        evidence = tests = 0
        for view, (each, grid) in enumerate(zip(self.learners, self.grids)):
            sizes = np.array([len(look[view][0]) for look in looks])
            logp = each.log_pvalue(np.concatenate([look[view][1] for look in looks]), np.concatenate([look[view][0] for look in looks]))
            mine = -np.add.reduceat(logp, np.r_[0, np.cumsum(sizes)[:-1]])
            evidence = evidence + (nfa.tail(mine, sizes) if self.options.chance == 'tail' else mine)
            tests = tests + nfa.log_tests(sizes, *grid)
        return evidence / tests

    def _left_out(self, when, view):
        """The cells under everything that is known by now to have gone through the picture, at the time ``when``."""
        mask, frame = np.zeros(self.grids[view], bool), when * self.fps
        wide, high = self.cells[view]
        for track in self.tracks.values():
            if track.through and track.frames[0] - .5 <= frame <= track.frames[-1] + .5:
                at = np.searchsorted(track.frames, frame)
                near = np.array(track.boxes[max(0, at - 1):at + 1], float)
                x1, y1, x2, y2 = np.r_[near[:, :2].min(0), near[:, 2:].max(0)] / (wide, high, wide, high)
                mask[max(0, int(y1) - MARGIN):int(np.ceil(y2)) + MARGIN, max(0, int(x1) - MARGIN):int(np.ceil(x2)) + MARGIN] = True
        return mask

    # -- blobs

    def see(self, now, batch):
        """Scores of these sights by what is known so far; the blobs themselves are kept to become noise later."""
        count = len(batch.track)
        out = Seen(np.full(count, np.nan), np.full(count, np.nan), np.full((count, len(LEVELS)), np.nan), np.full(count, len(self.noise)))
        places = [self._place(box) for box in batch.box]
        looks = [[part.of(i) for part in batch.parts] for i in range(count)]
        for i in range(count):
            track = self.tracks.setdefault(int(batch.track[i]), _Track())
            track.frames.append(int(batch.frame[i]))
            track.boxes.append(tuple(batch.box[i]))
            track.through = track.through or _through(track, self.options.side)
            when = batch.frame[i] / self.fps
            if when - track.noted >= self.options.every_s - 1e-6:
                self._blobs.append((when, int(batch.track[i]), places[i], looks[i]))
                track.noted = when
        if self.learners is not None and count:
            out.x = self._scores(looks)
            if len(self.noise):
                out.rank = np.array([self.noise.rank(place, x) for place, x in zip(places, out.x)])
                out.noise[:] = self.noise.quantiles
        return out

    def _place(self, box):
        return int((box[1] + box[3]) / 2 // self.options.place_px), int((box[0] + box[2]) / 2 // self.options.place_px)

    def _note_noise(self, now):
        ready = []
        while self._blobs and self._blobs[0][0] <= now - self.options.wait_s + 1e-6:
            when, number, place, looks = self._blobs.popleft()
            if not self.tracks[number].through:
                ready.append((when, place, looks))
        if ready and self.learners is not None:
            for (when, place, looks), x in zip(ready, self._scores([looks for _when, _place, looks in ready])):
                self.noise.add(when, place, x, looks)
        self.noise.forget(now)
        old = (now - self.options.wait_s - 2 * self.options.start_s) * self.fps
        for number in [number for number, track in self.tracks.items() if track.frames[-1] < old]:
            del self.tracks[number]

    def frozen(self):
        """What is known now, for an exam: it scores, and learns nothing any more."""
        out = copy.copy(self)
        out.learners = self.learners and [each.frozen() for each in self.learners]
        out.noise = copy.copy(self.noise)
        out.noise.entries, out.noise.values = deque(self.noise.entries), deque(self.noise.values)
        out.tracks, out._pictures, out._blobs = {}, deque(), deque()
        return out


def _through(track, side):
    """``went_through`` for the newest sight only."""
    if len(track.boxes) < SIGHTS_THROUGH:
        return False
    first, last = track.boxes[0], track.boxes[-1]
    way = np.hypot((last[0] + last[2] - first[0] - first[2]) / 2, (last[1] + last[3] - first[1] - first[3]) / 2)
    longer = [max(box[2] - box[0], box[3] - box[1]) for box in (last, first)]
    return bool(way > WAY_THROUGH * (longer[0] if side == 'now' else min(longer)))
