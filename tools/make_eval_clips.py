"""Generate deterministic synthetic clips used by ``tools.eval_events``.

The clips are written to ``eval_clips/`` in the repository root by default.
That folder is git-ignored: the generator and labels are versioned, the video
bytes are not.  The negative set contains ten minutes of video so false-alarm
rates are statistically meaningful.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import copy
import json
from pathlib import Path

import cv2
import numpy as np

from tools.eval_events import Label


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = REPOSITORY_ROOT / 'eval_clips'

NEGATIVE_KINDS = frozenset({
    'rigid_sway',
    'foliage',
    'jitter',
    'shadows',
    'brightness_drift',
    'exposure_step',
    'ir_switch',
    'static',
})

# Corrupted-frame injections (P0.9): (first frame, frame count, kind).  A
# black, a gray and a green decoder frame, a lower-half macroblock smear for
# 1 and 3 frames and a 10-frame smear burst.
CORRUPTION_SCHEDULE_SCENE = (
    (50, 1, 'black'), (80, 1, 'gray'), (110, 1, 'green'),
    (140, 1, 'smear'), (170, 3, 'smear'), (200, 10, 'smear'),
)
# For clips with an object entering at frame 15-20: the first injection lands
# before the first alert, the rest while the object is tracked.
CORRUPTION_SCHEDULE_OBJECT = (
    (25, 1, 'black'), (50, 1, 'gray'), (65, 1, 'green'),
    (80, 1, 'smear'), (95, 3, 'smear'), (110, 10, 'smear'),
)


def _spec(name, kind, fps, frames, size, negative=False, first_frame=1,
          motion_start_frame=None, **details):
    entry = {
        'name': name,
        'kind': kind,
        'fps': float(fps),
        'frames': int(frames),
        'size': tuple(size),
        'negative': bool(negative),
        'first_frame': int(first_frame),
        'motion_start_frame': (
            None if motion_start_frame is None else int(motion_start_frame)
        ),
    }
    entry.update(details)
    return entry


def corrupted_frame_numbers(schedule, frames):
    return [
        start + offset
        for start, count, _ in schedule
        for offset in range(count)
        if start + offset <= frames
    ]


def inject_corruption(frame, kind):
    """Overwrite ``frame`` in place with a decoder-style corruption."""
    half = frame.shape[0] // 2
    if kind == 'black':
        frame[:] = 0
    elif kind == 'gray':
        frame[:] = 128
    elif kind == 'green':
        frame[:] = (0, 135, 0)  # all-zero YUV decoded as BGR
    elif kind == 'smear':
        frame[half:] = frame[half - 1]  # lower half: last good row streaked
    else:
        raise ValueError('unknown corruption kind: {}'.format(kind))


def _corruption_specs():
    """P0.9 clips: injected corruption on scenes and on positive clips."""
    scene = CORRUPTION_SCHEDULE_SCENE
    objects = CORRUPTION_SCHEDULE_OBJECT
    return [
        _spec(
            'corrupt_static.avi', 'static', 25.0, 300, (320, 180),
            negative=True, corruptions=scene,
        ),
        _spec(
            'corrupt_shadows.avi', 'shadows', 25.0, 300, (320, 180),
            negative=True, corruptions=scene,
        ),
        # A real lights-on step: must be accepted and left to the exposure
        # guard (no injected frames).
        _spec(
            'lights_on.avi', 'exposure_step', 25.0, 300, (320, 180),
            negative=True, step_frame=150, gain=1.8,
        ),
        _spec(
            'person_corrupt.avi', 'silhouette_walker', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(20, 60), speed=2.5, bob=0, corruptions=objects,
        ),
        _spec(
            'vehicle_corrupt.avi', 'vehicle_shape', 25.0, 150,
            (320, 180), first_frame=15, motion_start_frame=15,
            body=(100, 35), speed=2.0, bob=0, corruptions=objects,
        ),
        _spec(
            'small_corrupt.avi', 'small_mover', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(7, 17), speed=0.7, bob=0, corruptions=objects,
        ),
    ]


def build_specs():
    """Return the full deterministic positive/negative clip matrix."""
    specs = [
        _spec(
            'person_walk_15fps.avi', 'person_walker', 15.0, 180,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(20, 60), speed=3.6, bob=1,
        ),
        _spec(
            'person_walk_25fps.avi', 'person_walker', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(20, 60), speed=2.5, bob=1,
        ),
        _spec(
            'vehicle_25fps.avi', 'vehicle', 25.0, 150,
            (320, 180), first_frame=15, motion_start_frame=15,
            body=(100, 35), speed=8.0, bob=0,
        ),
        _spec(
            'static_then_slow.avi', 'still_then_slow', 30.0, 240,
            (320, 180), first_frame=1, motion_start_frame=61,
            body=(40, 40), speed=4.0, bob=0,
        ),
        _spec(
            'jitter_then_slow.avi', 'jitter_then_slow', 30.0, 240,
            (320, 180), first_frame=1, motion_start_frame=61,
            body=(40, 40), speed=4.0, bob=0,
        ),
        _spec(
            'fast_mover.avi', 'fast_mover', 30.0, 240,
            (320, 180), first_frame=61, motion_start_frame=61,
            body=(40, 40), speed=12.0, bob=0,
        ),
        # Realistic shapes: a person silhouette (head, torso, scissoring legs;
        # fill ratio about 0.5-0.6) at walking speed, small/distant movers
        # whose blob area is about 60, 120 and 250 processing pixels, and a
        # vehicle outline with a fill ratio of about 0.8.
        _spec(
            'silhouette_walk_15fps.avi', 'silhouette_walker', 15.0, 180,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(20, 60), speed=3.6, bob=0,
        ),
        _spec(
            'silhouette_walk_25fps.avi', 'silhouette_walker', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(20, 60), speed=2.5, bob=0,
        ),
        _spec(
            'small_mover_60px.avi', 'small_mover', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(5, 12), speed=0.5, bob=0,
        ),
        _spec(
            'small_mover_120px.avi', 'small_mover', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(7, 17), speed=0.7, bob=0,
        ),
        _spec(
            'small_mover_250px.avi', 'small_mover', 25.0, 300,
            (320, 180), first_frame=20, motion_start_frame=20,
            body=(10, 25), speed=1.0, bob=0,
        ),
        _spec(
            'vehicle_shape_25fps.avi', 'vehicle_shape', 25.0, 150,
            (320, 180), first_frame=15, motion_start_frame=15,
            body=(100, 35), speed=8.0, bob=0,
        ),
        # Exposure guard (P0.6): a +50% brightness step 13 frames (0.52 s at
        # 25 fps) before / after the walker enters.
        _spec(
            'person_step_before.avi', 'silhouette_exposure_step', 25.0, 300,
            (320, 180), first_frame=60, motion_start_frame=60,
            body=(20, 60), speed=2.5, bob=0, step_frame=47, gain=1.5,
        ),
        _spec(
            'person_step_after.avi', 'silhouette_exposure_step', 25.0, 300,
            (320, 180), first_frame=60, motion_start_frame=60,
            body=(20, 60), speed=2.5, bob=0, step_frame=73, gain=1.5,
        ),
    ]
    negative_specs = [
        _spec('rigid_sway.avi', 'rigid_sway', 10.0, 1200, (160, 90), negative=True),
        _spec('foliage.avi', 'foliage', 10.0, 1200, (160, 90), negative=True),
        _spec('jitter.avi', 'jitter', 10.0, 1200, (160, 90), negative=True),
        _spec('shadows.avi', 'shadows', 10.0, 1200, (160, 90), negative=True),
        _spec(
            'brightness_drift.avi', 'brightness_drift', 10.0, 1200,
            (160, 90), negative=True,
        ),
        # Exposure guard (P0.6): abrupt global changes on a static scene.
        _spec(
            'exposure_step_up25.avi', 'exposure_step', 25.0, 300, (320, 180),
            negative=True, step_frame=150, gain=1.25,
        ),
        _spec(
            'exposure_step_down25.avi', 'exposure_step', 25.0, 300, (320, 180),
            negative=True, step_frame=150, gain=0.75,
        ),
        _spec(
            'exposure_step_up50.avi', 'exposure_step', 25.0, 300, (320, 180),
            negative=True, step_frame=150, gain=1.5,
        ),
        _spec(
            'exposure_step_down50.avi', 'exposure_step', 25.0, 300, (320, 180),
            negative=True, step_frame=150, gain=0.5,
        ),
        # IR day/night switch: colour becomes grayscale, contrast x1.6, and
        # (first clip) the IR illuminator makes the image 40% brighter.
        _spec(
            'ir_switch.avi', 'ir_switch', 25.0, 300, (320, 180), negative=True,
            step_frame=150, color=True, contrast=1.6, brightness=1.4,
        ),
        _spec(
            'ir_switch_same_mean.avi', 'ir_switch', 25.0, 300, (320, 180),
            negative=True, step_frame=150, color=True, contrast=1.6,
            brightness=1.0,
        ),
    ]
    return specs + negative_specs + _corruption_specs()


def negative_minutes(specs):
    """Total wall-clock duration of all negative clips."""
    return sum(
        spec['frames'] / spec['fps'] / 60.0
        for spec in specs
        if spec['negative']
    )


def build_labels(specs):
    """Convert clip specs into evaluator ``Label`` objects."""
    return [
        Label(
            clip=spec['name'],
            first_frame=spec['first_frame'],
            fps=spec['fps'],
            motion_start_frame=spec['motion_start_frame'],
            negative=spec['negative'],
            kind=spec['kind'],
            corrupted_frames=tuple(
                corrupted_frame_numbers(spec.get('corruptions', ()), spec['frames'])
            ),
        )
        for spec in specs
    ]


def labels_payload(specs):
    """JSON-serialisable label rows written next to the clips."""
    return [
        {
            'clip': spec['name'],
            'first_object_frame': spec['first_frame'],
            'motion_start_frame': spec['motion_start_frame'],
            'fps': spec['fps'],
            'negative': spec['negative'],
            'kind': spec['kind'],
            'corrupted_frames': corrupted_frame_numbers(
                spec.get('corruptions', ()), spec['frames']
            ),
        }
        for spec in specs
    ]


def _seed_for(name):
    return int.from_bytes(name.encode('utf-8'), 'little') % (2 ** 31)


def _background(rng, size):
    height, width = size[1], size[0]
    return rng.integers(40, 60, size=(height, width), dtype=np.uint8)


def _noisy_frame(base, rng):
    noise = rng.integers(-2, 3, size=base.shape).astype(np.int16)
    image = np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    if image.ndim == 3:
        return image
    return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)


def _color_background(rng, size):
    """Colour texture: distinct channel levels so an IR switch is visible."""
    height, width = size[1], size[0]
    channels = [
        rng.integers(low, high, size=(height, width), dtype=np.uint8)
        for low, high in ((30, 60), (60, 100), (90, 140))
    ]
    return np.dstack(channels)


def _apply_exposure(frame, spec, frame_number):
    """Global exposure change from ``step_frame`` on (whole frame, objects too)."""
    step = spec.get('step_frame')
    if step is None or frame_number < step:
        return
    if spec['kind'] == 'ir_switch':
        luminance = frame.astype(np.float32).mean(axis=2)
        mean = float(luminance.mean())
        infrared = (luminance - mean) * spec['contrast'] + mean * spec['brightness']
        gray = np.clip(infrared, 0, 255).astype(np.uint8)
        frame[:] = gray[:, :, None]
        return
    frame[:] = np.clip(frame.astype(np.float32) * spec['gain'], 0, 255).astype(np.uint8)


def _draw_mover(frame, spec, frame_number, rng):
    width, height = spec['size']
    body_width, body_height = spec['body']
    first = spec['first_frame']
    motion_start = spec['motion_start_frame'] or first
    if spec['negative'] or frame_number < first:
        return
    if frame_number < motion_start:
        if spec['kind'] == 'jitter_then_slow':
            x = 100 + int(rng.integers(-6, 7))
            y = 70 + int(rng.integers(-6, 7))
            w = body_width + int(rng.integers(-4, 5))
            h = body_height + int(rng.integers(-4, 5))
        else:
            x, y, w, h = 100, 70, body_width, body_height
    else:
        step = frame_number - motion_start
        x = int(round(40 + step * spec['speed']))
        y = 70 + (step % 4 if spec.get('bob') else 0)
        w, h = body_width, body_height
    x = max(0, min(width - w, x))
    y = max(0, min(height - h, y))
    if spec['kind'] in ('silhouette_walker', 'silhouette_exposure_step'):
        _draw_silhouette(frame, x, y, w, h, frame_number)
        return
    if spec['kind'] == 'vehicle_shape':
        _draw_vehicle(frame, x, y, w, h)
        return
    frame[y:y + h, x:x + w] = 220
    if spec['kind'] == 'person_walker':
        # A small alternating lower segment keeps the walker person-like while
        # remaining inside the same merged blob.
        leg_x = x + w // 4 + (3 if step % 2 else 0)
        leg_y = min(height - 4, y + h - 3)
        frame[leg_y:leg_y + 3, leg_x:leg_x + w // 2] = 200


def _draw_silhouette(frame, x, y, w, h, frame_number):
    """Person-like silhouette inside a w x h box (fill ratio ~0.5-0.6)."""
    value = 220
    head_r = max(2, w // 4)
    cx = x + w // 2
    cv2.circle(frame, (cx, y + head_r), head_r, (value, value, value), -1)
    torso_top = y + 2 * head_r
    torso_h = int(h * 0.42)
    torso_w = max(4, int(w * 0.7))
    tx = cx - torso_w // 2
    frame[torso_top:torso_top + torso_h, tx:tx + torso_w] = value
    # Legs scissor with a 4-frame cycle; arms are thin strips at the sides.
    leg_top = torso_top + torso_h
    leg_h = y + h - leg_top
    leg_w = max(2, w // 4)
    swing = (-1, 0, 1, 0)[frame_number % 4] * max(1, w // 5)
    left = max(x, cx - leg_w - 1 + swing)
    right = min(x + w - leg_w, cx + 1 - swing)
    frame[leg_top:leg_top + leg_h, left:left + leg_w] = value
    frame[leg_top:leg_top + leg_h, right:right + leg_w] = value
    arm_w = max(1, w // 10)
    frame[torso_top:torso_top + torso_h - 2, x:x + arm_w] = value
    frame[torso_top:torso_top + torso_h - 2, x + w - arm_w:x + w] = value


def _draw_vehicle(frame, x, y, w, h):
    """Vehicle outline: full lower body plus a narrower cabin (fill ~0.8)."""
    value = 220
    body_h = int(h * 0.57)
    frame[y + h - body_h:y + h, x:x + w] = value
    cabin_w = int(w * 0.6)
    cabin_x = x + (w - cabin_w) // 2
    frame[y:y + h - body_h, cabin_x:cabin_x + cabin_w] = value


def _draw_negative(frame, spec, frame_number, rng, base):
    kind = spec['kind']
    height, width = frame.shape[:2]
    if kind == 'rigid_sway':
        x = int(width / 2 - 15 + 8 * np.sin(frame_number / 8.0))
        y = height // 2 - 20
        frame[y:y + 40, x:x + 30] = 220
    elif kind == 'foliage':
        for index in range(12):
            x = int((index * 13 + 5 * np.sin(frame_number / (6.0 + index))) % max(1, width - 8))
            y = int((index * 7 + 4 * np.cos(frame_number / (9.0 + index))) % max(1, height - 10))
            frame[y:y + 8, x:x + 5] = 210
    elif kind == 'jitter':
        x = int(width / 2 - 15 + rng.integers(-6, 7))
        y = int(height / 2 - 20 + rng.integers(-6, 7))
        w = 30 + int(rng.integers(-4, 5))
        h = 40 + int(rng.integers(-4, 5))
        x = max(0, min(width - w, x))
        y = max(0, min(height - h, y))
        frame[y:y + h, x:x + w] = 220
    elif kind == 'shadows':
        shift = int((frame_number * 2) % (width + 40)) - 20
        x1, x2 = max(0, shift), min(width, shift + 25)
        if x2 > x1:
            band = np.clip(base[:, x1:x2].astype(np.int16) - 35, 0, 255)
            frame[:, x1:x2] = cv2.cvtColor(
                band.astype(np.uint8), cv2.COLOR_GRAY2BGR
            )
    elif kind == 'brightness_drift':
        offset = int(round(24 * np.sin(frame_number / 40.0)))
        gray = np.clip(base.astype(np.int16) + offset, 0, 255).astype(np.uint8)
        frame[:] = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


# Negatives whose drawn shape is real motion (not a background effect): the
# shape is a don't-care area in exported masks.
SHAPE_NEGATIVES = ('rigid_sway', 'foliage', 'jitter')


def _drawn_mask(draw, frame, rng):
    """Pixels ``draw(canvas, rng)`` paints on a black canvas, using a copy of
    rng so the real frame consumes the same random numbers."""
    canvas = np.zeros_like(frame)
    draw(canvas, copy.deepcopy(rng))
    return canvas.any(axis=2) if canvas.ndim == 3 else canvas > 0


def iter_spec_frames(spec, masks=None):
    """Yield BGR frames for one clip spec.

    masks, if given, receives one (object mask, don't-care mask) pair of
    bool arrays per frame: the pixels of the mover, and the moving shape of
    a SHAPE_NEGATIVES clip."""
    rng = np.random.default_rng(_seed_for(spec['name']))
    if spec.get('color'):
        base = _color_background(rng, spec['size'])
    else:
        base = _background(rng, spec['size'])
    for frame_number in range(1, spec['frames'] + 1):
        frame = _noisy_frame(base, rng)
        if masks is not None:
            empty = np.zeros(frame.shape[:2], bool)
            if spec['negative']:
                shape = empty if spec['kind'] not in SHAPE_NEGATIVES else _drawn_mask(
                    lambda canvas, r: _draw_negative(canvas, spec, frame_number, r, base), frame, rng)
                masks.append((empty, shape))
            else:
                masks.append((_drawn_mask(
                    lambda canvas, r: _draw_mover(canvas, spec, frame_number, r), frame, rng), empty))
        if spec['negative']:
            _draw_negative(frame, spec, frame_number, rng, base)
        else:
            _draw_mover(frame, spec, frame_number, rng)
        _apply_exposure(frame, spec, frame_number)
        for start, count, kind in spec.get('corruptions', ()):
            if start <= frame_number < start + count:
                inject_corruption(frame, kind)
        yield frame


def write_clip(spec, output_dir):
    """Write one clip and return its path."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / spec['name']
    width, height = spec['size']
    writer = cv2.VideoWriter(
        str(path),
        cv2.VideoWriter_fourcc(*'MJPG'),
        spec['fps'],
        (width, height),
    )
    if not writer.isOpened():
        raise RuntimeError('could not open video writer for {}'.format(path))
    try:
        for frame in iter_spec_frames(spec):
            writer.write(frame)
    finally:
        writer.release()
    return path


def write_all(output_dir=DEFAULT_OUTPUT_DIR, specs=None):
    """Generate all clips and ``labels.json``; return the labels path."""
    specs = build_specs() if specs is None else specs
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for spec in specs:
        write_clip(spec, output_dir)
    labels_path = output_dir / 'labels.json'
    labels_path.write_text(
        json.dumps(labels_payload(specs), indent=2), encoding='utf-8'
    )
    return labels_path


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--output',
        default=str(DEFAULT_OUTPUT_DIR),
        help='clip output folder (default: repository/eval_clips)',
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else None)
    labels_path = write_all(args.output)
    specs = build_specs()
    print('wrote {} clips to {}'.format(len(specs), labels_path.parent))
    print('positive frames: {}'.format(
        sum(spec['frames'] for spec in specs if not spec['negative'])
    ))
    print('negative minutes: {:.1f}'.format(negative_minutes(specs)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
