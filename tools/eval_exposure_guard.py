"""Compare the exposure guard OFF vs ON on the exposure clips.

Usage (application interpreter, after ``python -m tools.make_eval_clips``)::

    python -m tools.eval_exposure_guard eval_clips eval_clips\\labels.json \\
        --algorithms mog2,gsoc,subsense

For every algorithm x tracker and clip it runs the same frames twice (guard
OFF, guard ON) and reports false alarms, missed events, time-to-alert, the
number of guard model resets, and how many frames with active alerts in the
OFF run fall inside guard warm-ups of the ON run ("suppressed alert frames":
frames where the OFF run showed at least one confirmed box).
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import itertools
import sys
from pathlib import Path

from exposure_guard import WARMUP_REASON_EXPOSURE
from tools.eval_events import (
    BASE_SETTINGS,
    clip_metadata,
    clip_processing,
    create_processor,
    iter_frames,
    load_labels,
    make_clip_transform,
)


EXPOSURE_KINDS = ('exposure_step', 'ir_switch', 'silhouette_exposure_step')


def run_clip(path, label, algorithm, tracker, settings, guard_on):
    fps, width, height = clip_metadata(path, label.fps or 25.0)
    clip_settings, resize_to = clip_processing(
        dict(settings, exposure_guard_enabled=guard_on, _capture_fps=fps),
        width,
        height,
    )
    processor = create_processor(algorithm, tracker, clip_settings)
    transform = make_clip_transform(clip_settings, resize_to, processor)
    frames = []
    for number, frame in enumerate(iter_frames(path), start=1):
        if transform is not None:
            frame = transform(frame)
        if frame is None:
            # Rejected by the corrupted-frame filter: the model never sees it.
            frames.append({'new': [], 'boxes': 0, 'guard_warmup': False,
                           'rejected': True})
            continue
        result = processor.process_frame(frame, frame_idx=number)
        frames.append({
            'new': list(result.get('new_tracks') or []),
            'boxes': len(result.get('confirmed_boxes') or []),
            'guard_warmup': (
                result.get('calibrating', False)
                and result.get('warmup_reason') == WARMUP_REASON_EXPOSURE
            ),
        })
    return fps, frames, processor.scene_resets


def summarize(label, fps, frames):
    alerts = [
        number for number, frame in enumerate(frames, start=1) if frame['new']
    ]
    if label.negative:
        return {'false': len(alerts), 'missed': 0, 'tta_ms': None, 'dup': 0}
    before = [number for number in alerts if number < label.first_frame]
    valid = [number for number in alerts if number >= label.first_frame]
    tta = None
    if valid:
        tta = (valid[0] - label.first_frame + 1) * 1000.0 / fps
    return {
        'false': len(before),
        'missed': int(not valid),
        'tta_ms': tta,
        'dup': max(0, len(valid) - 1),
    }


def compare(clips_dir, labels, algorithms, trackers, settings):
    rows = []
    for algorithm, tracker in itertools.product(algorithms, trackers):
        for label in labels:
            if label.kind not in EXPOSURE_KINDS:
                continue
            path = Path(clips_dir) / label.clip
            fps, off, _ = run_clip(path, label, algorithm, tracker, settings, False)
            _, on, resets = run_clip(path, label, algorithm, tracker, settings, True)
            suppressed = sum(
                1 for a, b in zip(off, on) if b['guard_warmup'] and a['boxes']
            )
            rows.append({
                'algorithm': algorithm,
                'tracker': tracker,
                'clip': label.clip,
                'off': summarize(label, fps, off),
                'on': summarize(label, fps, on),
                'resets': resets,
                'guard_frames': sum(1 for b in on if b['guard_warmup']),
                'suppressed': suppressed,
            })
    return rows


def _ms(value):
    return '-' if value is None else '{:.0f}'.format(value)


def format_rows(rows):
    header = (
        'algo     tracker clip                        '
        'FA off FA on miss off miss on TTA off ms TTA on ms '
        'dup off dup on resets guard frames suppressed alert frames'
    )
    lines = [header, '-' * len(header)]
    for row in rows:
        lines.append(
            '{:<8} {:<7} {:<27} {:>6} {:>5} {:>8} {:>7} {:>10} {:>9} '
            '{:>7} {:>6} {:>6} {:>12} {:>23}'.format(
                row['algorithm'], row['tracker'], row['clip'],
                row['off']['false'], row['on']['false'],
                row['off']['missed'], row['on']['missed'],
                _ms(row['off']['tta_ms']), _ms(row['on']['tta_ms']),
                row['off']['dup'], row['on']['dup'],
                row['resets'], row['guard_frames'], row['suppressed'],
            )
        )
    return '\n'.join(lines)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('clips_dir')
    parser.add_argument('labels')
    parser.add_argument('--algorithms', default='mog2,gsoc,subsense')
    parser.add_argument('--trackers', default='simple,ocsort')
    return parser


def _split(text):
    return [item.strip().lower() for item in text.split(',') if item.strip()]


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    labels = load_labels(args.labels)
    rows = compare(
        args.clips_dir, labels, _split(args.algorithms), _split(args.trackers),
        dict(BASE_SETTINGS),
    )
    print(format_rows(rows))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
