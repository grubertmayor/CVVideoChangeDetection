"""Clean boxes (S15 D1): what is not an object leaves the mask before the blobs are built.

A background model marks more than the object: places that look like the empty scene again, soft shade around a person, the
shadow of a hand on a glossy table, the place where somebody stood while the scene was learned. Every such part widens the
box of the object beside it or gets a box of its own. Four steps, all against the picture of the empty scene
(``ShadowFilter.background``):

1. same       the place looks as the empty scene does: no foreground. Needs no texture, cuts trails.
2. soft       shade, glow or a reflection beside an object that changes slowly, all channels one way: cut away where it
              fades into the surroundings without an edge. The inside of a hand or a white shirt has edges all round.
3. lit        a whole part whose brightness ratio changes slowly and that has no sharp outline is only lit differently.
              «Sharp» is measured against the depth of the shade: a faint car in the snow has a faint but sharp outline.
              In a dark scene a brighter part stays: it is the light of headlights or a torch, which runs before the
              object. By day it is a place that a shadow has left.
4. uncovered  the outline of the part is in the picture of the scene but not in the frame: an object stood there when the
              scene was learned. Dropped, and the place is learned at once. Only a part that stands still: the blurred
              outline of a fast hand is weaker than the texture it covers. An outline that is hard to see now (a door
              behind it) needs half a second. Where the frame differs from the scene around the part as well, the part is a
              piece of something larger, and that is judged as a whole: a hand as gray as the wall that covers a window
              reaches the mask in pieces, and so does a coat that was as gray as the wall.

In doubt it is an object: the limits are strict on purpose, looser ones lost hands before a plain wall (43 of 56).
"""

import functools
import math

import cv2
import numpy as np

DEFAULTS = {'clean_mask_enabled': True, 'clean_same_level': 9.0, 'clean_soft_pct': 50.0, 'clean_edge_limit': 0.07,
            'clean_spread_limit': 0.22, 'clean_uncovered_ratio': 1.6}
STEPS = ('same', 'soft', 'lit', 'uncovered')
MARGIN = 9                                       # px around the foreground that the filters look at
MIN_PART_PX = 40                                 # a smaller part says nothing about its outline
ONE_WAY, SAME_LEVELS = 0.03, 3.0                 # log ratio, gray levels: a channel this near to 0 has not changed
SOFT_STEP, SOFT_COLOUR, SOFT_OPEN = 0.03, 0.10, 0.3      # shade beside an object: slope, colour, share of its border that fades
OUTLINE_SHARE = 0.85                             # the outline must be smoother still than the inside
SHARP, NO_SLOPE = 0.16, 0.015                    # slope of the outline / depth of the shade: shadows <= 0.12, faint cars 0.2
LIT_COLOUR = 0.35                                # log ratio, highest - lowest channel: shadows <= 0.18, headlights 0.9
DARK_SCENE = 85.0                                # mean gray level: night streets 71-81, the darkest day clip 101
FACTORS = (0.42, 2.3)                            # brightness now / before that light can explain
UNCOVERED_LEVELS = 1.5                           # how much weaker the outline is now, gray levels per px
SURE_S, STILL_S, STILL_OVERLAP = 0.15, 0.5, 0.85  # how long a part stands still: clear outline, doubtful outline
OLD_OUTLINE, OUTLINE_REACH = 0.35, 3.0           # share of the outline seen only in the scene; px to both sides of it
OLD_LEVELS = 10.0
AROUND_SHADE = 0.2                               # log ratio of the shade beside a place that somebody left
SAMPLES = 1500                                   # a percentile does not need every pixel

_LOGARITHM = np.log(np.arange(256, dtype=np.float32) + 4.0)              # of a gray level; + 4: noise in the dark is no change
_SQUARE = {size: np.ones((size, size), np.uint8) for size in (3, 5, 9, 11)}


def _slope(picture):
    return cv2.magnitude(cv2.Sobel(picture, cv2.CV_32F, 1, 0, scale=0.125), cv2.Sobel(picture, cv2.CV_32F, 0, 1, scale=0.125))


def _some(values):
    return values[::1 + len(values) // SAMPLES]


def _percentile(values, percent):
    """``np.percentile`` of a short row, without the 0.1 ms that it spends on every call: a night street asks 60 times."""
    place = (len(values) - 1) * percent / 100.0
    low = int(place)
    high = min(low + 1, len(values) - 1)
    ordered = np.partition(values, (low, high))
    return float(ordered[low]) + (place - low) * (float(ordered[high]) - float(ordered[low]))


def _present(labels, count, mask):
    """Which of the parts 1 .. ``count`` - 1 still have a pixel in ``mask``."""
    return cv2.calcHist([labels], [0], mask, [count], [0, count])[1:, 0] > 0


def _share(answers):
    return np.count_nonzero(answers) / len(answers)


def _spread(values):
    values = values - values.mean()
    return math.sqrt(float(np.dot(values, values)) / len(values))


def _below(picture, limit):
    return cv2.compare(picture, limit, cv2.CMP_LT)


def _sharp(light):
    """From this slope on the outline of a place is sharp for the depth of its shade."""
    return max(NO_SLOPE, SHARP * abs(_percentile(_some(light), 50)))


def _overlaps(boxes, others):
    """Overlap (intersection / union) of every row of ``boxes`` with every row of ``others``."""
    boxes = boxes[:, None]
    size = np.minimum(others[:, 2:], boxes[..., 2:]) - np.maximum(others[:, :2], boxes[..., :2])
    both = np.maximum(size, 0).prod(axis=2)
    return both / ((others[:, 2:] - others[:, :2]).prod(axis=1) + (boxes[..., 2:] - boxes[..., :2]).prod(axis=2) - both)


class _Compared:
    """The pictures of one region: difference, brightness ratio and its slope, channels that go one way."""

    def __init__(self, frame, scene):
        exact = frame.astype(np.float32)
        self.now, self.was = (cv2.GaussianBlur(each, (5, 5), 0) for each in (frame, cv2.convertScaleAbs(scene)))
        channels = cv2.split(cv2.absdiff(self.now, self.was))
        self.difference = cv2.max(cv2.max(channels[0], channels[1]), channels[2])
        self.gray_now, self.gray_was = (cv2.GaussianBlur(cv2.cvtColor(each, cv2.COLOR_BGR2GRAY), (5, 5), 0)
                                        for each in (exact, scene))
        self.light = cv2.log(cv2.divide(cv2.add(self.gray_now, 4.0), cv2.add(self.gray_was, 4.0)))
        self.gray_change = cv2.subtract(self.gray_now, self.gray_was)
        self.step = _slope(self.light)
        self.smooth = cv2.blur(self.step, (7, 7))
        self._colours()
        self._differs = self._edges = self._exact = None

    def _colours(self):
        """``one_way`` and ``colour``, found at half the size: colour has no fine detail anyway."""
        height, width = self.now.shape[:2]
        half = max(1, width // 2), max(1, height // 2)
        now, was = (cv2.resize(each, half, interpolation=cv2.INTER_AREA) for each in (self.now, self.was))
        ratio = cv2.split(cv2.subtract(*(cv2.LUT(each, _LOGARITHM) for each in (now, was))))
        change = cv2.split(cv2.subtract(now, was, dtype=cv2.CV_16S))   # a dark channel jumps in the ratio by noise alone
        (high, up), (low, down) = ([pick(pick(each[0], each[1]), each[2]) for each in (ratio, change)]
                                   for pick in (cv2.max, cv2.min))
        one_way = (high < ONE_WAY) | (low > -ONE_WAY) | (up < SAME_LEVELS) | (down > -SAME_LEVELS)
        self.one_way_mask = cv2.resize(one_way.astype(np.uint8) * 255, (width, height), interpolation=cv2.INTER_NEAREST)
        self.one_way = self.one_way_mask > 0
        self.colour = cv2.resize(cv2.subtract(high, low), (width, height), interpolation=cv2.INTER_NEAREST)

    def soft(self, mask, deepest_pct):
        """Places of ``mask`` that are darker or brighter but fade into what is around the mask without an edge."""
        reach = -math.log(1.0 - deepest_pct / 100.0)
        gentle = _below(self.smooth, SOFT_STEP)
        soft = functools.reduce(cv2.bitwise_and, (_below(cv2.absdiff(self.light, 0.0), reach), gentle, self.one_way_mask,
                                                  _below(self.colour, SOFT_COLOUR), mask))
        soft = cv2.morphologyEx(soft, cv2.MORPH_OPEN, _SQUARE[5])
        _count, labels, stats, _centres = cv2.connectedComponentsWithStats(soft)
        out = np.zeros_like(soft)
        open_places = cv2.bitwise_and(gentle, cv2.compare(mask, 0, cv2.CMP_EQ))
        for number in np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= MIN_PART_PX) + 1:
            x, y, w, h, _area = stats[number].tolist()
            at = slice(max(0, y - 3), y + h + 3), slice(max(0, x - 3), x + w + 3)
            part = cv2.inRange(labels[at], int(number), int(number))
            around = cv2.subtract(cv2.dilate(part, _SQUARE[5]), part)
            fades = cv2.bitwise_and(around, open_places[at])
            open_px = cv2.countNonZero(fades)
            if (open_px and open_px >= SOFT_OPEN * cv2.countNonZero(around)                   # none: it fills the picture
                    and _percentile(self.step[at][fades > 0], 75) < _sharp(self.light[at][part > 0])):
                out[at] |= part
        return out

    def edges(self, at):
        """The slope now and in the scene at one place, in the steepest channel: a hand as bright as the wall still has an
        outline in colour. Large places come several to a frame and lie over each other: then the whole picture, once."""
        if self._edges is None and self.light[at].size * 4 > self.light.size:
            self._edges = self._steepest(slice(None), slice(None))
        if self._edges is not None:
            return tuple(each[at] for each in self._edges)
        top, left = (each.start for each in at)
        above, before = min(top, 2), min(left, 2)                                                    # what the filters reach
        height, width = self.light[at].shape
        inner = slice(above, above + height), slice(before, before + width)
        around = slice(top - above, at[0].stop + 2), slice(left - before, at[1].stop + 2)
        return tuple(each[inner] for each in self._steepest(*around))

    def _steepest(self, rows, columns):
        out = []
        across = down = slope = None                                   # one memory for all channels: a third less time
        for picture in (self.now, self.was):
            steepest = None
            for channel in cv2.split(cv2.blur(picture[rows, columns], (3, 3))):
                across = cv2.Sobel(channel, cv2.CV_32F, 1, 0, dst=across, scale=0.125)
                down = cv2.Sobel(channel, cv2.CV_32F, 0, 1, dst=down, scale=0.125)
                slope = cv2.magnitude(across, down, slope)
                steepest = slope.copy() if steepest is None else cv2.max(steepest, slope, steepest)
            out.append(steepest)
        return tuple(out)

    def whole(self, part, found, at, same_level):
        """(the larger thing that ``part`` is a piece of, where it is); ``part`` itself when the frame around it is as the
        scene, but for the shade that an object throws there."""
        around = (cv2.subtract(cv2.dilate(part, _SQUARE[11]), cv2.dilate(part, _SQUARE[5])) > 0) & (found[at] == 0)
        if self._differs is None:
            shade = (np.abs(self.light) < AROUND_SHADE) & (self.colour < SOFT_COLOUR)
            self._differs = ((self.difference >= max(same_level, SAME_LEVELS)) & ~shade).astype(np.uint8)
        if not around.any() or self._differs[at][around].mean() < 0.5:
            return part, at
        larger = self._differs.copy()
        larger[at] |= part
        _count, labels = cv2.connectedComponents(cv2.morphologyEx(larger, cv2.MORPH_CLOSE, _SQUARE[5]))
        larger = (labels == np.bincount(labels[at][part > 0]).argmax()).astype(np.uint8)
        return larger, (slice(0, larger.shape[0]), slice(0, larger.shape[1]))

    def old_outline(self, part, at):
        """(share of the outline that only the scene has, share that only the frame has)."""
        soft = cv2.GaussianBlur(part.astype(np.float32), (0, 0), 2.0)
        outlines, _ = cv2.findContours(part, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        points = max(outlines, key=len)[:, 0, :]
        points = points[::1 + len(points) // 200]
        x, y = points[:, 0], points[:, 1]
        across, down = (cv2.Sobel(soft, cv2.CV_32F, *way)[y, x] for way in ((1, 0), (0, 1)))
        length = np.sqrt(across * across + down * down) + 1e-6
        across, down = OUTLINE_REACH * across / length, OUTLINE_REACH * down / length
        height, width = part.shape
        whole = (x - across >= 0) & (y - down >= 0) & (x - across <= width - 1) & (y - down <= height - 1)
        if np.count_nonzero(whole) < 10:
            return 0.0, 1.0
        places = [np.stack((middle + way, middle - way)).astype(np.float32) for middle, way in ((x, across), (y, down))]
        if self._exact is None:
            self._exact = self.now.astype(np.float32), self.was.astype(np.float32)
        now, was = (np.abs(np.subtract(*cv2.remap(picture[at], *places, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                                       )).max(axis=1)[whole] for picture in self._exact)
        return float(((was > 2 * now) & (was > OLD_LEVELS)).mean()), float(((now > 2 * was) & (now > OLD_LEVELS)).mean())


def _only_lit(part, seen, at, edge_limit, spread_limit, dark_scene=False):
    columns, rows = _some(cv2.findNonZero(part)[:, 0]).T                  # a sample of the part, the cheap questions first
    light = seen.light[at][rows, columns]
    if dark_scene and _percentile(light, 50) >= 0:
        return False
    if _spread(light) >= spread_limit:
        return False
    if _share(seen.one_way[at][rows, columns]) <= 0.95 or _percentile(seen.colour[at][rows, columns], 50) >= LIT_COLOUR:
        return False
    levels = seen.gray_change[at][rows, columns]
    low, high = math.log(FACTORS[0]), math.log(FACTORS[1])
    if _share((light > low) & (light < high)) <= 0.97 or max(
            _share((light < 0.02) | (levels < SAME_LEVELS)), _share((light > -0.02) | (levels > -SAME_LEVELS))) <= 0.95:
        return False
    if _percentile(seen.step[at][rows, columns], 90) >= edge_limit:
        return False
    padded = cv2.copyMakeBorder(part, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=0)
    ring = cv2.subtract(cv2.dilate(padded, _SQUARE[9]), cv2.erode(padded, _SQUARE[3]))[4:-4, 4:-4] > 0
    return _percentile(_some(seen.step[at][ring]), 75) < min(edge_limit * OUTLINE_SHARE, _sharp(light))


class MaskCleaner:
    """``clean`` for every frame; between frames it only remembers which parts stand still."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._still = []                         # seconds in the same place of the parts of the last frame
        self._places = None                      # their boxes, one row each
        self.shade = None                        # what the last frame lost as mere light: a passing shadow is not the scene

    def _stands_since(self, boxes, seconds):
        """Seconds that each of ``boxes`` has been in its place."""
        if not self._still or not len(boxes):
            return [0.0] * len(boxes)
        same = _overlaps(boxes, self._places) >= STILL_OVERLAP
        return [self._still[first] + seconds if any_ else 0.0
                for first, any_ in zip(same.argmax(axis=1).tolist(), same.any(axis=1).tolist())]

    def clean(self, frame, mask, scene, settings=None, unseen=None, seconds=0.0):
        """(mask without what is not an object, {step: parts it removed}).

        ``scene``: float32 BGR picture of the empty scene, at the size of ``frame``; step 4 writes into it. ``unseen``:
        places of the scene that were never seen empty, nothing is judged there. ``seconds`` since the last frame."""
        limits = dict(DEFAULTS, **(settings or {}))
        counts = dict.fromkeys(STEPS, 0)
        x, y, w, h = cv2.boundingRect(mask)
        self.shade = None
        if w == 0 or scene is None or scene.shape != frame.shape:
            self._still = []
            return mask, counts
        dark = float(np.dot(cv2.mean(scene)[:3], (0.114, 0.587, 0.299))) < DARK_SCENE
        height, width = mask.shape[:2]
        top, left_side = max(0, y - MARGIN), max(0, x - MARGIN)
        region = slice(top, min(height, y + h + MARGIN)), slice(left_side, min(width, x + w + MARGIN))
        frame, scene = frame[region], scene[region]
        found = (mask[region] > 0).astype(np.uint8)
        keep = None if unseen is None else cv2.bitwise_and(unseen[region], found)
        seen = _Compared(frame, scene)
        count, labels = cv2.connectedComponents(found, connectivity=8, ltype=cv2.CV_16U)
        differs = cv2.compare(cv2.boxFilter(seen.difference, cv2.CV_16U, (5, 5), normalize=False),
                              math.ceil(25 * limits['clean_same_level']), cv2.CMP_GE)
        left = cv2.bitwise_and(found, differs)
        present = _present(labels, count, left)
        counts['same'] = count - 1 - int(np.count_nonzero(present))
        shade = np.zeros_like(found)
        if limits['clean_soft_pct'] > 0:
            shade = seen.soft(left * 255, limits['clean_soft_pct'])
            left = cv2.subtract(left, shade)
        left = self._trimmed(left, found, labels, count)
        counts['soft'] = int(np.count_nonzero(present & ~_present(labels, count, left)))
        still = []
        _count, labels, stats, _centres = cv2.connectedComponentsWithStats(left)
        numbers = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= MIN_PART_PX) + 1
        boxes = stats[numbers, :4].astype(np.int64)
        boxes[:, 2:] += boxes[:, :2]
        for number, (x, y, right, bottom), since in zip(numbers.tolist(), boxes.tolist(), self._stands_since(
                boxes + (left_side, top, left_side, top), seconds)):
            at = slice(max(0, y - 5), bottom + 5), slice(max(0, x - 5), right + 5)
            part = cv2.min(cv2.inRange(labels[at], number, number), 1)
            inside = part > 0
            if _only_lit(part, seen, at, limits['clean_edge_limit'], limits['clean_spread_limit'], dark):
                left[at][inside] = 0
                shade[at][inside] = 255
                counts['lit'] += 1
                continue
            box = left_side + x, top + y, left_side + right, top + bottom
            due = since >= SURE_S and int(since / SURE_S) != int((since - seconds) / SURE_S)      # not on every frame
            if due and self._uncovered(seen, part, at, since, limits['clean_uncovered_ratio']):
                larger, place = seen.whole(part, found, at, limits['clean_same_level'])
                if larger is not part and not self._uncovered(seen, larger, place, since, limits['clean_uncovered_ratio']):
                    still.append((box, since))
                    continue
                left[at][inside] = 0
                if keep is None or not keep[at][inside].any():
                    scene[at][inside] = frame[at][inside]
                counts['uncovered'] += 1
                continue
            still.append((box, since))
        self._still = [since for _box, since in still]
        self._places = np.array([box for box, _since in still])
        if shade.any():
            self.shade = np.zeros_like(mask)
            self.shade[region] = shade
        if keep is not None:
            left |= keep
        out = np.zeros_like(mask)
        out[region] = left * 255
        return out, counts

    @staticmethod
    def _trimmed(left, found, labels, count):
        """Threads that the cuts left behind go; a part nothing was cut from stays as it was, to the pixel."""
        cut = _present(labels, count, cv2.subtract(found, left))
        if not cut.any():
            return left
        whole = np.concatenate(([False], ~cut)).astype(np.uint8)
        untouched = (cv2.LUT(cv2.convertScaleAbs(labels), np.resize(whole, 256)) if count <= 256 else whole.take(labels))
        return cv2.max(cv2.morphologyEx(left, cv2.MORPH_OPEN, _SQUARE[3]), cv2.min(untouched, left))

    @staticmethod
    def _uncovered(seen, part, at, since, ratio):
        border = cv2.subtract(cv2.dilate(part, _SQUARE[5]), cv2.erode(part, _SQUARE[5]))
        now, was = (cv2.mean(each, border)[0] for each in seen.edges(at))
        if was > ratio * now and was - now > UNCOVERED_LEVELS:
            return True
        if since < STILL_S:
            return False
        old, new = seen.old_outline(part, at)
        return old >= OLD_OUTLINE and old >= new - 0.05

    def clean_any_size(self, frame, mask, light, settings=None, seconds=0.0):
        """``clean`` with the scene of a ``ShadowFilter``, which keeps it at 320 px; a larger mask loses the same places."""
        small = light.fit(frame)
        if small is frame:
            return self.clean(frame, mask, light.background, settings, light.unseen, seconds)
        little = cv2.resize(mask, (small.shape[1], small.shape[0]), interpolation=cv2.INTER_NEAREST)
        cleaned, counts = self.clean(small, little, light.background, settings, light.unseen, seconds)
        kept = cv2.resize(cv2.dilate(cleaned, _SQUARE[3]), (mask.shape[1], mask.shape[0]), interpolation=cv2.INTER_NEAREST)
        if self.shade is not None:
            self.shade = cv2.resize(self.shade, (mask.shape[1], mask.shape[0]), interpolation=cv2.INTER_NEAREST)
        return cv2.bitwise_and(mask, kept), counts
