"""Composer (A5): synthetic objects on real backgrounds with exact labels.

Objects: people, cars, trucks (CDnet GT sprites) and procedural birds.
Speeds are converted to px/frame with the object's own px/m (person 1.7 m,
car 4.5 m, truck 9 m, bird span 0.3-0.6 m).  Labels come from the pixels
actually drawn (alpha above ALPHA_VISIBLE inside the frame), so they match
the rendered clip.

Night: ir_transform turns a frame IR-like (grayscale, darker, lower
contrast, illuminator falloff, sensor noise); NightNoise draws night
negatives (insects near the lens, headlight pools and glare, rain/snow lit
by the illuminator).
"""

import math

import cv2
import numpy as np

# Object classes: (tier, real size in m, size range in px at 320, speed m/s)
CLASSES = {
    'person': ('required', 1.7, (12, 120), (0.5, 5.0)),
    'car': ('required', 4.5, (25, 180), (3.0, 20.0)),
    'truck': ('required', 9.0, (50, 250), (3.0, 15.0)),
    'bird_passing': ('desired', None, (6, 30), (8.0, 20.0)),
    'bird_approaching': ('desired_high', None, (5, 50), (0.0, 0.0)),
}
BIRD_SPAN_M = (0.3, 0.6)
WALK_SHARE = 0.7                 # [ПРИПУЩЕННЯ] people walk (0.5-1.5 m/s) 70 % of the time
WALK_SPEED = (0.5, 1.5)
EXPOSURE_SHARE = 0.2             # [ПРИПУЩЕННЯ] day: blur length = this * px moved per frame
NIGHT_EXPOSURE_SHARE = 0.5       # [ПРИПУЩЕННЯ] night: longer exposure
ALPHA_VISIBLE = 128              # a pixel counts as drawn above this alpha
MIN_VISIBLE_PX = 4               # an object is visible with at least this many pixels
APPROACH_SECONDS = (0.8, 1.3)
APPROACH_END_SPAN = (50, 80)


def px_per_frame(speed_mps, size_px, size_m, fps):
    return speed_mps * (size_px / size_m) / fps


# ---------------------------------------------------------------- drawing

def motion_blur(rgba, dx, dy, share=EXPOSURE_SHARE):
    """Blur an RGBA image along (dx, dy) px/frame (premultiplied alpha)."""
    length = int(round(math.hypot(dx, dy) * share))
    if length < 2:
        return rgba
    pad = length
    padded = cv2.copyMakeBorder(rgba, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
    kernel = np.zeros((2 * length + 1, 2 * length + 1), np.float32)
    angle = math.atan2(dy, dx)
    for step in range(-(length // 2), length - length // 2):
        x = int(round(length + step * math.cos(angle)))
        y = int(round(length + step * math.sin(angle)))
        kernel[y, x] = 1.0
    kernel /= kernel.sum()
    alpha = padded[..., 3:4].astype(np.float32) / 255.0
    color = padded[..., :3].astype(np.float32) * alpha
    color = cv2.filter2D(color, -1, kernel)
    alpha = cv2.filter2D(alpha[..., 0], -1, kernel)[..., None]
    out = np.zeros_like(padded)
    safe = np.maximum(alpha, 1e-6)
    out[..., :3] = np.clip(color / safe, 0, 255).astype(np.uint8)
    out[..., 3] = np.clip(alpha[..., 0] * 255.0, 0, 255).astype(np.uint8)
    return out


def paste(frame, rgba, cx, cy):
    """Alpha-blend ``rgba`` centred at (cx, cy) in place; return the drawn
    mask (alpha > ALPHA_VISIBLE) in frame coordinates, or None if off-frame."""
    height, width = frame.shape[:2]
    h, w = rgba.shape[:2]
    x1 = int(round(cx - w / 2.0))
    y1 = int(round(cy - h / 2.0))
    fx1, fy1 = max(0, x1), max(0, y1)
    fx2, fy2 = min(width, x1 + w), min(height, y1 + h)
    if fx1 >= fx2 or fy1 >= fy2:
        return None
    part = rgba[fy1 - y1:fy2 - y1, fx1 - x1:fx2 - x1]
    alpha = part[..., 3:4].astype(np.float32) / 255.0
    region = frame[fy1:fy2, fx1:fx2].astype(np.float32)
    frame[fy1:fy2, fx1:fx2] = np.clip(region * (1 - alpha) + part[..., :3] * alpha, 0, 255).astype(np.uint8)
    drawn = np.zeros((height, width), bool)
    drawn[fy1:fy2, fx1:fx2] = part[..., 3] > ALPHA_VISIBLE
    return drawn


def bird_rgba(span, phase, brightness):
    """Procedural bird seen from the side: body and two flapping wings.

    ``phase`` in [0, 1) is the wing-beat phase; brightness is the gray level
    (dark by day, bright under IR)."""
    span = max(3.0, float(span))
    size = int(math.ceil(span)) + 4
    image = np.zeros((size, size, 4), np.uint8)
    c = size / 2.0
    lift = math.sin(2 * math.pi * phase)
    tip_y = c - lift * span * 0.35
    half = span / 2.0
    color = (int(brightness),) * 3 + (255,)
    body = (int(round(c)), int(round(c))), (max(1, int(round(span * 0.18))), max(1, int(round(span * 0.07))))
    cv2.ellipse(image, body[0], body[1], 0, 0, 360, color, -1, cv2.LINE_AA)
    chord = max(1.0, span * 0.12)
    for side in (-1, 1):
        wing = np.array([
            [c, c - chord / 2], [c + side * half, tip_y], [c, c + chord / 2],
        ], np.float32)
        cv2.fillPoly(image, [np.round(wing).astype(np.int32)], color, cv2.LINE_AA)
    return image


def scale_rgba(rgba, factor):
    h, w = rgba.shape[:2]
    size = (max(1, int(round(w * factor))), max(1, int(round(h * factor))))
    interpolation = cv2.INTER_AREA if factor < 1 else cv2.INTER_LINEAR
    return cv2.resize(rgba, size, interpolation=interpolation)


# ---------------------------------------------------------------- tracks

class Track:
    """One synthetic object: per clip frame (0-based) centre, size and image."""

    def __init__(self, kind, start, positions, sizes, images, speed_mps, size_m, fps,
                 scenario, night=False, motion_start=None):
        self.kind = kind
        self.tier = CLASSES[kind][0]
        self.start = start                    # clip frame of positions[0]
        self.positions = positions            # [(cx, cy)]
        self.sizes = sizes                    # main size in px per frame
        self.images = images                  # callable(i) -> RGBA at size
        self.speed_mps = speed_mps
        self.size_m = size_m
        self.fps = fps
        self.scenario = scenario
        self.night = night
        self.motion_start = motion_start      # offset of motion start, None = from entry
        self.sprite = None                    # set for sprite-based tracks

    def frames(self):
        return range(self.start, self.start + len(self.positions))

    def render(self, frame, index, blur=True):
        i = index - self.start
        if i < 0 or i >= len(self.positions):
            return None
        rgba = self.images(i)
        if blur and i > 0:
            (x0, y0), (x1, y1) = self.positions[i - 1], self.positions[i]
            share = NIGHT_EXPOSURE_SHARE if self.night else EXPOSURE_SHARE
            rgba = motion_blur(rgba, x1 - x0, y1 - y0, share)
        cx, cy = self.positions[i]
        return paste(frame, rgba, cx, cy)


def _edge_path(rng, width, height, margin, step, angle_jitter=0.35):
    """Straight path entering from a random edge and leaving the frame."""
    edge = rng.integers(4)
    if edge == 0:            # left -> right
        start = (-margin, rng.uniform(0.15, 0.85) * height); base = 0.0
    elif edge == 1:          # right -> left
        start = (width + margin, rng.uniform(0.15, 0.85) * height); base = math.pi
    elif edge == 2:          # top -> down
        start = (rng.uniform(0.15, 0.85) * width, -margin); base = math.pi / 2
    else:                    # bottom -> up
        start = (rng.uniform(0.15, 0.85) * width, height + margin); base = -math.pi / 2
    angle = base + rng.uniform(-angle_jitter, angle_jitter)
    return start, (math.cos(angle) * step, math.sin(angle) * step)


def _walk(start, velocity, width, height, margin, pause_frames=0, max_frames=2000):
    """Positions from ``start`` with constant ``velocity`` until off-frame.

    ``pause_frames`` > 0 freezes the object that many frames at the point of
    its path closest to the frame centre (pause mid-way)."""
    x, y = start
    positions = []
    for _ in range(max_frames):
        positions.append((x, y))
        inside = -margin <= x <= width + margin and -margin <= y <= height + margin
        if not inside and len(positions) > 2:
            break
        x += velocity[0]
        y += velocity[1]
    if pause_frames > 0:
        middle = min(range(len(positions)), key=lambda i: math.hypot(
            positions[i][0] - width / 2.0, positions[i][1] - height / 2.0))
        positions[middle:middle] = [positions[middle]] * pause_frames
    return positions


def sprite_images(sprite, size_px, along_x, direction_x, rng, grow=None):
    """callable(i) -> RGBA of the sprite scaled so its main size is size_px.

    ``grow`` is a per-frame size list for approaching/receding objects."""
    meta = sprite.meta
    main = meta['height'] if sprite.kind == 'person' else max(meta['width'], meta['height'])
    flip = sprite.faces_right != (direction_x >= 0)
    offset = int(rng.integers(len(sprite.frames)))
    cache = {}

    def image(i):
        size = grow[i] if grow else size_px
        key = (i % len(sprite.frames), int(round(size)))
        if key not in cache:
            rgba = sprite.frames[(offset + i) % len(sprite.frames)]
            if flip:
                rgba = rgba[:, ::-1]
            cache[key] = scale_rgba(np.ascontiguousarray(rgba), size / main)
        return cache[key]
    return image


def ground_object(kind, sprite, width, height, fps, rng, start, scenario,
                  size_px=None, speed_mps=None, pause_frames=0, perspective=None, night=False):
    """A person/car/truck track crossing the frame (or approaching/receding)."""
    tier, size_m, size_range, speed_range = CLASSES[kind]
    if size_px is None:
        size_px = float(rng.uniform(*size_range))
    if speed_mps is None:
        if kind == 'person' and rng.random() < WALK_SHARE:
            speed_mps = float(rng.uniform(*WALK_SPEED))
        else:
            speed_mps = float(rng.uniform(*speed_range))
    step = px_per_frame(speed_mps, size_px, size_m, fps)
    margin = size_px
    if perspective:
        # approaching (size grows) or receding (size shrinks) towards a point.
        grow_from, grow_to = perspective
        frames = max(8, int(round(abs(grow_to - grow_from) / max(step * 0.15, 0.2))))
        frames = min(frames, int(fps * 8))
        sizes = list(np.linspace(grow_from, grow_to, frames))
        cx0 = rng.uniform(0.3, 0.7) * width
        cy0 = rng.uniform(0.35, 0.6) * height
        drift = (rng.uniform(-1, 1) * step * 0.3, rng.uniform(0.2, 0.6) * step * (1 if grow_to > grow_from else -1))
        positions = [(cx0 + drift[0] * i, cy0 + drift[1] * i) for i in range(frames)]
        direction_x = drift[0] or 1.0
        images = sprite_images(sprite, size_px, True, direction_x, rng, grow=sizes)
        track = Track(kind, start, positions, sizes, images, speed_mps, size_m, fps, scenario, night)
        track.sprite = sprite
        return track
    start_xy, velocity = _edge_path(rng, width, height, margin, step)
    positions = _walk(start_xy, velocity, width, height, margin, pause_frames)
    images = sprite_images(sprite, size_px, abs(velocity[0]) >= abs(velocity[1]), velocity[0], rng)
    track = Track(kind, start, positions, [size_px] * len(positions), images, speed_mps,
                  size_m, fps, scenario, night)
    track.sprite = sprite
    return track


def bird(kind, width, height, fps, rng, start, scenario, night=False, brightness=None):
    tier, _, size_range, speed_range = CLASSES[kind]
    span_m = float(rng.uniform(*BIRD_SPAN_M))
    period = float(rng.uniform(4, 8)) * fps / 15.0       # 4-8 frames at 15 FPS
    phase0 = float(rng.random())
    if brightness is None:
        brightness = rng.uniform(180, 230) if night else rng.uniform(20, 70)
    if kind == 'bird_passing':
        span = float(rng.uniform(*size_range))
        speed = float(rng.uniform(*speed_range))
        step = px_per_frame(speed, span, span_m, fps)
        start_xy, velocity = _edge_path(rng, width, height, span, step, angle_jitter=0.5)
        positions = _walk(start_xy, velocity, width, height, span)
        bob = rng.uniform(0.5, 2.0)
        positions = [(x, y + bob * math.sin(i / period * 2 * math.pi)) for i, (x, y) in enumerate(positions)]
        sizes = [span] * len(positions)
    else:
        frames = max(6, int(round(rng.uniform(*APPROACH_SECONDS) * fps)))
        end = float(rng.uniform(*APPROACH_END_SPAN))
        start_span = float(rng.uniform(4.0, 6.0))
        # perspective: span ~ 1 / distance with distance falling linearly
        sizes = [1.0 / (1.0 / start_span + (1.0 / end - 1.0 / start_span) * i / (frames - 1)) for i in range(frames)]
        cx = rng.uniform(0.25, 0.75) * width
        cy = rng.uniform(0.2, 0.7) * height
        drift = rng.uniform(-0.6, 0.6), rng.uniform(-0.6, 0.6)
        positions = [(cx + drift[0] * i, cy + drift[1] * i) for i in range(frames)]
        speed = 0.0

    def images(i):
        return bird_rgba(sizes[i], phase0 + i / period, brightness)
    return Track(kind, start, positions, sizes, images, speed, span_m, fps, scenario, night)


# ---------------------------------------------------------------- night

def ir_transform(frame, rng_frame, params):
    """IR-like look: gray, darker, flatter, brighter centre, sensor noise."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
    mean = float(gray.mean())
    gray = (gray - mean) * params['contrast'] + mean
    gray = gray * params['gain'] * params['falloff'] + params['offset']
    gray += rng_frame.normal(0.0, params['noise'], gray.shape).astype(np.float32)
    gray = np.clip(gray, 0, 255).astype(np.uint8)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def ir_params(shape, rng):
    height, width = shape[:2]
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    cx = width * rng.uniform(0.4, 0.6)
    cy = height * rng.uniform(0.4, 0.7)
    r = np.sqrt(((x - cx) / width) ** 2 + ((y - cy) / height) ** 2) / 0.7
    k = rng.uniform(0.4, 0.75)
    return {
        'contrast': rng.uniform(0.45, 0.7),
        'gain': rng.uniform(0.55, 0.85),
        'offset': rng.uniform(5, 20),
        'noise': rng.uniform(4.0, 9.0),
        'falloff': np.clip(1.0 - k * r ** 2, 0.15, 1.0).astype(np.float32),
    }


class NightNoise:
    """Night negatives drawn on top of an IR frame."""

    KINDS = ('insects', 'headlights', 'precipitation')

    def __init__(self, kind, shape, fps, rng):
        self.kind = kind
        self.height, self.width = shape[:2]
        self.fps = fps
        self.rng = rng
        self.items = []

    def _spawn_insect(self):
        r = self.rng
        return {
            'x': r.uniform(0, self.width), 'y': r.uniform(0, self.height),
            'vx': r.uniform(-25, 25), 'vy': r.uniform(-25, 25),
            'radius': r.uniform(3, 18), 'life': int(r.uniform(0.3, 2.0) * self.fps),
            'level': r.uniform(150, 255),
        }

    def _spawn_pool(self):
        r = self.rng
        left = r.random() < 0.5
        speed = r.uniform(2, 10) * (1 if left else -1)
        return {
            'x': -80.0 if left else self.width + 80.0, 'y': r.uniform(0.55, 0.95) * self.height,
            'vx': speed, 'rx': r.uniform(30, 90), 'ry': r.uniform(10, 30),
            'level': r.uniform(40, 110), 'glare': r.random() < 0.4,
        }

    def draw(self, frame):
        layer = np.zeros(frame.shape[:2], np.float32)
        r = self.rng
        if self.kind == 'insects':
            if len(self.items) < 3 and r.random() < 0.08:
                self.items.append(self._spawn_insect())
            alive = []
            for bug in self.items:
                bug['vx'] += r.normal(0, 8); bug['vy'] += r.normal(0, 8)
                bug['x'] += bug['vx']; bug['y'] += bug['vy']; bug['life'] -= 1
                cv2.circle(layer, (int(bug['x']), int(bug['y'])), int(bug['radius']), bug['level'], -1)
                if bug['life'] > 0:
                    alive.append(bug)
            self.items = alive
            layer = cv2.GaussianBlur(layer, (0, 0), 4)
        elif self.kind == 'headlights':
            if len(self.items) < 2 and r.random() < 0.03:
                self.items.append(self._spawn_pool())
            alive = []
            for pool in self.items:
                pool['x'] += pool['vx']
                cv2.ellipse(layer, (int(pool['x']), int(pool['y'])), (int(pool['rx']), int(pool['ry'])),
                            0, 0, 360, pool['level'], -1)
                if pool['glare'] and r.random() < 0.3:
                    layer += r.uniform(5, 25)
                if -120 <= pool['x'] <= self.width + 120:
                    alive.append(pool)
            self.items = alive
            layer = cv2.GaussianBlur(layer, (0, 0), 12)
        else:
            count = int(r.uniform(40, 200))
            xs = r.uniform(0, self.width, count); ys = r.uniform(0, self.height, count)
            lengths = r.uniform(2, 10, count); levels = r.uniform(60, 200, count)
            for x, y, length, level in zip(xs, ys, lengths, levels):
                cv2.line(layer, (int(x), int(y)), (int(x + length * 0.2), int(y + length)), float(level), 1)
            if r.random() < 0.2:          # a big flake near the lens
                cv2.circle(layer, (int(r.uniform(0, self.width)), int(r.uniform(0, self.height))),
                           int(r.uniform(4, 12)), float(r.uniform(120, 220)), -1)
            layer = cv2.GaussianBlur(layer, (0, 0), 1.2)
        out = frame.astype(np.float32) + layer[..., None]
        return np.clip(out, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------- labels

def render_iter(background, tracks, boxes, blur=True, drawn_sink=None):
    """Yield background frames with tracks drawn; fill ``boxes`` on the way.

    boxes must be a list with one dict per track; boxes[t][frame] (1-based)
    = [x1, y1, x2, y2] of the pixels drawn for that track.  drawn_sink, if
    given, is called per frame with (frame number, [(track index, drawn
    mask)]) in draw order, including tracks below MIN_VISIBLE_PX."""
    for index, base in enumerate(background):
        frame = base.copy()
        drawn_list = []
        for number, track in enumerate(tracks):
            drawn = track.render(frame, index, blur=blur)
            if drawn is not None and drawn.any():
                drawn_list.append((number, drawn))
            if drawn is None or int(drawn.sum()) < MIN_VISIBLE_PX:
                continue
            ys, xs = np.nonzero(drawn)
            boxes[number][index + 1] = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
        if drawn_sink is not None:
            drawn_sink(index + 1, drawn_list)
        yield frame


def render(background, tracks, blur=True):
    """List version of render_iter: (frames, per-track boxes)."""
    boxes = [dict() for _ in tracks]
    frames = list(render_iter(background, tracks, boxes, blur=blur))
    return frames, boxes


def event_label(track, boxes):
    """Label event for one rendered track (frame numbers 1-based), or None."""
    if not boxes:
        return None
    frames = sorted(boxes)
    first = frames[0]
    if track.motion_start is None:
        motion = first
    else:
        motion = max(first, track.start + 1 + track.motion_start)
    first_box = boxes[first]
    return {
        'first_object_frame': first,
        'motion_start_frame': motion,
        'last_frame': frames[-1],
        'kind': track.kind,
        'class': 'bird' if track.kind.startswith('bird') else ('vehicle' if track.kind in ('car', 'truck') else 'person'),
        'tier': track.tier,
        'first_box': first_box,
        'max_size': int(round(max(track.sizes))),
        'speed_mps': round(float(track.speed_mps), 2),
        'scenario': track.scenario,
        'night': bool(track.night),
        'fps': float(track.fps),
        'source': 'synthetic',
    }
