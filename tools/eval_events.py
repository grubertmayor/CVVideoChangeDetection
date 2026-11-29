"""Headless event evaluation for Frameguard processing cores.

Usage::

    python tools/eval_events.py clips/ labels.json \
        --algorithms mog2,gsoc --trackers simple,ocsort

The labels file may be JSON or CSV. Frame numbers are 1-based by default:

JSON mapping::

    {"clip1.mp4": 42, "clip2.mp4": {"first_frame": 17, "fps": 25}}

JSON list::

    [
      {"clip": "clip1.mp4", "first_object_frame": 42},
      {"clip": "clip2.mp4", "first_frame": 17, "fps": 25}
    ]

CSV::

    clip,first_object_frame,fps
    clip1.mp4,42,25

Use ``--zero-based-labels`` when frame numbers start at zero. Every clip is
processed by the same headless processor classes used by the application; no
Qt or GUI components are involved.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import csv
import itertools
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import cv2

from frame_processor import (
    DEFAULT_GSOC_SETTINGS,
    DEFAULT_MOG2_SETTINGS,
    DEFAULT_OCSORT_SETTINGS,
    DEFAULT_SUBSense_SETTINGS,
    FrameProcessor,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)


BASE_SETTINGS = {
    'background_frames': 100,
    'signal_frames': 10,
    'artifact_sensitivity': 50,
    'artifact_stable_frames': 3,
    'threshold': 40,
    'min_area': 10,
    'background_adaptation': 100,
    'processing_max_dimension': 320,
    'rtsp_transport': 'tcp',
    'corruption_laplacian_threshold': 0.0,
    'corruption_gradient_std_threshold': 0.0,
    'wind_stabilization': False,
    'tracker_iou_threshold': 0.3,
    'tracker_ioumin_threshold': 0.2,
    'tracker_confirm_n': 3,
    'tracker_confirm_m': 5,
    'tracker_min_displacement_bodies': 0.4,
    'tracker_max_age': 15,
    'tracker_type': 'simple',
    'alert_cooldown_s': 0.1,
}
BASE_SETTINGS.update(DEFAULT_MOG2_SETTINGS)
BASE_SETTINGS.update(DEFAULT_GSOC_SETTINGS)
BASE_SETTINGS.update(DEFAULT_SUBSense_SETTINGS)
BASE_SETTINGS.update(DEFAULT_OCSORT_SETTINGS)


PROCESSOR_FACTORIES = {
    'cvvideochange': FrameProcessor,
    'mog2': MOG2FrameProcessor,
    'gsoc': GSOCFrameProcessor,
    'subsense': SubsenseFrameProcessor,
}

ALGORITHM_LABELS = {
    'cvvideochange': 'CVVideoChange',
    'mog2': 'MOG2',
    'gsoc': 'GSOC',
    'subsense': 'SuBSENSE',
}

STAGE_ORDER = (
    'read',
    'blur',
    'apply',
    'thresh',
    'morph',
    'blobs',
    'filter',
    'track',
    'mask',
)


@dataclass(frozen=True)
class Label:
    clip: str
    first_frame: int
    fps: float = None

    def __post_init__(self):
        if self.first_frame < 1:
            raise ValueError('first_object_frame must be >= 1')


@dataclass
class ClipResult:
    name: str
    first_frame: int
    fps: float
    frame_count: int
    alerts: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)
    alert_details: list = field(default_factory=list)

    @property
    def valid_alerts(self):
        return [alert for alert in self.alerts if alert[0] >= self.first_frame]

    @property
    def false_alarms(self):
        return sum(1 for frame_number, _ in self.alerts if frame_number < self.first_frame)

    @property
    def first_alert_frame(self):
        valid = self.valid_alerts
        return min((alert[0] for alert in valid), default=None)

    @property
    def time_to_alert_frames(self):
        first = self.first_alert_frame
        return None if first is None else first - self.first_frame + 1

    @property
    def time_to_alert_ms(self):
        frames = self.time_to_alert_frames
        return None if frames is None else frames * 1000.0 / max(self.fps, 1e-9)

    @property
    def missed(self):
        return not self.valid_alerts

    @property
    def false_alarms_per_hour(self):
        hours = self.frame_count / max(self.fps, 1e-9) / 3600.0
        return self.false_alarms / hours if hours > 0 else 0.0


@dataclass
class CombinationSummary:
    algorithm: str
    tracker: str
    results: list
    detected: int = 0
    missed: int = 0
    false_alarms: int = 0
    mean_tta_frames: float = None
    mean_tta_ms: float = None
    false_alarms_per_hour: float = 0.0
    stage_timings: dict = field(default_factory=dict)


def _normalise_key(key):
    return str(key).strip().lower().replace(' ', '_')


def _entry_from_mapping(data, zero_based=False):
    first_frame = None
    for key in ('first_object_frame', 'first_frame', 'frame', 'frame_number'):
        if key in data:
            first_frame = int(data[key])
            break
    if first_frame is None:
        raise ValueError('label entry is missing first_object_frame')
    if zero_based:
        first_frame += 1
    clip = None
    for key in ('clip', 'path', 'name', 'file'):
        if key in data:
            clip = str(data[key])
            break
    if not clip:
        raise ValueError('label entry is missing clip')
    fps = data.get('fps')
    return Label(clip, first_frame, None if fps is None else float(fps))


def load_labels(path, zero_based=False):
    """Load clips and their first real-object frame from JSON or CSV."""
    path = Path(path)
    if path.suffix.lower() == '.csv':
        labels = []
        with path.open(newline='', encoding='utf-8') as stream:
            for row in csv.DictReader(stream):
                data = {_normalise_key(key): value for key, value in row.items()}
                labels.append(_entry_from_mapping(data, zero_based))
        return labels

    with path.open(encoding='utf-8') as stream:
        data = json.load(stream)

    if isinstance(data, dict):
        labels = []
        for clip, value in data.items():
            if isinstance(value, dict):
                entry = dict(value)
                entry.setdefault('clip', clip)
            else:
                entry = {'clip': clip, 'first_object_frame': value}
            labels.append(_entry_from_mapping(entry, zero_based))
        return labels

    if isinstance(data, list):
        return [
            _entry_from_mapping(
                {_normalise_key(key): value for key, value in entry.items()},
                zero_based,
            )
            for entry in data
        ]

    raise ValueError('labels file must contain a JSON object, JSON list, or CSV rows')


def _parse_override(value):
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def settings_from_args(args):
    settings = dict(BASE_SETTINGS)
    path = getattr(args, 'settings', None)
    if path:
        with Path(path).open(encoding='utf-8') as stream:
            overrides = json.load(stream)
        if not isinstance(overrides, dict):
            raise ValueError('settings file must contain a JSON object')
        settings.update(overrides)
    for override in getattr(args, 'set', None) or []:
        if '=' not in override:
            raise ValueError('expected key=value, got {!r}'.format(override))
        key, value = override.split('=', 1)
        settings[key.strip()] = _parse_override(value)
    return settings


def create_processor(algorithm, tracker, settings):
    """Create and initialise a processor for one algorithm/tracker pair."""
    algorithm = algorithm.lower()
    if algorithm not in PROCESSOR_FACTORIES:
        raise ValueError('unknown algorithm: {}'.format(algorithm))
    processor_settings = dict(settings, tracker_type=tracker)
    processor = PROCESSOR_FACTORIES[algorithm](processor_settings)
    if algorithm == 'cvvideochange':
        processor.start_calibration(processor_settings['background_frames'])
    else:
        processor.start_detection()
    return processor


def prepare_processing_frame(frame, max_dimension):
    height, width = frame.shape[:2]
    longest_side = max(height, width)
    if max_dimension <= 0 or longest_side <= max_dimension:
        return frame
    scale = max_dimension / longest_side
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return cv2.resize(frame, size, interpolation=cv2.INTER_AREA)


def processing_settings(settings, source_frame, processing_frame):
    if settings.get('processing_max_dimension', 0) <= 0:
        return settings
    if source_frame.shape[:2] == processing_frame.shape[:2]:
        return settings
    source_area = source_frame.shape[0] * source_frame.shape[1]
    processing_area = processing_frame.shape[0] * processing_frame.shape[1]
    updated = dict(settings)
    updated['min_area'] = max(
        1,
        round(settings['min_area'] * processing_area / source_area),
    )
    return updated


def iter_frames(path):
    capture = cv2.VideoCapture(str(path))
    try:
        while True:
            ret, frame = capture.read()
            if not ret:
                break
            yield frame
    finally:
        capture.release()


def clip_metadata(path, fallback_fps):
    capture = cv2.VideoCapture(str(path))
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        width = capture.get(cv2.CAP_PROP_FRAME_WIDTH)
        height = capture.get(cv2.CAP_PROP_FRAME_HEIGHT)
    finally:
        capture.release()
    if not fps or fps <= 0:
        fps = fallback_fps
    return float(fps), int(width or 0), int(height or 0)


def evaluate_clip(
    processor,
    frames,
    label,
    fps,
    artifact_filter=True,
    max_frames=None,
    transform=None,
):
    """Run one clip and return alert/timing metrics."""
    alerts = []
    alert_details = []
    timings = {}
    frame_count = 0
    for frame_number, frame in enumerate(frames, start=1):
        if max_frames is not None and frame_count >= max_frames:
            break
        processing_frame = transform(frame) if transform is not None else frame
        result = processor.process_frame(
            processing_frame,
            use_artifact_filter=artifact_filter,
            frame_idx=frame_number,
        )
        frame_count += 1
        alerted_ids = {
            int(track_id) for track_id in result.get('new_tracks', [])
        }
        for track_id in sorted(alerted_ids):
            alerts.append((frame_number, track_id))
        details = list(result.get('alert_details') or [])
        if not details:
            processor_details = getattr(processor, 'alert_details', None) or []
            details = [
                dict(detail) for detail in processor_details
                if detail.get('frame') == frame_number
            ]
        for detail in details:
            detail.setdefault('frame', frame_number)
            detail.setdefault('box', None)
            detail.setdefault('active_ids', [])
            detail.setdefault('reason', 'new object')
            detail.setdefault('new', True)
            detail.setdefault('confirmed', True)
            detail.setdefault(
                'alerted', int(detail.get('id', -1)) in alerted_ids
            )
        alert_details.extend(details)
        for stage, milliseconds in (result.get('timings') or {}).items():
            timings.setdefault(stage, []).append(float(milliseconds))
    return ClipResult(
        name=label.clip,
        first_frame=label.first_frame,
        fps=float(fps),
        frame_count=frame_count,
        alerts=alerts,
        timings=timings,
        alert_details=alert_details,
    )


def run_combination(clips_dir, labels, algorithm, tracker, settings, args):
    results = []
    for label in labels:
        path = Path(clips_dir) / label.clip
        fps, width, height = clip_metadata(path, label.fps or args.fps)
        max_dimension = settings.get('processing_max_dimension', 0)
        transform = None
        clip_settings = settings
        if width > 0 and height > 0 and max_dimension > 0:
            if max(width, height) > max_dimension:
                scale = max_dimension / max(width, height)
                processed_width = max(1, round(width * scale))
                processed_height = max(1, round(height * scale))
                clip_settings = dict(settings)
                clip_settings['min_area'] = max(
                    1,
                    round(
                        settings['min_area']
                        * processed_width
                        * processed_height
                        / (width * height)
                    ),
                )
                transform = lambda frame: prepare_processing_frame(
                    frame, max_dimension
                )
        processor = create_processor(algorithm, tracker, clip_settings)
        results.append(
            evaluate_clip(
                processor,
                iter_frames(path),
                label,
                fps,
                artifact_filter=not args.no_artifact_filter,
                max_frames=args.max_frames,
                transform=transform,
            )
        )
    return results


def summarize_combination(algorithm, tracker, results):
    detected = sum(1 for result in results if not result.missed)
    time_to_alert = [
        result.time_to_alert_frames
        for result in results
        if result.time_to_alert_frames is not None
    ]
    time_to_alert_ms = [
        result.time_to_alert_ms
        for result in results
        if result.time_to_alert_ms is not None
    ]
    false_alarms = sum(result.false_alarms for result in results)
    hours = sum(
        result.frame_count / max(result.fps, 1e-9) / 3600.0
        for result in results
    )
    stage_timings = {}
    for result in results:
        for stage, values in result.timings.items():
            stage_timings.setdefault(stage, []).extend(values)
    return CombinationSummary(
        algorithm=algorithm,
        tracker=tracker,
        results=results,
        detected=detected,
        missed=len(results) - detected,
        false_alarms=false_alarms,
        mean_tta_frames=(
            sum(time_to_alert) / len(time_to_alert) if time_to_alert else None
        ),
        mean_tta_ms=(
            sum(time_to_alert_ms) / len(time_to_alert_ms) if time_to_alert_ms else None
        ),
        false_alarms_per_hour=false_alarms / hours if hours > 0 else 0.0,
        stage_timings={
            stage: sum(values) / len(values)
            for stage, values in stage_timings.items()
            if values
        },
    )


def _format_number(value, digits=1):
    return '—' if value is None else '{:.{}f}'.format(value, digits)


def format_alert_timeline(result):
    """Print every alert with identity, box, active ids and its reason."""
    lines = ['--- Alert timeline: {} ---'.format(result.name)]
    details = sorted(
        (
            detail for detail in result.alert_details
            if detail.get('alerted', True)
            and detail.get('new', True)
            and detail.get('confirmed', True)
        ),
        key=lambda detail: (int(detail.get('frame', 0)), int(detail.get('id', 0))),
    )
    if not details:
        lines.append('no alerts')
        return '\n'.join(lines)

    for index, detail in enumerate(details):
        prefix = 'second alert reason' if index == 1 else 'reason'
        lines.append(
            'frame {frame}: track {id} (raw {raw}) box={box} '
            'active={active} {prefix}={reason}'.format(
                frame=int(detail.get('frame', 0)),
                id=int(detail.get('id', 0)),
                raw=detail.get('raw_id'),
                box=detail.get('box'),
                active=list(detail.get('active_ids') or []),
                prefix=prefix,
                reason=detail.get('reason', 'unknown'),
            )
        )
    return '\n'.join(lines)


def format_summary(summary):
    title = '{} + {}'.format(
        ALGORITHM_LABELS.get(summary.algorithm, summary.algorithm),
        summary.tracker,
    )
    header = (
        'clip', 'frames', 'fps', 'first obj', 'first alert',
        'TTA frames', 'TTA ms', 'false alarms', 'false alarms/h', 'missed',
    )
    rows = []
    for result in summary.results:
        rows.append((
            result.name,
            str(result.frame_count),
            '{:.1f}'.format(result.fps),
            str(result.first_frame),
            str(result.first_alert_frame or '—'),
            _format_number(result.time_to_alert_frames, 0),
            _format_number(result.time_to_alert_ms, 1),
            str(result.false_alarms),
            _format_number(result.false_alarms_per_hour, 1),
            'yes' if result.missed else 'no',
        ))
    rows.append((
        'ALL',
        str(sum(result.frame_count for result in summary.results)),
        '—',
        '—',
        '—',
        _format_number(summary.mean_tta_frames, 1),
        _format_number(summary.mean_tta_ms, 1),
        str(summary.false_alarms),
        _format_number(summary.false_alarms_per_hour, 1),
        str(summary.missed),
    ))

    widths = [
        max(len(header[index]), *(len(row[index]) for row in rows))
        for index in range(len(header))
    ]
    lines = ['=== {} ==='.format(title)]
    lines.append('  '.join(value.ljust(widths[index]) for index, value in enumerate(header)))
    lines.append('  '.join('-' * width for width in widths))
    for row in rows:
        lines.append('  '.join(value.ljust(widths[index]) for index, value in enumerate(row)))

    stages = [
        (stage, summary.stage_timings[stage])
        for stage in STAGE_ORDER
        if stage in summary.stage_timings
    ]
    stages.extend(
        (stage, value)
        for stage, value in sorted(summary.stage_timings.items())
        if stage not in STAGE_ORDER
    )
    stage_text = ', '.join(
        '{}={:.2f}'.format(stage, value) for stage, value in stages
    ) or 'none'
    lines.append('Per-stage timing (ms, mean): ' + stage_text)
    return '\n'.join(lines)


def build_parser():
    parser = argparse.ArgumentParser(
        description='Evaluate change-detection latency and false alarms headlessly.'
    )
    parser.add_argument('clips_dir', help='folder containing clips')
    parser.add_argument('labels', help='JSON or CSV labels file')
    parser.add_argument(
        '--algorithms',
        default='cvvideochange,mog2,gsoc',
        help='comma-separated algorithms (default: cvvideochange,mog2,gsoc)',
    )
    parser.add_argument(
        '--trackers',
        default='simple,ocsort',
        help='comma-separated trackers (default: simple,ocsort)',
    )
    parser.add_argument('--settings', help='JSON file with settings overrides')
    parser.add_argument(
        '--set',
        action='append',
        default=[],
        metavar='KEY=VALUE',
        help='override one setting; can be repeated',
    )
    parser.add_argument('--fps', type=float, default=30.0, help='fallback clip FPS')
    parser.add_argument(
        '--zero-based-labels',
        action='store_true',
        help='interpret label frame numbers as zero-based',
    )
    parser.add_argument(
        '--no-artifact-filter',
        action='store_true',
        help='disable abrupt-frame filtering during evaluation',
    )
    parser.add_argument(
        '--max-frames',
        type=int,
        default=None,
        help='process at most this many frames per clip',
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    labels = load_labels(args.labels, zero_based=args.zero_based_labels)
    settings = settings_from_args(args)
    algorithms = [
        value.strip().lower()
        for value in args.algorithms.split(',')
        if value.strip()
    ]
    trackers = [
        value.strip().lower()
        for value in args.trackers.split(',')
        if value.strip()
    ]
    for algorithm, tracker in itertools.product(algorithms, trackers):
        results = run_combination(
            args.clips_dir, labels, algorithm, tracker, settings, args
        )
        print(format_summary(summarize_combination(algorithm, tracker, results)))
        if algorithm == 'mog2' and tracker == 'ocsort':
            for result in results:
                print(format_alert_timeline(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
