"""Sun and shadow are not objects (S14 S).

Light and shadow change how bright a place is but leave its texture and its colour; a real object covers them. GSOC and
SuBSENSE have no shadow detection of their own, so every blob is compared with a picture of the empty scene before the
tracker sees it. A pixel is «light» when

* the 7x7 neighbourhoods of the two pictures correlate (the same texture),
* its colour, the share of each channel in the sum, hardly differs,
* it is darker (shadow) or brighter (sun) by a plausible factor, or has not changed at all: the model got used to a
  shadow, the shadow left, and the empty scene looks like something new to the model.

The edge of a shadow crosses the window as a step of brightness, and a step hides the texture. So each picture is first
divided by its own local mean (5x5): what stays is the texture alone. Where the step is steep and the texture weak nothing
can be seen, and such pixels have no vote.

A blob is only light when most of its textured pixels are, and nothing solid is left between them. In doubt it is an object:
on a plain wall there is no texture to compare and the blob stays. The family of methods is the one that did best in the
survey of Sanin, Sanderson and Lovell (Pattern Recognition 45, 2012); the code is written anew.
"""

import math

import cv2
import numpy as np

WORKING_SIDE = 320                               # a larger picture is compared at this size: four times the work for nothing
WINDOW = 7
SHADOW_LIMIT, SUN_LIMIT = 0.25, 4.0              # brightness now / before
GAIN_WINDOW = 5
STEEP_EDGE, STRONG_VARIANCE = 0.04, 80.0         # change of the brightness ratio per px; texture that shows even there
TEXTURE_VARIANCE = 12.0                          # gray levels squared in the window: less is a plain surface
MIN_TEXTURED_PX, MIN_TEXTURED_SHARE = 15, 0.15
# «Something solid stands in it»: another colour, a brightness outside this very shadow, or a clear texture gone.
# Weak texture alone says nothing: the noise of a dark picture spoils its correlation.
OTHER_BRIGHTNESS, CLEAR_VARIANCE, GONE_CORRELATION = 0.25, 60.0, 0.3
FOLLOW_RATE, FOLLOW_FPS = 0.03, 16.0             # the picture takes 3 % of every new frame at 16 fps
WHOLE_FRAME_SHARE = 0.5                          # blobs that cover more than this are compared in one go
MASK_MARGIN = 15                                 # px around the foreground that are not learned
DEFAULTS = {'shadow_filter_enabled': True, 'shadow_share': 0.6, 'shadow_correlation': 0.55, 'shadow_color_limit': 0.12}

_GROW = cv2.getStructuringElement(cv2.MORPH_RECT, (MASK_MARGIN, MASK_MARGIN))
_INNER = np.ones((5, 5), np.uint8)
_SOLID = np.ones((3, 3), np.uint8)
_SUM = np.ones((1, 3), np.float32)


def _mean(picture):
    return cv2.boxFilter(picture, -1, (WINDOW, WINDOW))


def _fit(picture, interpolation=cv2.INTER_AREA):
    """The picture at the size of the comparison."""
    height, width = picture.shape[:2]
    if max(height, width) <= 1.5 * WORKING_SIDE:
        return picture
    scale = WORKING_SIDE / max(height, width)
    return cv2.resize(picture, (max(1, round(width * scale)), max(1, round(height * scale))), interpolation=interpolation)


def _gray(picture):
    return cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY)


def _correlation(a, b):
    mean_a, mean_b = _mean(a), _mean(b)
    var_a = cv2.subtract(_mean(cv2.multiply(a, a)), cv2.multiply(mean_a, mean_a))
    var_b = cv2.subtract(_mean(cv2.multiply(b, b)), cv2.multiply(mean_b, mean_b))
    together = cv2.subtract(_mean(cv2.multiply(a, b)), cv2.multiply(mean_a, mean_b))
    return cv2.divide(together, cv2.sqrt(cv2.max(cv2.multiply(var_a, var_b), 1e-3)))


def _colour_change(now, before):
    """Sum of the changes of the three channel shares; found at half the size, a colour has no fine detail anyway."""
    height, width = now.shape[:2]
    half = max(1, width // 2), max(1, height // 2)
    shares = []
    for picture in (now, before):
        small = cv2.resize(picture, half, interpolation=cv2.INTER_AREA).astype(np.float32)
        total = cv2.add(cv2.transform(small, _SUM), 6.0)
        shares.append(cv2.divide(small, cv2.merge([total, total, total])))
    change = cv2.transform(cv2.absdiff(*shares), _SUM)
    return cv2.resize(change, (width, height), interpolation=cv2.INTER_NEAREST)


class _Maps:
    """Pictures of one region: enough texture and another colour at once, the dear comparison of the texture when asked."""

    def __init__(self, frame, background, unseen, region, min_correlation, color_limit):
        x1, y1, x2, y2 = region
        now, before = frame[y1:y2, x1:x2], background[y1:y2, x1:x2]
        self._min_correlation, self._light = min_correlation, None
        self._a, self._b = (cv2.boxFilter(_gray(each), cv2.CV_32F, (3, 3)) for each in (now, before))
        self._mean_b = _mean(self._b)
        self._var_b = cv2.subtract(_mean(cv2.multiply(self._b, self._b)), cv2.multiply(self._mean_b, self._mean_b))
        self._local_a, self._local_b = (cv2.max(cv2.blur(each, (GAIN_WINDOW, GAIN_WINDOW)), 4.0) for each in (self._a, self._b))
        steps = cv2.log(cv2.divide(self._local_a, self._local_b))
        steep = cv2.magnitude(cv2.Sobel(steps, cv2.CV_32F, 1, 0, scale=0.125),
                              cv2.Sobel(steps, cv2.CV_32F, 0, 1, scale=0.125)) > STEEP_EDGE
        self.textured = (self._var_b > TEXTURE_VARIANCE) & (~steep | (self._var_b > STRONG_VARIANCE))
        self.other_colour = _colour_change(now, before) >= color_limit
        self._seen = None if unseen is None else unseen[y1:y2, x1:x2] == 0
        if self._seen is not None:
            self.textured, self.other_colour = self.textured & self._seen, self.other_colour & self._seen

    def light(self):
        """Ratio of the brightness, only light, clearly another surface."""
        if self._light is None:
            ratio = cv2.divide(cv2.add(_mean(self._a), 2.0), cv2.add(self._mean_b, 2.0))
            alike = _correlation(cv2.divide(self._a, self._local_a, scale=100.0), cv2.divide(self._b, self._local_b, scale=100.0))
            light = (alike > self._min_correlation) & ~self.other_colour & (ratio > SHADOW_LIMIT) & (ratio < SUN_LIMIT)
            gone = (self._var_b > CLEAR_VARIANCE) & (alike < GONE_CORRELATION)
            if self._seen is not None:
                gone = gone & self._seen
            self._light = ratio, light, gone | self.other_colour
        return self._light


class ShadowFilter:
    """``learn`` during the warm-up, ``follow`` on every later frame, ``light_shares`` for the blobs of a frame."""

    def __init__(self):
        self.reset()

    def reset(self):
        """The model starts anew: so does the picture of the empty scene."""
        self.background = None
        self._learned = 0
        self._unseen = None                      # places never seen empty: nothing can be said about them

    @property
    def unseen(self):
        return self._unseen

    fit = staticmethod(_fit)

    def learn(self, frame):
        """One warm-up frame: the picture is their mean."""
        frame = _fit(frame)
        if self.background is None or self.background.shape != frame.shape:
            self.background, self._learned = np.zeros(frame.shape, np.float32), 0
        self._learned += 1
        self._unseen = None
        cv2.accumulateWeighted(frame, self.background, 1.0 / self._learned)

    def follow(self, frame, mask, seconds):
        """Learn the places where nothing is found; ``seconds`` since the last frame."""
        frame = _fit(frame)
        begins = self.background is None or self.background.shape != frame.shape
        if begins and mask is None:
            return
        found = cv2.dilate(_fit(mask), _GROW)                        # a pixel with any foreground in it is not empty
        if begins:                                                   # started in the middle: an object may stand there
            self.background, self._learned = frame.astype(np.float32), 1
            self._unseen = (found > 0).astype(np.uint8) if found.any() else None
            return
        empty = cv2.bitwise_not(found)
        if self._unseen is not None:
            first = cv2.bitwise_and(self._unseen, self._unseen, mask=empty)
            cv2.accumulateWeighted(frame, self.background, 1.0, first)
            self._unseen = cv2.subtract(self._unseen, first)
            if not self._unseen.any():
                self._unseen = None
        rate = 1.0 - (1.0 - FOLLOW_RATE) ** (min(max(seconds, 0.0), 1.0) * FOLLOW_FPS)
        cv2.accumulateWeighted(frame, self.background, rate, empty)

    def light_share(self, frame, mask, box, *limits, **more):
        return self.light_shares(frame, mask, [box], *limits, **more)[0]

    def light_shares(self, frame, mask, boxes, min_correlation=DEFAULTS['shadow_correlation'],
                     color_limit=DEFAULTS['shadow_color_limit'], solid_px=0):
        """For every blob the share of its textured pixels that are only lit differently, None without enough texture to
        tell. 0.0 when something solid of ``solid_px`` pixels or more (one value, or one for each blob) stands in it: a person
        together with a long shadow."""
        solid = list(solid_px) if isinstance(solid_px, (list, tuple)) else [solid_px] * len(boxes)
        fitted = _fit(frame)
        if fitted is not frame:
            across, down = fitted.shape[1] / frame.shape[1], fitted.shape[0] / frame.shape[0]
            boxes = [(x1 * across, y1 * down, x2 * across, y2 * down) for x1, y1, x2, y2 in boxes]
            frame, mask, solid = fitted, _fit(mask, cv2.INTER_NEAREST), [each * across * down for each in solid]
        if self.background is None or self.background.shape != frame.shape:
            return [None] * len(boxes)
        height, width = mask.shape[:2]
        pad = WINDOW // 2 + 1
        inner = [(max(0, math.floor(x1)), max(0, math.floor(y1)), min(width, math.ceil(x2)), min(height, math.ceil(y2)))
                 for x1, y1, x2, y2 in boxes]
        around = [(max(0, x1 - pad), max(0, y1 - pad), min(width, x2 + pad), min(height, y2 + pad)) for x1, y1, x2, y2 in inner]
        whole = None
        if len(boxes) > 1 and sum((x2 - x1) * (y2 - y1) for x1, y1, x2, y2 in around) > WHOLE_FRAME_SHARE * width * height:
            left, top, right, bottom = zip(*around)                  # many blobs: every pixel once
            whole = min(left), min(top), max(right), max(bottom)
            maps = _Maps(frame, self.background, self._unseen, whole, min_correlation, color_limit)
        shares = []
        for (x1, y1, x2, y2), place, least in zip(inner, around, solid):
            if x2 <= x1 or y2 <= y1:
                shares.append(None)
                continue
            region = whole or place
            found = maps if whole else _Maps(frame, self.background, self._unseen, region, min_correlation, color_limit)
            part = slice(y1 - region[1], y2 - region[1]), slice(x1 - region[0], x2 - region[0])
            shares.append(self._share(mask[y1:y2, x1:x2], found, part, least))
        return shares

    def _share(self, blob, maps, part, solid_px):
        core = cv2.erode(blob, _INNER, borderType=cv2.BORDER_CONSTANT, borderValue=0) > 0
        total = int(np.count_nonzero(core))
        if total < 20:
            core = blob > 0
            total = int(np.count_nonzero(core))
        textured = maps.textured[part] & core
        count = int(np.count_nonzero(textured))
        if count < max(MIN_TEXTURED_PX, MIN_TEXTURED_SHARE * total):
            return None
        coloured = core & maps.other_colour[part]
        if 0 < solid_px <= np.count_nonzero(coloured) and self._solid(coloured, solid_px):
            return 0.0                                           # its colour says it already, the texture need not be compared
        ratio, light, gone = (each[part] for each in maps.light())
        light = light & textured
        found = int(np.count_nonzero(light))
        if solid_px > 0 and found:
            usual = float(np.median(ratio[light][::1 + found // 2000]))            # a sample is enough
            low, high = min(usual, 1.0) * (1.0 - OTHER_BRIGHTNESS), max(usual, 1.0) * (1.0 + OTHER_BRIGHTNESS)
            if self._solid(core & ~light & (gone | (ratio < low) | (ratio > high)), solid_px):
                return 0.0
        return float(found) / count

    @staticmethod
    def _solid(rest, solid_px):
        """What is not light forms one piece of ``solid_px`` pixels or more."""
        rest = cv2.morphologyEx(rest.astype(np.uint8), cv2.MORPH_OPEN, _SOLID)
        found, _labels, stats, _centres = cv2.connectedComponentsWithStats(rest, connectivity=8)
        return found > 1 and int(stats[1:, cv2.CC_STAT_AREA].max()) >= solid_px
