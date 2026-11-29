"""Generate deterministic synthetic clips used by ``tools.eval_events``.

The clips are written to ``eval_clips/`` in the repository root by default.
That folder is git-ignored: the generator and labels are versioned, the video
bytes are not.  The negative set contains ten minutes of video so false-alarm
rates are statistically meaningful.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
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
})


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
    ]
    return specs + negative_specs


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
    gray = np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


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
        x = int(40 + step * spec['speed'])
        y = 70 + (step % 4 if spec.get('bob') else 0)
        w, h = body_width, body_height
    x = max(0, min(width - w, x))
    y = max(0, min(height - h, y))
    frame[y:y + h, x:x + w] = 220
    if spec['kind'] == 'person_walker':
        # A small alternating lower segment keeps the walker person-like while
        # remaining inside the same merged blob.
        leg_x = x + w // 4 + (3 if step % 2 else 0)
        leg_y = min(height - 4, y + h - 3)
        frame[leg_y:leg_y + 3, leg_x:leg_x + w // 2] = 200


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


def iter_spec_frames(spec):
    """Yield BGR frames for one clip spec."""
    rng = np.random.default_rng(_seed_for(spec['name']))
    base = _background(rng, spec['size'])
    for frame_number in range(1, spec['frames'] + 1):
        frame = _noisy_frame(base, rng)
        if spec['negative']:
            _draw_negative(frame, spec, frame_number, rng, base)
        else:
            _draw_mover(frame, spec, frame_number, rng)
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
