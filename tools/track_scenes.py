"""Synthetic scenes with known truth for the tracker acceptance (S13 T8): people and cars in every direction, things that
only sway, flicker or shine, an occluder, brightness changes.

A pinhole camera 1.2 m above the ground, focal length 554 px at 640 px width, horizon at y = 200; person 1.7 m, car 1.5 m.
Even seeds have a textured background, odd ones a plain one; noise sigma 3; H.264 at 512 kbit/s, 16 fps, so the detector
sees what a weak camera link leaves.

    frames, truth, info = track_scenes.scene('person_across_1.4', seed=0)
    # frames: BGR images; truth: one list per frame of (object number, x1, y1, x2, y2, visible share)
"""
import math

import cv2
import numpy as np

WIDTH, HEIGHT, FPS = 640, 480, 16
FOCAL, CAMERA_HEIGHT, HORIZON = 554.0, 1.2, 200.0
EMPTY_S = 3.5                         # background only first: the model's warm-up (30 frames) and a margin
PERSON, CAR = (0.55, 1.7), (4.2, 1.5)             # width across, height; metres
CAR_FRONT = (1.8, 1.5)

# name: (body, start (x, z) in metres, velocity (vx, vz) in m/s, limit in s from the first visible frame)
MOVERS = {
    'person_across_0.5': (PERSON, (-5.6, 9.0), (0.5, 0.0), 1.6),
    'person_across_1.4': (PERSON, (-5.6, 9.0), (1.4, 0.0), 0.7),
    'person_across_4': (PERSON, (-5.6, 9.0), (4.0, 0.0), None),
    'person_towards_0.7': (PERSON, (0.4, 12.0), (0.0, -0.7), None),
    'person_towards_1.4': (PERSON, (0.4, 12.0), (0.0, -1.4), 3.5),
    'person_towards_4': (PERSON, (0.4, 20.0), (0.0, -4.0), None),
    'person_away_1.4': (PERSON, (0.4, 4.0), (0.0, 1.4), 1.0),
    'person_diagonal': (PERSON, (-4.0, 10.0), (1.0, -1.0), None),
    'car_across_10': (CAR, (-11.5, 16.0), (10 / 3.6, 0.0), 0.3),
    'car_across_50': (CAR, (-11.5, 16.0), (50 / 3.6, 0.0), 0.3),
    'car_across_90': (CAR, (-17.0, 25.0), (90 / 3.6, 0.0), 0.3),
    'car_towards_20': (CAR_FRONT, (1.0, 35.0), (0.0, -20 / 3.6), None),
    'car_towards_50': (CAR_FRONT, (1.0, 60.0), (0.0, -50 / 3.6), 2.0),
}
POSITIVE = tuple(MOVERS) + ('person_top_down',)
NEGATIVE = ('bushes_0.7', 'bushes_1.5', 'bushes_3', 'flicker', 'shake', 'light')
# T5 / T6: the box must stay: a pole in the way, a second object where the first was lost, exposure steps and ramps
SPECIAL = ('person_behind_pole', 'second_after_first', 'brightness_steps', 'brightness_ramps', 'person_through_bush')
NEGATIVE_S = 20.0


def _background(rng, textured):
    ramp = np.linspace(150, 95, HEIGHT, dtype=np.float32)[:, None, None]
    picture = np.repeat(np.repeat(ramp, WIDTH, axis=1), 3, axis=2) * np.array([1.05, 1.0, 0.92], np.float32)
    if textured:
        for size, strength in ((8, 16.0), (32, 22.0), (90, 18.0)):
            noise = rng.normal(0.0, 1.0, (HEIGHT // size + 2, WIDTH // size + 2, 1)).astype(np.float32)
            picture += strength * cv2.resize(noise, (WIDTH, HEIGHT), interpolation=cv2.INTER_CUBIC)[..., None]
    return np.clip(picture, 5, 250)


def _shade(rng):
    """A colour that differs from the background's 95..150 in either direction, not the same everywhere."""
    base = float(rng.choice([45.0, 70.0, 185.0, 215.0]))
    return np.clip(base + rng.normal(0, 14, 3), 15, 240)


def _person(picture, box, colours, phase):
    x1, y1, x2, y2 = box
    w, h, cx = x2 - x1, y2 - y1, (x1 + x2) / 2
    top, trousers, skin = colours
    hip, swing = y1 + 0.52 * h, 0.28 * w * math.sin(phase)
    leg = max(1, int(round(0.26 * w)))
    for side in (-1, 1):
        cv2.line(picture, (int(cx + side * 0.12 * w), int(hip)), (int(cx + side * swing), int(y2 - leg / 2)),
                 trousers.tolist(), leg, cv2.LINE_AA)
    cv2.ellipse(picture, (int(cx), int(y1 + 0.36 * h)), (max(1, int(0.36 * w)), max(1, int(0.21 * h))), 0, 0, 360,
                top.tolist(), -1, cv2.LINE_AA)
    cv2.circle(picture, (int(cx), int(y1 + 0.085 * h)), max(1, int(0.08 * h)), skin.tolist(), -1, cv2.LINE_AA)


def _car(picture, box, colours):
    x1, y1, x2, y2 = (int(round(v)) for v in box)
    w, h = x2 - x1, y2 - y1
    body, glass, dark = colours
    cv2.rectangle(picture, (x1, y1 + int(0.42 * h)), (x2, y2 - int(0.14 * h)), body.tolist(), -1)
    cv2.rectangle(picture, (x1 + int(0.18 * w), y1), (x2 - int(0.18 * w), y1 + int(0.45 * h)), body.tolist(), -1)
    cv2.rectangle(picture, (x1 + int(0.24 * w), y1 + int(0.08 * h)), (x2 - int(0.24 * w), y1 + int(0.4 * h)),
                  glass.tolist(), -1)
    for at in (0.2, 0.8):
        cv2.circle(picture, (int(x1 + at * w), int(y2 - 0.15 * h)), max(1, int(0.15 * h)), dark.tolist(), -1, cv2.LINE_AA)


class _Mover:
    def __init__(self, rng, body, start, velocity, begin=EMPTY_S, end=None):
        self.body, self.start, self.velocity, self.begin, self.end = body, start, velocity, begin, end
        self.colours = tuple(_shade(rng) for _ in range(3))
        self.phase = rng.uniform(0, 6.28)

    def box(self, t):
        """(x1, y1, x2, y2) or None when it is not there (behind the camera, past the picture)."""
        t -= self.begin
        if t < 0 or (self.end is not None and t > self.end):
            return None
        x, z = self.start[0] + self.velocity[0] * t, self.start[1] + self.velocity[1] * t
        if z < 1.6:
            return None
        width, height = self.body[0] * FOCAL / z, self.body[1] * FOCAL / z
        cx, foot = WIDTH / 2 + FOCAL * x / z, HORIZON + FOCAL * CAMERA_HEIGHT / z
        return cx - width / 2, foot - height, cx + width / 2, foot

    def draw(self, picture, t):
        box = self.box(t)
        if box is None or box[2] < 0 or box[0] > WIDTH:
            return
        if self.body is PERSON:
            pace = 2 * math.pi * max(0.6, math.hypot(*self.velocity) / 1.4)
            _person(picture, box, self.colours, self.phase + pace * t)
        else:
            _car(picture, box, self.colours)


class _TopDown(_Mover):
    """Seen from above: 60 px body, 0.5 body per second down the picture, no change of size."""

    def __init__(self, rng):
        super().__init__(rng, CAR_FRONT, (0, 1), (0, 0))

    def box(self, t):
        t -= self.begin
        return None if t < 0 or t > 14 else (300, -60 + 30 * t, 340, 30 * t)


def _visible(box, hidden=None):
    x1, y1, x2, y2 = box
    area = max(1e-6, (x2 - x1) * (y2 - y1))
    cx1, cy1, cx2, cy2 = max(0, x1), max(0, y1), min(WIDTH, x2), min(HEIGHT, y2)
    seen = max(0, cx2 - cx1) * max(0, cy2 - cy1)
    if hidden is not None:
        seen -= max(0, min(cx2, hidden[1]) - max(cx1, hidden[0])) * max(0, cy2 - cy1)
    return max(0.0, seen) / area


def _bush_sprites(rng):
    sprites = []
    for i in range(4):
        w, h = int(rng.integers(50, 90)), 90
        texture = cv2.resize(rng.normal(0, 1, (h // 6, w // 6)).astype(np.float32), (w, h), interpolation=cv2.INTER_CUBIC)
        colour = np.array([60, 95, 65], np.float32) + rng.normal(0, 12, 3).astype(np.float32)
        alpha = np.zeros((h, w), np.float32)
        cv2.ellipse(alpha, (w // 2, h // 2), (w // 2 - 2, h // 2 - 2), 0, 0, 360, 1.0, -1, cv2.LINE_AA)
        sprites.append((colour + 28 * texture[..., None], alpha[..., None], 60 + 145 * i, 200 + int(rng.integers(0, 80)),
                        rng.uniform(0, 6.28)))
    return sprites


def _draw_bushes(picture, sprites, t, period):
    for colour, alpha, x, y, phase in sprites:
        dx = 14 * math.sin(2 * math.pi * t / period + phase) + 5 * math.sin(2 * math.pi * t / 11 + phase)
        h, w = alpha.shape[:2]
        move = np.float32([[1, 0, x + dx], [0, 1, y]])
        mask = cv2.warpAffine(alpha, move, (WIDTH, HEIGHT))[..., None]
        picture += mask * (cv2.warpAffine(colour, move, (WIDTH, HEIGHT)) - picture)


def scene(name, seed=0, codec=True):
    """(frames, truth, info) of one scene; the same name and seed give the same picture."""
    rng = np.random.default_rng([seed, sum(map(ord, name))])
    background = _background(rng, textured=seed % 2 == 0)
    movers, sprites, period, pole = [], None, None, None
    seconds = NEGATIVE_S
    gain = None
    if name in MOVERS:
        body, start, velocity, _limit = MOVERS[name]
        movers = [_Mover(rng, body, start, velocity)]
    elif name == 'person_top_down':
        movers = [_TopDown(rng)]
    elif name == 'person_behind_pole':
        movers, pole = [_Mover(rng, PERSON, (-5.6, 9.0), (0.8, 0.0))], (300, 345)
    elif name == 'second_after_first':          # the first walks behind a wall and stays; another one comes out there
        movers = [_Mover(rng, PERSON, (-5.6, 9.0), (1.4, 0.0), end=3.95),
                  _Mover(rng, PERSON, (0.0, 9.0), (1.4, 0.0), begin=EMPTY_S + 9.0)]
        pole = (290, 350)
    elif name in ('brightness_steps', 'brightness_ramps'):
        movers = [_Mover(rng, PERSON, (-5.6, 9.0), (0.6, 0.0))]
        level = {'t': [0, 7, 7.06, 11, 11.06, 15, 15.06, 60], 'g': [1, 1, 1.2, 1.2, 0.8, 0.8, 1, 1]}
        if name == 'brightness_ramps':
            level = {'t': [0, 6, 8, 10, 13, 15, 60], 'g': [1, 1, 1.2, 1.2, 0.8, 1, 1]}
        gain = lambda t: float(np.interp(t, level['t'], level['g']))      # noqa: E731
    elif name == 'person_through_bush':         # T3: a place that always sways must not hide a person
        sprites, period = _bush_sprites(rng), 1.5
        movers = [_Mover(rng, PERSON, (-5.6, 7.0), (1.4, 0.0), begin=14.0)]
    elif name.startswith('bushes_'):
        sprites, period = _bush_sprites(rng), float(name.split('_')[1])
    if movers:
        last = movers[-1]
        gone = (t for t in np.arange(last.begin + 1, last.begin + 22, 0.25)
                if last.box(t) is None or _visible(last.box(t)) <= 0)
        seconds = float(next(gone, last.begin + 8)) + 0.5            # one that walks away stays in the picture
    noise = rng.normal(0, 3, (HEIGHT + 64, WIDTH + 64, 3)).astype(np.float32)
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)
    frames, truth = [], []
    for index in range(int(seconds * FPS)):
        t = index / FPS
        picture = background.copy()
        if name == 'flicker':
            picture[150:260, 200:330] *= 1.5 if (t * 1.3) % 1.0 < 0.45 else 1.0
        elif name == 'light':
            cx = 320 + 190 * math.sin(2 * math.pi * t / 7)
            picture *= 1 + 0.45 * np.exp(-((xx - cx) ** 2 + (yy - 280) ** 2) / (2 * 55.0 ** 2))[..., None]
        if sprites is not None:
            _draw_bushes(picture, sprites, t, period)
        boxes = []
        for number, mover in enumerate(movers):
            mover.draw(picture, t)
            box = mover.box(t)
            if box is not None and _visible(box, pole) > 0:
                boxes.append((number,) + tuple(float(v) for v in box) + (_visible(box, pole),))
        if pole is not None:
            picture[60:, pole[0]:pole[1]] = background[60:, pole[0]:pole[1]] * 0.55
        if name == 'shake':
            dx, dy = 4 * math.sin(2 * math.pi * t / 0.9), 4 * math.sin(2 * math.pi * t / 1.3 + 1)
            picture = cv2.warpAffine(picture, np.float32([[1, 0, dx], [0, 1, dy]]), (WIDTH, HEIGHT),
                                     borderMode=cv2.BORDER_REPLICATE)
        if gain is not None:
            picture *= gain(t)
        oy, ox = rng.integers(0, 64, 2)
        frames.append(np.clip(picture + noise[oy:oy + HEIGHT, ox:ox + WIDTH], 0, 255).astype(np.uint8))
        truth.append(boxes)
    return (compress(frames) if codec else frames), truth, {
        'name': name, 'seed': seed, 'fps': FPS, 'objects': len(movers), 'negative': not movers,
        'limit': MOVERS[name][3] if name in MOVERS else None}


def compress(frames, bitrate=512_000):
    """The frames after H.264 at a weak link's bitrate."""
    import av

    encoder = av.CodecContext.create('libx264', 'w')
    encoder.width, encoder.height = frames[0].shape[1], frames[0].shape[0]
    encoder.pix_fmt, encoder.bit_rate = 'yuv420p', bitrate
    from fractions import Fraction
    encoder.time_base, encoder.framerate = Fraction(1, FPS), Fraction(FPS, 1)
    encoder.options = {'preset': 'veryfast', 'tune': 'zerolatency', 'g': '32', 'threads': '1'}
    decoder = av.CodecContext.create('h264', 'r')
    out = []
    for index, picture in enumerate(frames):
        frame = av.VideoFrame.from_ndarray(picture, format='bgr24').reformat(format='yuv420p')
        frame.pts = index
        for packet in encoder.encode(frame):
            out.extend(f.to_ndarray(format='bgr24') for f in decoder.decode(packet))
    for packet in list(encoder.encode(None)) + [None]:
        out.extend(f.to_ndarray(format='bgr24') for f in decoder.decode(packet))
    if len(out) != len(frames):
        raise RuntimeError('codec returned {} of {} frames'.format(len(out), len(frames)))
    return out
