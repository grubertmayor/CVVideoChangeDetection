"""Changed copies of a sample and made samples. Only numpy and OpenCV.

    python -m tools.comparator.changes 2.0      # draws a sheet of examples 2.0 x the box: screenshots/s20/changes_2.0.png
"""
import sys

import cv2
import numpy as np

from tools.comparator import pictures as p

NAMES = ('now', 'empty', 'mask', 'ago', 'truth')
SIZE = p.SIZE


def noise_like_camera(rng, sigma, shape=(SIZE, SIZE)):
    """Noise after the blur of the program and the scaling of the crop: soft grains, not single pixels."""
    grains = cv2.GaussianBlur(rng.normal(0, 1, shape).astype(np.float32), (0, 0), float(rng.uniform(.6, 1.6)))
    return grains * (sigma / max(float(grains.std()), 1e-6))


def moved(picture, matrix, fill=None, exact=False):
    border = cv2.BORDER_REPLICATE if fill is None else cv2.BORDER_CONSTANT
    return cv2.warpAffine(picture, matrix, (picture.shape[1], picture.shape[0]), borderMode=border, borderValue=fill or 0,
                          flags=cv2.INTER_NEAREST if exact else cv2.INTER_LINEAR)


def random_place(rng, shift=6, scale=(.85, 1.15), mirror=True):
    """Mirror, shift and scale around the middle."""
    size, middle = float(rng.uniform(*scale)), (SIZE - 1) / 2
    side = -1. if mirror and rng.random() < .5 else 1.
    dx, dy = rng.uniform(-shift, shift, 2)
    return np.array([[side * size, 0, middle - side * size * middle + dx], [0, size, middle - size * middle + dy]], np.float32)


def other_mask(mask, rng):
    """The mask as the model might have given it: a piece missing, thicker, thinner, now and then a patch of a neighbour."""
    mask = mask.copy()
    if rng.random() < .3:                                             # a piece missing
        ys, xs = np.nonzero(mask)
        if len(ys):
            at = int(rng.integers(len(ys)))
            cv2.ellipse(mask, (int(xs[at]), int(ys[at])), tuple(int(v) for v in rng.integers(4, 18, 2)), float(rng.uniform(0, 180)),
                        0, 360, 0, -1)
    way = rng.random()
    if way < .5:
        size = int(rng.integers(2, 6))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
        after = (cv2.dilate if way < .25 else cv2.erode)(mask, kernel)
        mask = after if after.any() else mask
    if rng.random() < .12:                                            # a neighbour's patch at the side
        side, at = int(rng.integers(4)), int(rng.integers(8, SIZE - 8))
        middle = ((at, 0), (at, SIZE - 1), (0, at), (SIZE - 1, at))[side]
        cv2.ellipse(mask, middle, tuple(int(v) for v in rng.integers(5, 20, 2)), float(rng.uniform(0, 180)), 0, 360, 255, -1)
    return mask


def to_night(pictures, rng):
    """Darker, flatter, more noise, the same for all pictures of the sample; what lies beyond the picture stays 0."""
    contrast, level = float(rng.uniform(.2, .5)), float(rng.uniform(8, 45))
    sigma, out = float(rng.uniform(1., 3.5)), {}
    mean = float(pictures['empty'].mean())
    for name, picture in pictures.items():
        beyond = picture == 0
        dark = (picture.astype(np.float32) - mean) * contrast + level + noise_like_camera(rng, sigma)
        out[name] = np.where(beyond, 0, np.clip(dark, 1, 255)).astype(np.uint8)
    return out


def changed(sample, rng, night=False, night_share=.25):
    """One changed copy of ``sample`` (now, empty, mask, ago, truth: gray, 96x96)."""
    place = random_place(rng)
    out = {name: moved(sample[name], place) for name in ('now', 'empty', 'ago')}
    out['mask'] = moved(sample['mask'], place, 0, exact=True)
    out['truth'] = moved(sample['truth'], place, p.OUTSIDE, exact=True)
    for name in ('on', 'box'):
        if name in sample:
            out[name] = moved(sample[name], place, exact=True)
    dx, dy = rng.uniform(-2, 2, 2)
    out['empty'] = moved(out['empty'], np.array([[1, 0, dx], [0, 1, dy]], np.float32))
    if not night and rng.random() < night_share:
        out.update(to_night({name: out[name] for name in ('now', 'empty', 'ago')}, rng))
    gain, sigma = float(rng.uniform(.85, 1.15)), float(rng.uniform(0, 2.5))
    for name, more in (('now', gain), ('ago', gain)):
        beyond = out[name] == 0
        lighter = out[name].astype(np.float32) * more + noise_like_camera(rng, sigma)
        out[name] = np.where(beyond, 0, np.clip(lighter, 0, 255)).astype(np.uint8)
    out['mask'] = other_mask(out['mask'], rng)
    return out


# -- made samples

SMALLEST_SHAPE = 60                              # px of 96x96


def free_shape(rng, long=False):
    """A soft free shape in the middle, its longer side 64 of 96 as in a real look: (alpha 0..1, 96x96)."""
    while True:                                                       # one in many is so thin that smoothing wipes it out
        shape = drawn_shape(rng, long)
        if (shape > .5).sum() >= SMALLEST_SHAPE:
            return shape


def drawn_shape(rng, long):
    count = int(rng.integers(5, 11))
    angles = np.sort(rng.uniform(0, 2 * np.pi, count))
    radius = rng.uniform(.45, 1., count)
    points = np.stack([np.cos(angles) * radius, np.sin(angles) * radius * (rng.uniform(.15, .4) if long else rng.uniform(.35, 1.))], 1)
    turn = rng.uniform(0, np.pi)
    points = points @ np.array([[np.cos(turn), -np.sin(turn)], [np.sin(turn), np.cos(turn)]])
    points -= (points.max(0) + points.min(0)) / 2
    points *= 64 / max(float((points.max(0) - points.min(0)).max()), 1e-6)
    big = np.zeros((SIZE * 4, SIZE * 4), np.uint8)
    smooth = cv2.approxPolyDP(((points + SIZE / 2) * 4).astype(np.int32), 1, True)
    cv2.fillPoly(big, [smooth], 255)
    big = cv2.GaussianBlur(big, (0, 0), float(rng.uniform(4, 14)))
    big = ((big > 127) * np.uint8(255))
    return cv2.resize(big, (SIZE, SIZE), interpolation=cv2.INTER_AREA).astype(np.float32) / 255


def sprite_shape(sprite, rng):
    """(alpha, gray picture) of a cut-out (BGRA), its longer side 64 of 96, in the middle."""
    gray = cv2.cvtColor(sprite[..., :3], cv2.COLOR_BGR2GRAY)
    alpha = sprite[..., 3]
    ys, xs = np.nonzero(alpha)
    gray, alpha = (each[ys.min():ys.max() + 1, xs.min():xs.max() + 1] for each in (gray, alpha))
    if rng.random() < .5:
        gray, alpha = gray[:, ::-1].copy(), alpha[:, ::-1].copy()
    size = 64 * float(rng.uniform(.9, 1.05)) / max(gray.shape)
    width, height = max(3, round(gray.shape[1] * size)), max(3, round(gray.shape[0] * size))
    way = cv2.INTER_AREA if size < 1 else cv2.INTER_LINEAR
    full = [np.zeros((SIZE, SIZE), np.float32) for _ in range(2)]
    top, left = (SIZE - height) // 2, (SIZE - width) // 2
    full[0][top:top + height, left:left + width] = cv2.resize(alpha, (width, height), interpolation=way) / 255.
    full[1][top:top + height, left:left + width] = cv2.resize(gray, (width, height), interpolation=way)
    # the colour of the edge goes on outside, else the soft edge would be black
    inside = full[0] > .5
    mean = float(full[1][inside].mean()) if inside.any() else 128.
    full[1] = np.where(full[0] > .05, full[1], mean)
    return full[0], full[1]


def as_coarse_as(picture, side):
    """A crop of ``side`` px was scaled up to 96: what is drawn into it must be as coarse."""
    if side >= SIZE:
        return picture
    size = picture.shape[0]
    small = cv2.resize(picture, (max(6, int(round(side * size / SIZE))),) * 2, interpolation=cv2.INTER_AREA)
    return cv2.resize(small, (size, size), interpolation=cv2.INTER_LINEAR)


def on_canvas(picture, size, fill=0.):
    """A 96x96 drawing in the middle of a wider look."""
    more = (size - picture.shape[0]) // 2
    return picture if not more else cv2.copyMakeBorder(picture, more, more, more, more, cv2.BORDER_CONSTANT, value=fill)


def smooth_field(rng, size, grain, flat=1.):
    """Random soft hills, -1..1; ``flat``: how much longer than high they are."""
    few = rng.normal(0, 1, (max(3, int(size / grain * flat)), max(3, int(size / grain)))).astype(np.float32)
    field = cv2.resize(few, (size, size), interpolation=cv2.INTER_CUBIC)
    return field / max(float(np.abs(field).max()), 1e-6)


def rippled(empty, rng):
    """Water, leaves, hot air: the whole neighbourhood is bent, lighter here and darker there."""
    size = empty.shape[0]
    grain, reach = float(rng.uniform(6, 30)), float(rng.uniform(1.5, 7))
    ys, xs = np.mgrid[:size, :size].astype(np.float32)
    bent = cv2.remap(empty, xs + reach * smooth_field(rng, size, grain), ys + reach * smooth_field(rng, size, grain) * float(rng.uniform(.3, 1)),
                     cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    waves = smooth_field(rng, size, grain, float(rng.uniform(1, 4)) if rng.random() < .5 else 1.)
    return bent + waves * float(rng.uniform(3, 25))


def glow(empty, rng):
    """The light of a lamp or of headlights on the scene: soft, without an edge, added to what is there."""
    size = empty.shape[0]
    ys, xs = np.mgrid[:size, :size].astype(np.float32)
    x, y = size / 2 + rng.uniform(-20, 20, 2)
    turn, long, flat = float(rng.uniform(0, np.pi)), float(rng.uniform(16, 60)), float(rng.uniform(8, 30))
    a = (xs - x) * np.cos(turn) + (ys - y) * np.sin(turn)
    b = -(xs - x) * np.sin(turn) + (ys - y) * np.cos(turn)
    light = np.exp(-(a / long) ** 2 - (b / flat) ** 2)
    return empty * (1 + light * float(rng.uniform(.1, .6))) + light * float(rng.uniform(15, 120))


OBJECT_KINDS = ('sprite', 'shape', 'plain', 'part')
NOISE_KINDS = ('shadow', 'light', 'shift', 'ripple', 'glow')


def made(kind, empty, side, rng, sprite=None, foreign=None, night=False):
    """One made sample on a real ``empty`` crop, 96x96 or wider at the same scale; its 96 px were ``side`` px of the picture.

    Objects: 'sprite' (a person or a car), 'shape' (a free shape filled with ``foreign``, a piece of another video), 'plain'
    (the same with a nearly plain filling, long: something never seen), 'part' (the mask caught only a piece of a large
    thing). Noise with the same shapes and edges: 'shadow', 'light', 'shift'; 'ripple' and 'glow' change the surroundings
    too."""
    empty = empty.astype(np.float32)
    beyond, size = empty == 0, empty.shape[0]
    if kind == 'sprite' or (sprite is not None and kind in NOISE_KINDS):
        alpha, filling = sprite_shape(sprite, rng)
    else:
        alpha, filling = free_shape(rng, long=kind == 'plain' or rng.random() < .3), None
    alpha = on_canvas(alpha, size)
    if filling is not None:
        filling = on_canvas(filling, size, float(filling[0, 0]))
    solid, caught = alpha > .5, None
    if kind == 'part':
        caught = solid                                               # the mask; the thing itself is 1.5 to 4 times larger
        way = float(rng.uniform(1.5, 4))
        at = np.argwhere(solid)[int(rng.integers(int(solid.sum())))]
        shape = on_canvas(free_shape(rng), size)
        middle = (size - 1) / 2
        matrix = np.array([[way, 0, at[1] - way * middle], [0, way, at[0] - way * middle]], np.float32)
        alpha = np.maximum(moved(shape, matrix, 0), cv2.dilate(solid.astype(np.float32), np.ones((3, 3), np.uint8)))
        solid = alpha > .5
    alpha = cv2.GaussianBlur(alpha, (0, 0), float(rng.uniform(.8, 2.2)))
    alpha = np.clip(as_coarse_as(alpha, side), 0, 1)
    if kind == 'sprite':
        inside = filling[solid]
        gain = float(rng.uniform(.75, 1.25))
        filling = (filling - inside.mean()) * gain + inside.mean() + float(rng.uniform(-20, 20))
    elif kind in ('shape', 'part'):
        filling = foreign.astype(np.float32)
        inside = filling[solid]
    elif kind == 'plain':
        step = np.linspace(-1, 1, size, dtype=np.float32)
        level = float(empty[~beyond].mean() if (~beyond).any() else 100) + float(rng.choice((-1, 1)) * rng.uniform(18, 80))
        filling = level + step[None] * float(rng.uniform(-14, 14)) + step[:, None] * float(rng.uniform(-14, 14))
    elif kind in ('shadow', 'light'):
        filling = empty * float(rng.uniform(.45, .85) if kind == 'shadow' else rng.uniform(1.15, 1.5))
    elif kind in ('ripple', 'glow'):
        filling = rippled(empty, rng) if kind == 'ripple' else glow(empty, rng)
        alpha = np.ones_like(alpha)
    else:
        turn, way = float(rng.uniform(0, 2 * np.pi)), float(rng.uniform(1, 4)) * max(1., SIZE / max(side, 1))
        filling = moved(empty, np.array([[1, 0, np.cos(turn) * way], [0, 1, np.sin(turn) * way]], np.float32))
    if night and kind in ('sprite', 'shape', 'part'):                 # cut out by day: as dark and flat as the scene
        around = float(empty[~beyond].mean() if (~beyond).any() else 40)
        filling = (filling - inside.mean()) * float(rng.uniform(.2, .6)) + around + float(rng.uniform(-25, 60))
    filling = as_coarse_as(np.clip(filling, 1, 255).astype(np.float32), side)
    now = empty * (1 - alpha) + filling * alpha
    sigma = float(rng.uniform(.5, 2.5))
    pictures = {'now': now, 'ago': now, 'empty': empty}
    out = {}
    for name, picture in pictures.items():
        grain = noise_like_camera(rng, sigma if name != 'empty' else sigma * .3, (size, size))
        out[name] = np.where(beyond, 0, np.clip(picture + grain, 1, 255)).astype(np.uint8)
    out['mask'] = np.where((solid if caught is None else caught) & ~beyond, 255, 0).astype(np.uint8)
    value = p.MOVING if kind in OBJECT_KINDS else p.SHADOW if kind == 'shadow' else 0
    out['truth'] = np.where(beyond, p.OUTSIDE, np.where(solid, value, 0)).astype(np.uint8)
    return out


def sheet(wider):
    """Real looks with three changed copies each, then made samples; now | empty | mask | truth."""
    from tools.comparator import dataset, describe, made as pool, videos
    table, looks = dataset.load_wide('learn')
    rng = np.random.default_rng(7)
    show = lambda s: np.hstack([s[name] for name in ('now', 'empty', 'mask', 'truth')])  # noqa: E731
    lines = []
    for answer in (1, 0, -1):
        for i in rng.choice(np.flatnonzero(table['answer'] == answer), 4, replace=False):
            copies = describe.copies_of(looks[i], describe.layers_of(table, i, looks[i]), bool(table['night'][i]), int(i), 4, {'wider': wider})
            lines.append(np.hstack([show(each) for each in copies]))
    found, pictures = pool.build(80, table, looks, pool.sprites(), rng)
    order = np.argsort(found['kind'], kind='stable')
    for begin in range(0, 80, 4):
        lines.append(np.hstack([show({name: p.middle(pictures[name][i], wider, name in ('mask', 'truth')) for name in NAMES})
                                for i in order[begin:begin + 4]]))
    print('made, line by line:', [found['kind'][order[b:b + 4]].tolist() for b in range(0, 80, 4)])
    folder = videos.ROOT / 'screenshots' / 's20'
    folder.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(folder / 'changes_{}.png'.format(wider)), np.vstack(lines))


if __name__ == '__main__':
    sheet(float(sys.argv[1]) if len(sys.argv) > 1 else p.WIDER)
