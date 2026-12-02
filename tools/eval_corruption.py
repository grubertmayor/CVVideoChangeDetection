"""Corrupted-frame filter OFF vs ON on labelled clips (P0.9).

Same order as CaptureWorker: resize -> corrupted-frame filter -> stabilizer
(when ``wind_stabilization`` is set) -> exposure guard -> background model.  Rejections on labelled corrupted
frames are true, all others false.  Model resets are those caused by the
exposure guard (``processor.scene_resets``).

  python -m tools.eval_corruption eval_clips eval_clips\\labels.json \\
      --algorithms subsense,gsoc,mog2
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import sys
from pathlib import Path

import cv2

from tools.eval_events import (
    clip_metadata,
    clip_processing,
    configure_determinism,
    create_processor,
    iter_frames,
    load_labels,
    make_clip_transform,
    mode_header,
    settings_from_args,
)
from tools.eval_exposure_guard import summarize


def run_clip(path, label, algorithm, tracker, settings, filter_on):
    """Return (fps, per-frame records, model resets)."""
    fps, width, height = clip_metadata(path, label.fps or 25.0)
    clip_settings, resize_to = clip_processing(
        dict(settings, corruption_filter_enabled=filter_on, _capture_fps=fps),
        width,
        height,
    )
    processor = create_processor(algorithm, tracker, clip_settings)
    transform = make_clip_transform(
        clip_settings,
        resize_to,
        processor,
        stabilize=bool(clip_settings.get('wind_stabilization')),
    )
    frames = []
    for number, frame in enumerate(iter_frames(path), start=1):
        if transform is not None:
            frame = transform(frame)
        if frame is None:
            frames.append({'new': [], 'rejected': True})
            continue
        result = processor.process_frame(frame, frame_idx=number)
        frames.append({'new': list(result.get('new_tracks') or []), 'rejected': False})
    return fps, frames, processor.scene_resets


def rejection_counts(label, frames):
    rejected = {
        number for number, frame in enumerate(frames, start=1) if frame['rejected']
    }
    labelled = set(label.corrupted_frames)
    return len(rejected & labelled), len(rejected - labelled), len(labelled)


def compare(clips_dir, labels, algorithms, trackers, settings=None):
    settings = dict(settings_from_args(None) if settings is None else settings)
    rows = []
    for algorithm in algorithms:
        for tracker in trackers:
            for label in labels:
                path = Path(clips_dir) / label.clip
                row = {'algorithm': algorithm, 'tracker': tracker, 'clip': label.clip}
                for name, filter_on in (('off', False), ('on', True)):
                    fps, frames, resets = run_clip(
                        path, label, algorithm, tracker, settings, filter_on
                    )
                    true_rej, false_rej, labelled = rejection_counts(label, frames)
                    row[name] = dict(
                        summarize(label, fps, frames),
                        true_rej=true_rej,
                        false_rej=false_rej,
                        labelled=labelled,
                        resets=resets,
                    )
                rows.append(row)
    return rows


def _ms(value):
    return '-' if value is None else '{:.0f}'.format(value)


def format_rows(rows):
    header = (
        '{:<8} {:<7} {:<26} {:>9} {:>7} {:>6} {:>8} {:>13} {:>9}'.format(
            'algo', 'tracker', 'clip', 'rej true', 'rej fls', 'FA',
            'missed', 'TTA ms', 'resets',
        )
    )
    lines = [
        'Each cell: filter OFF/ON. rej true = rejected labelled corrupted '
        'frames (of N); rej fls = rejected clean frames.',
        header,
        '-' * len(header),
    ]
    for row in rows:
        off, on = row['off'], row['on']
        lines.append(
            '{:<8} {:<7} {:<26} {:>9} {:>7} {:>6} {:>8} {:>13} {:>9}'.format(
                row['algorithm'],
                row['tracker'],
                row['clip'],
                '{}/{} of {}'.format(off['true_rej'], on['true_rej'], on['labelled']),
                '{}/{}'.format(off['false_rej'], on['false_rej']),
                '{}/{}'.format(off['false'], on['false']),
                '{}/{}'.format(off['missed'], on['missed']),
                '{}/{}'.format(_ms(off['tta_ms']), _ms(on['tta_ms'])),
                '{}/{}'.format(off['resets'], on['resets']),
            )
        )
    return lines


def _split(text):
    return [item.strip().lower() for item in text.split(',') if item.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('clips_dir')
    parser.add_argument('labels')
    parser.add_argument('--algorithms', default='subsense,gsoc,mog2')
    parser.add_argument('--trackers', default='simple,ocsort')
    parser.add_argument(
        '--clips', default='',
        help='comma-separated clip names (default: every labelled clip)',
    )
    parser.add_argument('--settings', help='JSON file with settings overrides')
    parser.add_argument(
        '--set', action='append', default=[], metavar='KEY=VALUE',
        help='override one setting (repeatable)',
    )
    parser.add_argument(
        '--zero-based-labels', action='store_true',
        help='label frame numbers start at 0',
    )
    parser.add_argument(
        '--deterministic', action=argparse.BooleanOptionalAction, default=True,
        help='single-threaded OpenCV and reseeded rand() (default ON)',
    )
    args = parser.parse_args(argv)
    labels = load_labels(args.labels, zero_based=args.zero_based_labels)
    if args.clips:
        wanted = set(_split(args.clips))
        labels = [label for label in labels if label.clip.lower() in wanted]
    threads = cv2.getNumThreads()
    configure_determinism(args.deterministic)
    try:
        print(mode_header(args.deterministic))
        rows = compare(
            args.clips_dir, labels, _split(args.algorithms), _split(args.trackers),
            settings_from_args(args),
        )
    finally:
        configure_determinism(False, threads=threads)
    print('\n'.join(format_rows(rows)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
