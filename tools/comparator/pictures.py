"""The pictures of a candidate, its right answer, the made noise. Pure functions, no video, no model.

A module of the other scripts, nothing to run.
"""
import cv2
import numpy as np

SIZE, MIN_SIDE, WIDER = 96, 24, 1.5
WIDE_SIZE, WIDEST = 192, 3.0                      # a look with its surroundings: twice the square, at the same scale
MOVING, SHADOW, OUTSIDE, UNKNOWN = 255, 50, 85, 170
OBJECT, NOISE, DOUBT = 1, 0, -1
OBJECT_SHARE, UNKNOWN_SHARE = 0.30, 0.20
GRAY = ('now', 'empty', 'mask', 'ago')
COLOUR = ('now_colour', 'empty_colour')
OUTLINE = 3                                      # px: CDnet draws a seam of 170 around every moving object (90 % are up to 3 px)
BORDER = 2                                       # SuBSENSE has no model for the outer 2 px: its background is black there


def square(box, wider=WIDER):
    """(left, top, side) around the box: 1.5 x its longer side, at least 24 px, the object in the middle."""
    x1, y1, x2, y2 = (float(v) for v in box[:4])
    side = max(MIN_SIDE, int(np.ceil(wider * max(x2 - x1, y2 - y1))))
    return int(np.floor((x1 + x2 - side) / 2 + 0.5)), int(np.floor((y1 + y2 - side) / 2 + 0.5)), side


def cut(picture, place, beyond=0):
    """The square as it is, ``beyond`` outside the picture; never shifted."""
    left, top, side = place
    out = np.full((side, side) + picture.shape[2:], beyond, picture.dtype)
    x1, y1, x2, y2 = max(0, left), max(0, top), min(picture.shape[1], left + side), min(picture.shape[0], top + side)
    if x2 > x1 and y2 > y1:
        out[y1 - top:y2 - top, x1 - left:x2 - left] = picture[y1:y2, x1:x2]
    return out


def scaled(crop, exact=False, size=SIZE):
    """96 x 96; ``exact`` keeps the levels (a mask, a ground truth)."""
    way = cv2.INTER_NEAREST if exact else cv2.INTER_AREA if crop.shape[0] > size else cv2.INTER_LINEAR
    return cv2.resize(crop, (size, size), interpolation=way)


def wide_place(place):
    """The square with its surroundings: twice as wide around the same middle, 3 x the longer side of the box."""
    left, top, side = place
    return left - side // 2, top - side // 2, 2 * side


def wide(picture, place, exact=False, beyond=0):
    return scaled(cut(picture, wide_place(place), beyond), exact, WIDE_SIZE)


def middle(picture, wider=WIDER, exact=False):
    """What a look ``wider`` times the box shows, 96 x 96, taken out of a ``wide`` one."""
    side = int(round(WIDE_SIZE * wider / WIDEST))
    first = (WIDE_SIZE - side) // 2
    crop = picture[first:first + side, first:first + side]
    return crop if side == SIZE else scaled(crop, exact)


def own_box(place, box, shape):
    """255 where a wide look shows the box itself: a mask beside it belongs to a neighbour and must not vote."""
    whole = np.zeros(shape[:2], np.uint8)
    pixels(whole, box)[:] = 255
    return wide(whole, place, exact=True)


def inside(place, shape):
    """255 where a wide look lies on the picture of (height, width), 0 beyond it."""
    return wide(np.full(shape[:2], 255, np.uint8), place, exact=True)


def network_input(now, empty, mask, box, wider=None):
    """now, empty and the candidate's own mask, 3 x 96 x 96, out of whole frames: the one way for learning, measuring and
    the program. ``wider``: how many times the longer side of the box is shown, with all that belongs to the wide looks;
    None: the plain look."""
    box = tuple(int(round(float(v))) for v in box[:4])
    place, white = square(box), np.where(mask > 0, 255, 0).astype(np.uint8)
    if wider is None:
        layers = [scaled(cut(now, place)), scaled(cut(empty, place)), scaled(cut(white, place), exact=True)]
        return looked(*layers)
    layers = [wide(now, place), wide(empty, place), wide(white, place, True), inside(place, now.shape), own_box(place, box, now.shape)]
    return looked(*(middle(each, wider, number > 1) for number, each in enumerate(layers)))


def looked(now, empty, mask, on=None, own=None):
    """The same out of pictures of 96 x 96 that are cut already."""
    white = np.asarray(mask) > 0
    if own is not None:
        white = white & (np.asarray(own) > 0)
    now, empty = normalised(np.asarray(now), np.asarray(empty), on=on)
    return np.stack([now, empty, white.astype(np.float32)]).astype(np.float32)


def truth_crop(truth, place):
    """The same square of the ground truth; outside the picture nothing is known (85)."""
    return scaled(cut(truth, place, OUTSIDE), exact=True)


def without_border(background):
    """The background with its outer 2 px taken from their neighbours."""
    inner = background[BORDER:-BORDER, BORDER:-BORDER]
    return cv2.copyMakeBorder(inner, BORDER, BORDER, BORDER, BORDER, cv2.BORDER_REPLICATE)


def pixels(picture, box):
    height, width = picture.shape[:2]
    x1, y1, x2, y2 = (int(round(float(v))) for v in box[:4])
    return picture[max(0, y1):min(height, y2), max(0, x1):min(width, x2)]


def answer(truth, mask, box):
    """(1 object, 0 noise, -1 doubtful; the numbers it comes from) of the ground truth inside the box.

    CDnet draws a seam of 170 around every moving object; by the plain rule (more than 20 % of 85 / 170 is doubtful) 65 % of
    the boxes of clean objects would be doubtful. So where the box holds a moving object, the seam up to 3 px from it is
    not counted; without one the plain rule stays. ``unknown_share`` is always the plain number."""
    inside, white = pixels(truth, box), pixels(mask, box) > 0
    area, whites = max(1, inside.size), int(np.count_nonzero(white))
    moving = inside == MOVING
    unknown = (inside == OUTSIDE) | (inside == UNKNOWN)
    numbers = {'object_share': np.count_nonzero(moving) / area,
               'mask_on_object': np.count_nonzero(moving & white) / whites if whites else 0.0,
               'unknown_share': np.count_nonzero(unknown) / area,
               'shadow_share': np.count_nonzero(inside == SHADOW) / area}
    numbers['unknown_far_share'] = numbers['unknown_share']
    if moving.any() and unknown.any():
        near = cv2.dilate(moving.astype(np.uint8), np.ones((2 * OUTLINE + 1, 2 * OUTLINE + 1), np.uint8))
        numbers['unknown_far_share'] = np.count_nonzero(unknown & (near == 0)) / area
    if inside.size == 0 or numbers['unknown_far_share'] > UNKNOWN_SHARE:
        return DOUBT, numbers
    if not moving.any():
        return NOISE, numbers
    return (OBJECT if numbers['mask_on_object'] >= OBJECT_SHARE else DOUBT), numbers


def usable(truth):
    """This frame has a real ground truth: not missing, not entirely 85 / 170."""
    return truth is not None and bool(((truth != OUTSIDE) & (truth != UNKNOWN)).any())


def likeness(now, empty, mask, box):
    """(mean |now - empty| under the mask, their correlation under the mask, their correlation in the box)."""
    a, b, white = (pixels(each, box) for each in (now, empty, mask))
    white = white > 0
    if not white.any():
        return 0.0, 1.0, 1.0
    a, b = a.astype(np.float64), b.astype(np.float64)
    return float(np.abs(a - b)[white].mean()), correlation(a[white], b[white]), correlation(a.ravel(), b.ravel())


def correlation(a, b):
    a, b = a - a.mean(), b - b.mean()
    size = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / size) if size > 1e-6 else 0.0


def somebody_left(sample):
    """An object sample turned round: the object is in the learned picture and gone from the frame. 0.3 s ago it had
    gone already."""
    out = dict(sample, now=sample['empty'], empty=sample['now'], ago=sample['empty'])
    if 'now_colour' in sample:
        out.update(now_colour=sample['empty_colour'], empty_colour=sample['now_colour'])
    return out


LEAST_SPREAD = 8.0                               # gray levels: a dark plain place is not blown up to noise


def normalised(now, empty, *more, on=None):
    """Pictures as the network gets them: minus the mean of ``empty``, divided by its standard deviation (at least 8 levels).
    The same two numbers for all of them, so a change of the light stays visible. ``on``: where the look lies on the picture;
    what is beyond counts for nothing and shows no difference (0 everywhere)."""
    empty = np.asarray(empty, np.float32)
    known = empty if on is None or not np.any(on) else empty[np.asarray(on) > 0]
    mean, spread = float(known.mean()), max(LEAST_SPREAD, float(known.std()))
    out = [(np.asarray(each, np.float32) - mean) / spread for each in (now, empty, *more)]
    return out if on is None else [np.where(np.asarray(on) > 0, each, np.float32(0)) for each in out]
