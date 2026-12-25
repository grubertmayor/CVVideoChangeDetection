"""Short clips of what must alert at once (a hand of 1/8-1/10 of the picture) and of what must not (sun and shadow), S14.

Everything is drawn at the processing size, 320x240, with noise (sigma 3), motion blur and JPEG 60.

    frames, truth, info = hand('in025', side='top', place='street', seed=0, fps=16)
    # truth: per frame (x1, y1, x2, y2) of the hand inside the picture, or None
    frames, info = light('patch', factor=0.5, seed=0)         # nothing but light changes: every alert is a false one
"""

import math

import cv2
import numpy as np

WIDTH, HEIGHT = 320, 240
EMPTY_S = 3.5                          # background only: the warm-up (30 frames) and a margin
HAND_LENGTH = 130
WAYS = ('in025', 'in050', 'in100', 'in_out', 'in_stay_out', 'wave', 'sideways')
SIDES, PLACES = ('top', 'left'), ('street', 'room')
LIGHTS, FACTORS = ('patch', 'edge', 'walker', 'trees'), (0.5, 0.7, 1.5)
SKIN, WALL = (118.0, 146.0, 190.0), (112.0, 120.0, 126.0)      # 156 and 121 levels of gray


def _noise(rng, cell, strength, size=(HEIGHT, WIDTH)):
    small = rng.normal(0.0, 1.0, (size[0] // cell + 2, size[1] // cell + 2)).astype(np.float32)
    return strength * cv2.resize(small, (size[1], size[0]), interpolation=cv2.INTER_CUBIC)


def street(seed=0):
    """A house wall with windows, a pavement and asphalt, a hedge: textured everywhere, as a street camera sees it."""
    rng = np.random.default_rng([seed, 77])
    picture = np.zeros((HEIGHT, WIDTH, 3), np.float32)
    picture[:] = (112, 118, 122)                                         # asphalt
    picture += (_noise(rng, 2, 7) + _noise(rng, 5, 7) + _noise(rng, 40, 9))[..., None]
    horizon = 92
    wall = np.full((horizon, WIDTH, 3), (105, 128, 158), np.float32) + _noise(rng, 3, 6, (horizon, WIDTH))[..., None]
    for row, y in enumerate(range(0, horizon, 7)):
        wall[y:y + 1] -= 26
        for x in range((row % 2) * 8, WIDTH, 16):
            wall[y:y + 7, x:x + 1] -= 20
    for x in (26, 104, 186, 262):
        cv2.rectangle(wall, (x, 18), (x + 34, 62), (74, 66, 60), -1)
        cv2.rectangle(wall, (x, 18), (x + 34, 62), (196, 200, 202), 2)
        cv2.line(wall, (x + 17, 18), (x + 17, 62), (196, 200, 202), 1)
    picture[:horizon] = wall
    picture[horizon:horizon + 24] = np.float32((150, 158, 162)) + _noise(rng, 3, 6, (24, WIDTH))[..., None]
    for x in range(0, WIDTH, 26):
        picture[horizon:horizon + 24, x:x + 1] -= 30
    picture[horizon + 24:horizon + 26] = (86, 90, 92)
    hedge = np.zeros((HEIGHT, WIDTH), np.uint8)
    cv2.ellipse(hedge, (300, 118), (52, 34), 0, 0, 360, 255, -1)
    leaves = np.float32((52, 92, 66)) + (_noise(rng, 3, 20) + _noise(rng, 7, 14))[..., None]
    picture[hedge > 0] = leaves[hedge > 0]
    for x in range(-40, WIDTH, 70):                                      # lane marks
        cv2.line(picture, (x, 206), (x + 34, 200), (196, 200, 202), 3, cv2.LINE_AA)
    return np.clip(cv2.GaussianBlur(picture, (3, 3), 0), 4, 250)


def room(seed=0):
    """A plain wall, a little darker to one side, a skirting board: nearly no texture."""
    rng = np.random.default_rng([seed, 78])
    shade = np.linspace(1.04, 0.92, WIDTH, dtype=np.float32)[None, :, None]
    picture = np.float32(WALL)[None, None] * shade * np.ones((HEIGHT, 1, 1), np.float32) + _noise(rng, 60, 2)[..., None]
    picture[214:218] -= 45
    picture[218:] = np.float32((96, 118, 142)) + _noise(rng, 5, 3, (HEIGHT - 218, WIDTH))[..., None]
    return np.clip(picture, 4, 250)


BACKGROUNDS = {'street': street, 'room': room}


def _camera(rng, picture):
    noisy = np.clip(picture + rng.normal(0.0, 3.0, picture.shape), 0, 255).astype(np.uint8)
    return cv2.imdecode(cv2.imencode('.jpg', noisy, [cv2.IMWRITE_JPEG_QUALITY, 60])[1], cv2.IMREAD_COLOR)


def _reach(way, t):
    """(share of the length inside the picture, sideways shift in px) ``t`` seconds after the hand starts; None: gone."""
    if way.startswith('in') and way[2:].isdigit():
        return min(1.0, t / (int(way[2:]) / 100.0)), 0.0
    if way == 'in_out':
        return (None if t >= 0.6 else (1.0 - abs(t - 0.3) / 0.3, 0.0))
    if way == 'in_stay_out':
        return (None if t >= 1.5 else (min(1.0, t / 0.5, (1.5 - t) / 0.5), 0.0))
    if way == 'wave':
        return min(1.0, t / 0.5), 28.0 * math.sin(2 * math.pi * max(0.0, t - 0.5))
    return min(1.0, t / 0.5), 60.0 * min(max(0.0, t - 0.5), 1.6)          # sideways


HAND_LOOKS = {'usual': (SKIN, (88.0, 74.0, 66.0)), 'dark': ((60.0, 52.0, 48.0), (38.0, 34.0, 32.0)),
              'bright': ((205.0, 222.0, 240.0), (190.0, 188.0, 186.0)),
              # as bright as the wall, only the colour differs
              'same_gray': ((84.0, 112.0, 158.0), (150.0, 117.0, 108.0))}


def _hand_layer(width, colours):
    """(colour, alpha) of a hand that hangs from the top: sleeve above, rounded end below."""
    colour = np.zeros((HAND_LENGTH, width, 3), np.float32)
    colour[:] = colours[0]
    colour[:int(HAND_LENGTH * 0.42)] = colours[1]
    shade = 1.0 - 0.10 * np.abs(np.linspace(-1, 1, width, dtype=np.float32)) ** 2
    colour *= shade[None, :, None]
    alpha = np.zeros((HAND_LENGTH, width), np.uint8)
    radius = width // 2
    cv2.rectangle(alpha, (0, 0), (width - 1, HAND_LENGTH - radius), 255, -1)
    cv2.circle(alpha, (radius, HAND_LENGTH - radius - 1), radius, 255, -1, cv2.LINE_AA)
    return colour, alpha.astype(np.float32) / 255.0


def _put(picture, colour, alpha, along, across, side):
    """The layer pushed ``along`` px into the picture from ``side``, ``across`` px from the corner; its box or None."""
    along = min(int(round(along)), HAND_LENGTH)
    if along <= 0:
        return None
    colour, alpha = colour[HAND_LENGTH - along:], alpha[HAND_LENGTH - along:]
    if side in ('left', 'right'):
        colour, alpha = colour.transpose(1, 0, 2), alpha.T
    if side in ('right', 'bottom'):
        colour, alpha = (colour[:, ::-1], alpha[:, ::-1]) if side == 'right' else (colour[::-1], alpha[::-1])
    h, w = alpha.shape
    across = int(round(across))
    x, y = {'top': (across, 0), 'bottom': (across, HEIGHT - h), 'left': (0, across), 'right': (WIDTH - w, across)}[side]
    x1, y1, x2, y2 = max(x, 0), max(y, 0), min(x + w, WIDTH), min(y + h, HEIGHT)
    if x2 <= x1 or y2 <= y1:
        return None
    a = alpha[y1 - y:y2 - y, x1 - x:x2 - x, None]
    part = picture[y1:y2, x1:x2]
    part += a * (colour[y1 - y:y2 - y, x1 - x:x2 - x] - part)
    return x1, y1, x2, y2


def hand(way, side='top', place='street', seed=0, fps=16, look='usual', background=None, after_s=3.0,
         empty_s=EMPTY_S):
    """One hand; ``background``: another picture (320x240 BGR) instead of the drawn place."""
    rng = np.random.default_rng([seed, WAYS.index(way), len(side), len(place), len(look)])
    still = BACKGROUNDS[place](seed) if background is None else background.astype(np.float32)
    width = int(rng.integers(55, 81))
    room_across = (WIDTH if side in ('top', 'bottom') else HEIGHT) - width
    across = float(rng.uniform(0.2, 0.6)) * room_across
    colour, alpha = _hand_layer(width, HAND_LOOKS[look])
    frames, truth = [], []
    for index in range(int(round((empty_s + after_s) * fps))):
        picture, box = still.copy(), None
        start = index / fps - empty_s
        if start >= 0:
            blurred = np.zeros_like(picture)
            for step in range(4):                                        # the shutter is open for half a frame
                layer = still.copy()
                state = _reach(way, start + step / 8.0 / fps)
                if state is not None:
                    box = _put(layer, colour, alpha, state[0] * HAND_LENGTH, across + state[1], side) or box
                blurred += layer / 4.0
            picture = blurred
        frames.append(_camera(rng, picture))
        truth.append(box)
    return frames, truth, {'name': 'hand_{}_{}_{}_{}'.format(way, side, place, look), 'seed': seed, 'fps': fps,
                           'start': empty_s}


def _person_shadow(height, phase):
    """A lying silhouette: legs at the bottom, stretched and slanted as an evening shadow."""
    mask = np.zeros((HEIGHT, 160), np.float32)
    foot, lean = HEIGHT - 30, 0.55
    swing = 0.10 * height * math.sin(phase)
    at = lambda up, side=0.0: (int(40 + lean * up * height + side), int(foot - up * height))      # noqa: E731
    for way in (-1, 1):
        cv2.line(mask, at(0.0, way * swing), at(0.48), 1.0, max(3, int(0.10 * height)), cv2.LINE_AA)
    cv2.line(mask, at(0.45), at(0.80), 1.0, max(5, int(0.21 * height)), cv2.LINE_AA)
    cv2.circle(mask, at(0.92), max(3, int(0.075 * height)), 1.0, -1, cv2.LINE_AA)
    return mask


def _light_mask(kind, t, art):
    """How much of the light change each pixel gets, 0..1, ``t`` seconds after the change starts."""
    if kind == 'patch':
        strength = min(1.0, max(0.0, t)) if t < 6.0 else max(0.0, 7.0 - t)
        return art['patch'] * strength
    if kind == 'edge':                                                   # to the middle, stays, goes back
        reach = 60.0 * t if t < 3.2 else (192.0 if t < 8.2 else 192.0 - 60.0 * (t - 8.2))
        xx = np.arange(WIDTH, dtype=np.float32)[None, :] + 0.35 * np.arange(HEIGHT, dtype=np.float32)[:, None] - 84.0
        return np.clip((reach - xx) / 5.0, 0.0, 1.0) if reach > -90 else np.zeros((HEIGHT, WIDTH), np.float32)
    if kind == 'walker':
        out = np.zeros((HEIGHT, WIDTH + 320), np.float32)
        x = int(round(44.0 * t))
        if 0 <= x <= WIDTH + 160:
            out[:, x:x + 160] = _person_shadow(118.0, 2 * math.pi * 1.0 * t)
        return cv2.GaussianBlur(out[:, 160:160 + WIDTH], (5, 5), 0)
    dx = 11.0 * math.sin(2 * math.pi * t / 2.3) + 5.0 * math.sin(2 * math.pi * t / 0.9 + 1.0)
    dy = 4.0 * math.sin(2 * math.pi * t / 1.7)
    moved = cv2.warpAffine(art['trees'], np.float32([[1, 0, dx], [0, 1, dy]]), (WIDTH, HEIGHT))
    return moved * min(1.0, max(0.0, t) / 1.5)


def light(kind, factor=0.5, seed=0, fps=16, place='street', background=None, seconds=14.0):
    """A street with nothing but light: ``factor`` < 1 a shadow (slightly bluer), > 1 the sun (slightly warmer)."""
    rng = np.random.default_rng([seed, LIGHTS.index(kind), int(factor * 10), 5])
    still = BACKGROUNDS[place](seed) if background is None else background.astype(np.float32)
    patch = np.zeros((HEIGHT, WIDTH), np.float32)
    cx, cy = int(rng.integers(90, 230)), int(rng.integers(90, 170))
    cv2.fillPoly(patch, [np.int32([(cx - 52, cy - 34), (cx + 40, cy - 44), (cx + 58, cy + 30), (cx - 30, cy + 44)])], 1.0)
    crown = _noise(rng, 14, 1.0) + _noise(rng, 30, 0.9)
    crown[:70] = -3.0
    art = {'patch': cv2.GaussianBlur(patch, (7, 7), 0),
           'trees': cv2.GaussianBlur((crown > 0.75).astype(np.float32), (7, 7), 0)}
    tint = np.float32((1.05, 1.0, 0.95) if factor < 1 else (0.96, 1.0, 1.04))
    frames = []
    for index in range(int(round((EMPTY_S + seconds) * fps))):
        t = index / fps - EMPTY_S
        picture = still
        if t >= 0:
            picture = still * (1.0 + _light_mask(kind, t, art)[..., None] * (factor * tint - 1.0))
        frames.append(_camera(rng, picture))
    return frames, {'name': 'light_{}_{}_{}'.format(kind, factor, place), 'seed': seed, 'fps': fps, 'start': EMPTY_S}


def hand_clips(fps=16):
    """The 56 clips of the acceptance: (name, arguments of ``hand``)."""
    return [dict(way=way, side=side, place=place, seed=seed, fps=fps)
            for place in PLACES for side in SIDES for way in WAYS for seed in (0, 1)]


def light_clips(fps=16, place='street'):
    """The 24 clips of light changes."""
    return [dict(kind=kind, factor=factor, seed=seed, fps=fps, place=place)
            for kind in LIGHTS for factor in FACTORS for seed in (0, 1)]
