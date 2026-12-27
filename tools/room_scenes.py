"""Clips made from the user's own pictures of 2026-12-26 (S16): the light switched on and off, arms at the edge of the picture,
small people far away on the street.

    folder = room_folder()                          # screenshots/session20, None when it is not there (never committed)
    frames, truth, info = clip('light', 0, folder)  # BGR 704x576 at 16 fps; truth: the object's box per frame or None

The street is a recording in logs/robot (its last part of the name in ``STREET``), the people are datasets/sprites. The pictures
show the user's room and street: they are read from those folders, kept in memory and written nowhere. Noise (sigma 2.5) and
H.264 at 512 kbit/s as in tools.session_scenes. The clock of the camera is painted over.
"""

import functools
import json
import os
from pathlib import Path

import cv2
import numpy as np

from tools import session_scenes
from tools.session_scenes import FPS, HEIGHT, WIDTH, frame

FOLDER_ENV = 'FRAMEGUARD_SESSION20'
NEEDED = ('131402', '131444', '131534', '131718', '131837', '131937')
KINDS = {'light': 20, 'edge': 24, 'small': 18}
START_S = 4.0                                       # empty: the detector learns the scene
SWITCH_FRAMES = (1, 2, 4)
ARMS = {'131402': (90, 160), '131444': (90, 160), '131534': (110, 230)}        # rows the arm is in; below it its shadow


ROOT = Path(__file__).resolve().parents[1]
STREET = '2026-12-26_12-13-25_*.mkv'                                          # logs/robot, 58 min of one camera
STREET_PART = np.s_[:, 216:1064]                                              # the picture without the black sides
WALKERS = ('validation/baseline_PETS2006_3', 'validation/baseline_PETS2006_7', 'tune/shadow_backdoor_37')
ROAD = ((0, 382), (110, 396), (236, 416), (402, 424), (526, 416), (704, 392))      # the feet, at 704x576
BUSH, VAN = 153, 540                                                          # its right side, its left side


def ready(kind):
    """The pictures this kind of clip is made of are on this PC."""
    if kind == 'small':
        return street() is not None and all((ROOT / 'datasets' / 'sprites' / name).is_dir() for name in WALKERS)
    return room_folder() is not None


def street():
    return next(iter((ROOT / 'logs' / 'robot').glob(STREET)), None)


def street_frames(start_s, count, step=1):
    """``count`` pictures of the empty street, 704x576; the program's plate and the camera's clock are painted over."""
    import av
    out = []
    with av.open(str(street())) as video:
        stream = video.streams.video[0]
        video.seek(int(start_s / stream.time_base), stream=stream)
        for number, picture in enumerate(video.decode(stream)):
            if number % step:
                continue
            picture = cv2.resize(picture.to_ndarray(format='bgr24')[STREET_PART], (WIDTH, HEIGHT), interpolation=cv2.INTER_AREA)
            picture[498:568, 6:556] = (60, 70, 60)
            picture[20:44, 520:690] = (230, 230, 210)
            out.append(picture)
            if len(out) == count:
                break
    return out


@functools.lru_cache(maxsize=None)
def _walker(name):
    """([(BGR, alpha), ...] of one gait cycle, walks to the right)."""
    folder = ROOT / 'datasets' / 'sprites' / name
    steps = [cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_UNCHANGED) for path in sorted(folder.glob('f*.png'))]
    return [(step[..., :3], step[..., 3]) for step in steps], json.loads((folder / 'meta.json').read_text('utf-8'))['dx'] > 0


def _small(number, _source, _rng):
    """Somebody 12 or 16 px high (at 320 px) walks over the street: from the edge, from behind the bush, from behind the van."""
    steps, to_right = _walker(WALKERS[number % 3])
    begins, height = ('edge', 'bush', 'van')[number // 3 % 3], (12, 16)[number // 9]
    tall = height * WIDTH / 320.0
    way = -1 if begins == 'van' else 1
    start = {'edge': -4.0, 'bush': BUSH - 10.0, 'van': VAN + 10.0}[begins]
    begin, speed = int(START_S * FPS), 0.8 * tall                              # 1.4 m/s of somebody 1.75 m high
    pictures, truth = [], []
    for index, picture in enumerate(street_frames(90 + 170 * number, begin + 13 * FPS)):
        if index < begin:
            pictures.append(picture)
            truth.append(None)
            continue
        colour, alpha = steps[(index - begin) % len(steps)]
        if to_right != (way > 0):
            colour, alpha = colour[:, ::-1], alpha[:, ::-1]
        size = max(3, int(round(colour.shape[1] * tall / colour.shape[0]))), int(round(tall))
        alpha = cv2.resize(alpha.astype(np.float32) / 255.0, size, interpolation=cv2.INTER_AREA)
        colour = cv2.resize(colour.astype(np.float32), size, interpolation=cv2.INTER_AREA)
        middle = start + way * speed * (index - begin) / FPS
        x, y = int(round(middle - size[0] / 2)), int(round(np.interp(middle, *zip(*ROAD)))) - size[1]
        left = max(0, x, BUSH if begins == 'bush' else 0)
        right = min(WIDTH, x + size[0], VAN if begins == 'van' else WIDTH)
        if right - left >= 0.5 * size[0]:
            at, part = np.s_[y:y + size[1], left:right], np.s_[:, left - x:right - x]
            share = alpha[part][..., None]
            picture[at] = np.clip(picture[at] * (1.0 - share) + colour[part] * share, 0, 255).astype(np.uint8)
            truth.append((float(left), float(y), float(right), float(y + size[1])))
        else:
            truth.append(None)
        pictures.append(picture)
    return pictures, truth, {'walker': number % 3, 'from': begins, 'height': height}


def room_folder():
    folder = Path(os.environ.get(FOLDER_ENV) or ROOT / 'screenshots' / 'session20')
    return folder if all(list(folder.glob('*_{}_*_full.jpg'.format(name))) for name in NEEDED) else None


@functools.lru_cache(maxsize=None)
def parts(folder):
    room = frame(folder, '131937').copy()
    lit = frame(folder, '131718').copy()
    clock = np.s_[18:46, 520:690]
    for picture in (room, lit):
        picture[clock] = np.median(picture[50:60, 520:690], axis=(0, 1))
    now, was = (cv2.GaussianBlur(p.astype(np.float32), (0, 0), 2) for p in (lit, room))
    lamp = np.clip((now + 4.0) / (was + 4.0), 0.3, 3.0)
    lamp[:, :WIDTH // 10] = lamp[:, WIDTH // 10:WIDTH // 5][:, ::-1][:, :WIDTH // 10]        # somebody stands there
    out = {'room': room.astype(np.float32), 'lamp': lamp.astype(np.float32)}
    person = frame(folder, '131837')
    out['person'] = (person, *session_scenes._cut_out(person, frame(folder, '131718'), limit=40, below=470))
    for name in ARMS:
        picture, room_then = frame(folder, name), frame(folder, '131937')
        out[name] = (picture, *_arm(picture, room_then, *ARMS[name]))
    return out


def _arm(picture, room, top, below):
    """(alpha, box) of the arm at the left edge."""
    masked = picture.copy()
    masked[:, 150:] = room[:, 150:]
    masked[:top] = room[:top]
    return session_scenes._cut_out(masked, room, limit=30, below=below)


def _lamps(number, lamp):
    """[(kind, gain of the picture when lit)]: his lamp, a dark room, a lamp for the right side only."""
    kind = ('lamp', 'lamp', 'lamp', 'dark', 'side')[number % 5]
    if kind == 'dark':
        return kind, np.full_like(lamp, 1.0 / 3.2)                  # «switched» = the light goes out
    if kind == 'side':
        side = np.clip((np.arange(WIDTH, dtype=np.float32) - WIDTH * 0.35) / (WIDTH * 0.2), 0, 1)[None, :, None]
        return kind, 1.0 + (np.maximum(lamp, 1.45) - 1.0) * side
    return kind, lamp


def _light(number, source, rng):
    """Two switches, 7 s apart; 8 of the 20 clips have a person who enters 1.5 s after the first one."""
    kind, lit = _lamps(number, source['lamp'])
    over = (0.15, 0.35)[number % 2]                                 # the camera's exposure overshoots, back in 0.3 s
    length = SWITCH_FRAMES[number % 3]
    start_lit = number % 4 >= 2                                     # off first, or on first
    with_person = number % 5 in (0, 3)
    at = [int(START_S * FPS) + 8, int(START_S * FPS) + 8 + 7 * FPS]
    count = at[1] + 5 * FPS
    share, state = np.zeros(count), 0.0
    extra = np.ones(count)
    for moment, target in zip(at, (1.0, 0.0)):
        share[moment:moment + length] = np.linspace(state, target, length + 1)[1:]
        share[moment + length:] = target
        fade = int(0.3 * FPS)
        extra[moment:moment + fade] = 1.0 + over * (1 if target else -1) * np.linspace(1.0, 0.0, fade, endpoint=False)
        state = target
    if start_lit:
        share = 1.0 - share
    enters, speed = at[0] + int(1.5 * FPS), 150.0
    pictures, truth = [], []
    for index in range(count):
        picture, box = source['room'], None
        if with_person and index >= enters:
            x1, _y1, x2, _y2 = source['person'][2]
            dx = WIDTH - x1 - (index - enters) * speed / FPS       # from the right edge to the left, out of the picture
            if dx + x2 > 0:
                picture, box = session_scenes._paste(picture, source['person'], dx, 0.0, speed)
        light = (1.0 + share[index] * (lit - 1.0)) * extra[index]
        pictures.append(np.clip(picture * light + rng.normal(0.0, 2.5, picture.shape), 0, 255).astype(np.uint8))
        truth.append(box)
    return pictures, truth, {'light': kind, 'switches': at, 'person': with_person}


def _edge(number, source, rng):
    """An arm comes in at the edge and stays (in within 0.2 / 0.35 s), or slides down half seen (1.6 / 3 s); both sides."""
    arm, way, right = list(ARMS)[number % 3], number // 3 % 4, number >= 12
    sprite = source[arm]
    if right:
        picture, alpha, (x1, y1, x2, y2) = sprite
        sprite = picture[:, ::-1], alpha[:, ::-1], (WIDTH - x2, y1, WIDTH - x1, y2)
    side = 1 if right else -1
    reach = (sprite[2][2] - sprite[2][0]) + 4.0
    begin = int(START_S * FPS) + 4
    if way < 2:
        moving = max(1, int(round((0.2, 0.35)[way] * FPS)))
        path = [(side * reach * (1.0 - (i + 1) / moving), 0.0, reach / moving * FPS) for i in range(moving)]
        path += [(0.0, 0.0, 0.0)] * int(2.0 * FPS)
        path += [(side * reach * (i + 1) / moving, 0.0, reach / moving * FPS) for i in range(moving)]
    else:
        slide = int(round((1.6, 3.0)[way - 2] * FPS))
        path = [(side * reach * 0.45, -90.0 + 180.0 * i / slide, 0.0) for i in range(slide)]
    path = [(None, 0.0, 0.0)] * begin + path + [(None, 0.0, 0.0)] * (2 * FPS)
    pictures, truth = [], []
    for dx, dy, speed in path:
        picture, box = source['room'], None
        if dx is not None:
            picture, box = session_scenes._paste(picture, sprite, dx, dy, speed)
        pictures.append(np.clip(picture + rng.normal(0.0, 2.5, picture.shape), 0, 255).astype(np.uint8))
        truth.append(box)
    return pictures, truth, {'arm': arm, 'way': ('in 0.2 s', 'in 0.35 s', 'slides 1.6 s', 'slides 3 s')[way],
                             'side': 'right' if right else 'left'}


def clip(kind, number, folder):
    rng = np.random.default_rng([number, {'edge': 0, 'light': 1, 'small': 2}[kind], 16])
    make = {'light': _light, 'edge': _edge, 'small': _small}[kind]
    pictures, truth, info = make(number, None if kind == 'small' else parts(str(folder)), rng)
    return session_scenes._encoded(pictures), truth, dict(info, name='{}_{}'.format(kind, number), kind=kind, seed=number, fps=FPS)
