"""Clips made from the user's own frames (S15 D): a hand with its shadow on a glossy table, the shadow alone, a person who
walks, stands, or is there from the start, soft shade and a reflection around them.

    folder = session_folder()                       # screenshots/session19, None when it is not there (it is never committed)
    frames, truth, info = clip('hand', 0, folder)   # BGR 704x576 at 16 fps; truth: the object's box per frame or None

The pictures show the user's room: they are read from that folder, kept in memory and written nowhere.
Only frames of one camera position are compared. Everything moves with half a frame of exposure blur, noise (sigma 2.5) and
goes through H.264 at 512 kbit/s, as the camera sends it.
"""

import functools
import io
import os
from pathlib import Path

import cv2
import numpy as np

FPS = 16
WIDTH, HEIGHT = 704, 576
WARMUP_S = 3.5
TABLE_EDGE = 392                        # px from the top: the shadow of the hand lies on the table below it
KINDS = {'hand': 9, 'shadow': 6, 'person': 9, 'soft': 3, 'stands': 3, 'at_start': 3}
SPEEDS = (110.0, 200.0, 320.0)          # px/s
FOLDER_ENV = 'FRAMEGUARD_SESSION19'
NEEDED = ('181447', '181502', '181525', '182153', '182154', '182156', '182201')


def session_folder():
    folder = Path(os.environ.get(FOLDER_ENV) or Path(__file__).resolve().parents[1] / 'screenshots' / 'session19')
    return folder if all(list(folder.glob('*_{}_*_full.jpg'.format(name))) for name in NEEDED) else None


@functools.lru_cache(maxsize=None)
def frame(folder, name):
    path = sorted(Path(folder).glob('*_{}_*_full.jpg'.format(name)))[0]
    return cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)


def _cut_out(picture, scene, limit=28, below=HEIGHT):
    """(alpha 0..1, box): the largest closed area that differs from the empty scene."""
    diff = cv2.absdiff(cv2.GaussianBlur(picture, (5, 5), 0), cv2.GaussianBlur(scene, (5, 5), 0)).max(2)
    mask = (diff > limit).astype(np.uint8)
    mask[below:] = 0
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((21, 21), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    _count, labels, stats, _centres = cv2.connectedComponentsWithStats(mask)
    best = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    mask = (labels == best).astype(np.uint8)
    outline, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    mask = cv2.drawContours(np.zeros_like(mask), outline, -1, 1, -1)
    x, y, w, h = cv2.boundingRect(mask)
    return cv2.GaussianBlur(mask.astype(np.float32), (3, 3), 0), (x, y, x + w, y + h)


@functools.lru_cache(maxsize=None)
def parts(folder):
    table = frame(folder, '181447')
    out = {'table': table}
    for number, name in enumerate(('181502', '181525')):
        picture = frame(folder, name)
        out['hand{}'.format(number)] = (picture, *_cut_out(picture, table, below=TABLE_EDGE))
    now, was = (cv2.GaussianBlur(p.astype(np.float32), (0, 0), 5) for p in (frame(folder, '181502'), table))
    ratio = np.clip((now + 4.0) / (was + 4.0), 0.2, 1.0)
    ratio[:TABLE_EDGE] = 1.0
    ratio[TABLE_EDGE:TABLE_EDGE + 6] = 1.0 - (1.0 - ratio[TABLE_EDGE:TABLE_EDGE + 6]) * np.linspace(0, 1, 6)[:, None, None]
    out['shadow'] = ratio.astype(np.float32)
    room = frame(folder, '182156').copy()
    room[:, 440:] = frame(folder, '182153')[:, 440:]
    out['room'] = room
    picture = frame(folder, '182154')
    out['person'] = (picture, *_cut_out(picture, frame(folder, '182201'), below=430))
    return out


def _shift(picture, dx, dy, border):
    move = np.float32([[1, 0, dx], [0, 1, dy]])
    return cv2.warpAffine(picture, move, (WIDTH, HEIGHT), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                          borderValue=border)


def _smear(picture, length):
    """Exposure of half a frame along the way."""
    size = int(round(abs(length)))
    return picture if size < 2 else cv2.blur(picture, (size, 1))


def _paste(scene, sprite, dx, dy, speed):
    picture, alpha, box = sprite
    blur = speed / FPS / 2.0
    alpha_here = _smear(_shift(alpha, dx, dy, 0), blur)[..., None]
    colour = _smear(_shift(picture.astype(np.float32) * alpha[..., None], dx, dy, (0, 0, 0)), blur)
    x1, y1, x2, y2 = (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)
    inside = max(0.0, x1), max(0.0, y1), min(float(WIDTH), x2), min(float(HEIGHT), y2)
    seen = inside if inside[2] - inside[0] >= 8 and inside[3] - inside[1] >= 8 else None
    return scene * (1.0 - alpha_here) + colour, seen


def _soft_shade(box):
    """Up to 9 % darker around a person, up to 45 % darker below them on the glossy table."""
    x, width = (box[0] + box[2]) / 2.0, box[2] - box[0]
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)
    around = 0.09 * np.exp(-(((xx - x) / (1.3 * width)) ** 2 + ((yy - 0.6 * box[3]) / (0.55 * HEIGHT)) ** 2))
    below = 0.45 * np.exp(-((xx - x) / (0.55 * width)) ** 2) * np.clip((yy - TABLE_EDGE) / 25.0, 0, 1) \
        * np.clip(1.0 - (yy - TABLE_EDGE) / 170.0, 0, 1)
    return (1.0 - around - below)[..., None]


def _way(kind, number):
    """[(dx, moving speed) per frame after the empty start] of the sprite."""
    speed = SPEEDS[number % 3]
    step = speed / FPS
    if kind in ('hand', 'shadow'):
        reach = 420.0
        come = np.arange(-reach, 0.0, step)
        stay = {0: 0.3, 1: 1.0, 2: 2.0}[number // 3]
        way = [(dx, speed) for dx in come] + [(0.0, 0.0)] * int(stay * FPS) + [(dx, speed) for dx in come[::-1]]
        return way + [(-reach, 0.0)] * (2 * FPS)
    left, right = -380.0, 520.0                     # the person of 182154 stands at x 230-350
    across = np.arange(left, right, step)
    if kind == 'at_start':
        place = (0.0, 120.0, -60.0)[number]
        leave = np.arange(place, right, step) if number != 2 else np.arange(place, left, -step)
        return [(place, 0.0)] * (4 * FPS) + [(dx, speed) for dx in leave] + [(1000.0, 0.0)] * (4 * FPS)
    if kind == 'stands':
        half = np.arange(left, 60.0, step)
        rest = np.arange(60.0, right, step)
        return ([(dx, speed) for dx in half] + [(60.0, 0.0)] * (12 * FPS) + [(dx, speed) for dx in rest]
                + [(1000.0, 0.0)] * (3 * FPS))
    if number // 3 == 1:
        across = across[::-1]
    way = [(dx, speed) for dx in across]
    if number // 3 == 2:                            # stops for two seconds on the way
        middle = len(way) // 2
        way = way[:middle] + [(way[middle][0], 0.0)] * (2 * FPS) + way[middle:]
    return way + [(1000.0, 0.0)] * (2 * FPS)


def _encoded(frames):
    """The frames as they come out of a 512 kbit/s H.264 stream."""
    import av
    memory = io.BytesIO()
    with av.open(memory, 'w', format='matroska') as out:
        stream = out.add_stream('libx264', rate=FPS)
        stream.width, stream.height, stream.pix_fmt = WIDTH, HEIGHT, 'yuv420p'
        stream.bit_rate = 512000
        stream.options = {'preset': 'veryfast', 'tune': 'zerolatency', 'g': str(FPS * 2), 'maxrate': '512k',
                          'bufsize': '512k'}
        for picture in frames:
            out.mux(stream.encode(av.VideoFrame.from_ndarray(picture, format='bgr24')))
        out.mux(stream.encode())
    memory.seek(0)
    with av.open(memory) as back:
        return [picture.to_ndarray(format='bgr24') for picture in back.decode(video=0)]


def clip(kind, number, folder):
    source = parts(str(folder))
    rng = np.random.default_rng([number, sorted(KINDS).index(kind)])
    scene = source['table' if kind in ('hand', 'shadow') else 'room'].astype(np.float32)
    way = _way(kind, number)
    if kind != 'at_start':
        way = [(None, 0.0)] * int(WARMUP_S * FPS) + way
    frames, truth = [], []
    for dx, speed in way:
        picture, box = scene, None
        if dx is not None and kind in ('hand', 'shadow'):
            weight = 1.0 if kind == 'hand' or number < 3 else 0.7
            shade = _smear(_shift(source['shadow'], dx, 0.0, (1, 1, 1)), speed / FPS / 2.0)
            picture = picture * (1.0 - weight * (1.0 - shade))
            if kind == 'hand':
                picture, box = _paste(picture, source['hand{}'.format(number % 2)], dx, 0.0, speed)
        elif dx is not None:
            sprite = source['person']
            if kind == 'soft' and dx < WIDTH:
                here = sprite[2][0] + dx, sprite[2][1], sprite[2][2] + dx, sprite[2][3]
                picture = picture * _soft_shade(here)
            picture, box = _paste(picture, sprite, dx, 0.0, speed)
        frames.append(np.clip(picture + rng.normal(0.0, 2.5, picture.shape), 0, 255).astype(np.uint8))
        truth.append(box)
    return _encoded(frames), truth, {'name': '{}_{}'.format(kind, number), 'kind': kind, 'seed': number, 'fps': FPS}
