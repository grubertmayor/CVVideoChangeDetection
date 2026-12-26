"""Clips made from the user's own frames of 2026-12-26 (S16): the light switched on and off, arms at the edge of the picture.

    folder = room_folder()                          # screenshots/session20, None when it is not there (never committed)
    frames, truth, info = clip('light', 0, folder)  # BGR 704x576 at 16 fps; truth: the object's box per frame or None

The pictures show the user's room: they are read from that folder, kept in memory and written nowhere. Noise (sigma 2.5) and
H.264 at 512 kbit/s as in tools.session_scenes. The clock of the camera is painted over.
"""

import functools
import os
from pathlib import Path

import cv2
import numpy as np

from tools import session_scenes
from tools.session_scenes import FPS, HEIGHT, WIDTH, frame

FOLDER_ENV = 'FRAMEGUARD_SESSION20'
NEEDED = ('131402', '131444', '131534', '131718', '131837', '131937')
KINDS = {'light': 20, 'edge': 24}
START_S = 4.0                                       # empty: the detector learns the scene
SWITCH_FRAMES = (1, 2, 4)
ARMS = {'131402': (90, 160), '131444': (90, 160), '131534': (110, 230)}        # rows the arm is in; below it its shadow


def room_folder():
    folder = Path(os.environ.get(FOLDER_ENV) or Path(__file__).resolve().parents[1] / 'screenshots' / 'session20')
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
    rng = np.random.default_rng([number, sorted(KINDS).index(kind), 16])
    pictures, truth, info = (_light if kind == 'light' else _edge)(number, parts(str(folder)), rng)
    return session_scenes._encoded(pictures), truth, dict(info, name='{}_{}'.format(kind, number), kind=kind, seed=number, fps=FPS)
