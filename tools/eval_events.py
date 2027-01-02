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

«пропущено» counts the objects the alarm never went off on: no box of an alerted identity ever covered them (tools.missed);
«без власної тривоги» counts those without an alert of their own. A label with ``events`` and ``gt`` (boxes per frame, as
datasets/clips/labels.json has) is scored object by object, one with ``night`` counts as a night event. A label without
boxes has one object, and any alerted box on the screen after its first frame counts as on it.

Use ``--zero-based-labels`` when frame numbers start at zero. Every clip is
processed by the same headless processor classes used by the application; no
Qt or GUI components are involved.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import csv
import ctypes
import ctypes.util
import itertools
import json
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

import cv2

from frame_processor import (
    DEFAULT_GSOC_SETTINGS,
    DEFAULT_MOG2_SETTINGS,
    DEFAULT_OCSORT_SETTINGS,
    DEFAULT_SUBSense_SETTINGS,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)
from corruption import CorruptionFilter
from tools import missed
from motion_confirmer import DEFAULTS as MOTION_DEFAULTS
from params import PARAM_SPECS, migrate_min_area_settings, migrate_morphology_settings
from stabilizer import FrameStabilizer


LOGGER = logging.getLogger(__name__)

# Deterministic evaluation (default ON in main): OpenCV runs single-threaded
# (GSOC masks differ between multithreaded runs), and the C runtime rand(),
# which pybgs SuBSENSE samples from, is reseeded before each processor is
# created, so SuBSENSE runs repeat within one process too.  The live app
# never calls this.
DETERMINISTIC_SEED = 1
_deterministic = False
_c_runtime = None
_c_runtime_failed = False


def _c_rand_runtime():
    global _c_runtime, _c_runtime_failed
    if _c_runtime is None and not _c_runtime_failed:
        name = 'ucrtbase' if sys.platform == 'win32' else ctypes.util.find_library('c')
        try:
            _c_runtime = ctypes.CDLL(name)
        except (OSError, TypeError) as error:
            _c_runtime_failed = True
            LOGGER.error('C runtime %s not loaded, rand() not reseeded: %s', name, error)
    return _c_runtime


def configure_determinism(enabled, threads=None):
    """Switch deterministic evaluation on or off.

    ON sets one OpenCV thread.  OFF restores ``threads`` when given (the
    count saved before switching ON); otherwise the thread count is kept.
    """
    global _deterministic
    _deterministic = bool(enabled)
    if _deterministic:
        cv2.setNumThreads(1)
    elif threads is not None:
        cv2.setNumThreads(int(threads))


def _reseed_c_rand():
    runtime = _c_rand_runtime()
    if runtime is not None:
        runtime.srand(DETERMINISTIC_SEED)


BASE_SETTINGS = {
    'background_frames': 100,
    'min_area_px': 10,
    'processing_max_dimension': 320,
    'rtsp_transport': 'tcp',
    'wind_stabilization': False,
    'tracker_iou_threshold': 0.3,
    'tracker_ioumin_threshold': 0.2,
    'tracker_confirm_n': 3,
    'tracker_confirm_m': 5,
    'tracker_max_age': 15,
    'tracker_type': 'simple',
    'alert_cooldown_s': 0.1,
}
BASE_SETTINGS.update(DEFAULT_MOG2_SETTINGS)
BASE_SETTINGS.update(DEFAULT_GSOC_SETTINGS)
BASE_SETTINGS.update(DEFAULT_SUBSense_SETTINGS)
BASE_SETTINGS.update(DEFAULT_OCSORT_SETTINGS)
for _key in (
    *MOTION_DEFAULTS,
    'tracker_sigma_floor_px',
    'tracker_max_step_bodies',
    'tracker_box_memory_s',
    'large_object_min_pct',
    'edge_entry_enabled',
    'second_look_enabled',
    'second_look_still',
    'second_look_restless',
    'tracker_edge_proof_enabled',
    'shadow_filter_enabled',
    'shadow_share',
    'shadow_correlation',
    'shadow_color_limit',
    'clean_mask_enabled',
    'clean_same_level',
    'clean_soft_pct',
    'clean_edge_limit',
    'clean_spread_limit',
    'clean_uncovered_ratio',
    'brightness_compensation_enabled',
    'light_switch_guard_enabled',
    'light_switch_warmup_s',
    'small_object_px',
    'tracker_max_age',
    'alert_dedup_iou',
    'ocsort_center_gate_bodies',
    'ocsort_ioumin_threshold',
    'blob_merge_distance',
):
    if _key in PARAM_SPECS:
        BASE_SETTINGS[_key] = PARAM_SPECS[_key].default


PROCESSOR_FACTORIES = {
    'mog2': MOG2FrameProcessor,
    'gsoc': GSOCFrameProcessor,
    'subsense': SubsenseFrameProcessor,
}

ALGORITHM_LABELS = {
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
    'clean',
    'blobs',
    'filter',
    'shadow',
    'track',
    'mask',
)


@dataclass(frozen=True)
class Label:
    clip: str
    first_frame: int
    fps: float = None
    motion_start_frame: int = None
    negative: bool = False
    kind: str = ''
    # Frames with injected corruption (P0.9); the filter should reject them.
    corrupted_frames: tuple = ()
    night: bool = False
    row: dict = field(default=None, compare=False)       # the whole label when it names boxes per frame (``gt``)

    def __post_init__(self):
        if self.first_frame < 1:
            raise ValueError('first_object_frame must be >= 1')
        if self.motion_start_frame is not None and self.motion_start_frame < 1:
            raise ValueError('motion_start_frame must be >= 1')


@dataclass
class ClipResult:
    name: str
    first_frame: int
    fps: float
    frame_count: int
    alerts: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)
    alert_details: list = field(default_factory=list)
    motion_start_frame: int = None
    negative: bool = False
    rejected_frames: list = field(default_factory=list)
    night: bool = False
    shown: list = field(default_factory=list)        # (frame, id, box) of every box of an alerted identity
    picture: tuple = None                            # (width, height) of the frames the boxes belong to
    scored: dict = None                              # with boxes per frame: objects, false alarms, repeated alerts

    @property
    def objects(self):
        """[(night, ever under an alerted box, had an alert of its own), ...]"""
        if self.scored is not None:
            return [(self.night, o['shown'], o['own']) for o in self.scored['objects']]
        return [] if self.negative else [(self.night, not self.missed, not self.no_own_alert)]

    @property
    def valid_alerts(self):
        return [alert for alert in self.alerts if alert[0] >= self.first_frame]

    @property
    def false_alarms(self):
        if self.scored is not None:
            return self.scored['false']
        if self.negative:
            return len(self.alerts)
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
    def no_own_alert(self):
        return not self.negative and not self.valid_alerts

    @property
    def missed(self):
        """The alarm never went off on it: also no box of an identity that had alerted earlier."""
        return self.no_own_alert and not any(frame >= self.first_frame for frame, _track, _box in self.shown)

    @property
    def duplicate_alerts(self):
        if self.scored is not None:
            return self.scored['duplicates']
        if self.negative:
            return 0
        return max(0, len(self.valid_alerts) - 1)

    @property
    def false_alarm_details(self):
        return [
            detail for detail in self.alert_details
            if detail.get('alerted', True)
            and (
                self.negative
                or int(detail.get('frame', 0)) < self.first_frame
            )
        ]

    @property
    def duplicate_alert_details(self):
        if self.negative:
            return []
        details = sorted(
            (
                detail for detail in self.alert_details
                if detail.get('alerted', True)
                and int(detail.get('frame', 0)) >= self.first_frame
            ),
            key=lambda detail: int(detail.get('frame', 0)),
        )
        return details[1:]

    @property
    def true_event_details(self):
        """Return the first alert that represents the labelled true event."""
        if self.negative:
            return []
        details = sorted(
            (
                detail for detail in self.alert_details
                if detail.get('alerted', True)
                and int(detail.get('frame', 0)) >= self.first_frame
            ),
            key=lambda detail: int(detail.get('frame', 0)),
        )
        return details[:1]

    @property
    def time_from_motion_start_frames(self):
        first = self.first_alert_frame
        if first is None or self.motion_start_frame is None:
            return None
        return first - int(self.motion_start_frame) + 1

    @property
    def time_from_motion_start_ms(self):
        frames = self.time_from_motion_start_frames
        return None if frames is None else frames * 1000.0 / max(self.fps, 1e-9)

    @property
    def negative_seconds(self):
        return self.frame_count / max(self.fps, 1e-9) if self.negative else 0.0

    @property
    def negative_minutes(self):
        return self.negative_seconds / 60.0

    @property
    def expected_events(self):
        return len(self.objects)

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
    no_own_alert: int = 0
    totals: dict = field(default_factory=dict)
    false_alarms: int = 0
    mean_tta_frames: float = None
    mean_tta_ms: float = None
    false_alarms_per_hour: float = 0.0
    stage_timings: dict = field(default_factory=dict)
    events: int = 0
    detections: int = 0
    duplicates: int = 0
    negative_minutes: float = 0.0
    false_alarm_rate_meaningful: bool = False

    @property
    def misses(self):
        """Alias used by the evaluation reports."""
        return self.missed


def _normalise_key(key):
    return str(key).strip().lower().replace(' ', '_')


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ('1', 'true', 'yes', 'y', 'on')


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
    motion_start = data.get('motion_start_frame', data.get('motion_start'))
    if motion_start in ('', None):
        motion_start = None
    else:
        motion_start = int(motion_start)
        if zero_based:
            motion_start += 1
    return Label(
        clip=clip,
        first_frame=first_frame,
        fps=None if fps is None else float(fps),
        motion_start_frame=motion_start,
        negative=_as_bool(data.get('negative', False)),
        kind=str(data.get('kind', '') or ''),
        night=_as_bool(data.get('night', False)),
        row=dict(data, clip=clip) if data.get('gt') and data.get('events') else None,
        corrupted_frames=tuple(
            frame + (1 if zero_based else 0)
            for frame in _frame_list(data.get('corrupted_frames'))
        ),
    )


def _frame_list(value):
    """Frame numbers from a JSON list/int or a CSV cell like '50,80' or '[50 80]'."""
    if value in (None, ''):
        return []
    if isinstance(value, (int, float)):
        return [int(value)]
    if isinstance(value, str):
        cleaned = value.strip().strip('[]()')
        for separator in (',', ';'):
            cleaned = cleaned.replace(separator, ' ')
        return [int(part) for part in cleaned.split()]
    return [int(frame) for frame in value]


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
        settings.update(migrate_morphology_settings(migrate_min_area_settings(overrides)))
    command_line = {}
    for override in getattr(args, 'set', None) or []:
        if '=' not in override:
            raise ValueError('expected key=value, got {!r}'.format(override))
        key, value = override.split('=', 1)
        command_line[key.strip()] = _parse_override(value)
    settings.update(migrate_morphology_settings(migrate_min_area_settings(command_line)))
    return settings


def create_processor(algorithm, tracker, settings):
    """Create and initialise a processor for one algorithm/tracker pair."""
    algorithm = algorithm.lower()
    if algorithm not in PROCESSOR_FACTORIES:
        raise ValueError('unknown algorithm: {}'.format(algorithm))
    processor_settings = dict(settings, tracker_type=tracker)
    if _deterministic:
        _reseed_c_rand()
    processor = PROCESSOR_FACTORIES[algorithm](processor_settings)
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


def clip_processing(settings, width, height):
    """Return (clip settings, resize target) for a clip of width x height.

    Size settings (``min_area_px`` included) are in processing pixels, so the
    settings are used as they are.  The resize target is 0 when no resize
    happens.
    """
    max_dimension = settings.get('processing_max_dimension', 0)
    if width <= 0 or height <= 0 or max_dimension <= 0:
        return settings, 0
    if max(width, height) <= max_dimension:
        return settings, 0
    return dict(settings), max_dimension


def make_clip_transform(settings, max_dimension, processor, stabilize=False):
    """Per-clip frame transform: downscale, corrupted-frame filter, stabilize.

    Same order and modules as CaptureWorker (the exposure guard and model run
    inside ``processor``).  When the stabilizer re-takes its reference the
    processor relearns its background.  The transform returns None for a
    frame the filter rejects.  Returns None when every frame passes through
    unchanged.
    """
    corruption_filter = CorruptionFilter(settings)
    if not stabilize and max_dimension <= 0 and not corruption_filter.enabled:
        return None
    stabilizer = (
        FrameStabilizer(dict(settings, wind_stabilization=True))
        if stabilize
        else None
    )

    def transform(frame):
        if max_dimension > 0:
            frame = prepare_processing_frame(frame, max_dimension)
        if not corruption_filter.process(frame).accepted:
            return None
        if stabilizer is not None:
            result = stabilizer.process(frame, processor.roi_zones)
            if result.rereferenced:
                processor.reset_for_scene_change()
            frame = result.frame
        return frame

    return transform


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


SKIPPED = object()          # a source frame the analysis stride leaves out


def strided(frames, stride):
    """Yield every ``stride``-th frame (1st, 1+stride, ...) and SKIPPED for the others.

    Frame numbers stay source frame numbers, as in the live worker, where the
    analysis stride skips frames but the clock keeps running.
    """
    stride = max(1, int(stride))
    for index, frame in enumerate(frames):
        yield frame if index % stride == 0 else SKIPPED


def analysis_settings(settings, fps, stride):
    """Settings for analysing every ``stride``-th frame: the tracker sees fps / stride."""
    return dict(settings, _capture_fps=round(float(fps) / max(1, int(stride)), 3))


def evaluate_clip(
    processor,
    frames,
    label,
    fps,
    artifact_filter=True,
    max_frames=None,
    transform=None,
    clips_dir=None,
):
    """Run one clip and return alert/timing metrics. ``clips_dir``: where the label's boxes per frame are."""
    alerts = []
    alert_details = []
    timings = {}
    frame_count = 0
    rejected_frames = []
    shown, picture = missed.ShownBoxes(), None
    skipped = 0
    for frame_number, frame in enumerate(frames, start=1):
        if max_frames is not None and frame_count >= max_frames:
            break
        if frame is SKIPPED:
            frame_count += 1
            skipped += 1
            continue
        # the processor counts analysed frames, as in the live worker; alerts and
        # time-to-alert stay in source frame numbers
        analysed_index = frame_number - skipped
        processing_frame = transform(frame) if transform is not None else frame
        if processing_frame is None:
            # Rejected by the corrupted-frame filter: never reaches the model.
            rejected_frames.append(frame_number)
            frame_count += 1
            continue
        if hasattr(processing_frame, 'shape'):
            picture = processing_frame.shape[1], processing_frame.shape[0]
        result = processor.process_frame(
            processing_frame,
            use_artifact_filter=artifact_filter,
            frame_idx=analysed_index,
            timestamp=(frame_number - 1) / max(float(fps), 1e-6),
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
                if detail.get('frame') == analysed_index
            ]
        for detail in details:
            detail['frame'] = frame_number
            detail.setdefault('box', None)
            detail.setdefault('active_ids', [])
            detail.setdefault('reason', 'new object')
            detail.setdefault('new', True)
            detail.setdefault('confirmed', True)
            detail.setdefault(
                'alerted', int(detail.get('id', -1)) in alerted_ids
            )
        alert_details.extend(details)
        shown.add(frame_number, result.get('confirmed_ids') or [], result.get('confirmed_boxes') or [], alerted_ids)
        for stage, milliseconds in (result.get('timings') or {}).items():
            timings.setdefault(stage, []).append(float(milliseconds))
    result = ClipResult(
        name=label.clip,
        first_frame=label.first_frame,
        fps=float(fps),
        frame_count=frame_count,
        alerts=alerts,
        timings=timings,
        alert_details=alert_details,
        motion_start_frame=label.motion_start_frame,
        negative=label.negative,
        rejected_frames=rejected_frames,
        night=label.night,
        shown=shown.rows,
        picture=picture,
    )
    if label.row is not None and clips_dir is not None:
        result.scored = score_objects(label.row, clips_dir, result)
    return result


def score_objects(row, clips_dir, result):
    """Every required object of a clip with boxes per frame."""
    from tools.opt import evaluate            # it imports this module

    gt = evaluate.load_gt(row, clips_dir)
    boxes = {(int(d['frame']), int(d.get('id', -1))): d.get('box') for d in result.alert_details}
    run = evaluate.ClipRun(row['clip'], alerts=[(frame, track, boxes.get((frame, track)))
                                                for frame, track in result.alerts])
    found = evaluate.score_clip(row, gt, run)
    seen = missed.shown_objects(row, gt, run, result.shown, result.picture)
    events = [event for event in found['events'] if event['tier'] == 'required']
    return {'false': found['false_alarms'], 'duplicates': sum(event['duplicates'] for event in found['events']),
            'objects': [{'id': event['object_id'], 'own': event['detected'],
                         'shown': event['object_id'] in seen} for event in events]}


def run_combination(clips_dir, labels, algorithm, tracker, settings, args):
    results = []
    for label in labels:
        path = Path(clips_dir) / label.clip
        fps, width, height = clip_metadata(path, label.fps or args.fps)
        clip_settings, resize_to = clip_processing(settings, width, height)
        stride = getattr(args, 'stride', None)
        if stride is not None:
            clip_settings = analysis_settings(clip_settings, fps, stride)
        processor = create_processor(algorithm, tracker, clip_settings)
        transform = make_clip_transform(
            clip_settings,
            resize_to,
            processor,
            stabilize=getattr(args, 'stabilize', False),
        )
        results.append(
            evaluate_clip(
                processor,
                iter_frames(path) if stride is None else strided(iter_frames(path), stride),
                label,
                fps,
                artifact_filter=not args.no_artifact_filter,
                max_frames=args.max_frames,
                transform=transform,
                clips_dir=clips_dir,
            )
        )
    return results


def summarize_combination(algorithm, tracker, results):
    totals = missed.totals([found for result in results for found in result.objects])
    events, lost, no_own = (sum(part[index] for part in totals.values()) for index in range(3))
    detections = events - lost
    duplicates = sum(result.duplicate_alerts for result in results)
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
    negative_minutes = sum(result.negative_minutes for result in results)
    negative_hours = negative_minutes / 60.0
    if negative_hours > 0.0:
        rate = false_alarms / negative_hours
    else:
        # Legacy behaviour for label files without negative clips: the rate is
        # still printed, but format_summary marks it statistically meaningless.
        rate = false_alarms / hours if hours > 0 else 0.0
    stage_timings = {}
    for result in results:
        for stage, values in result.timings.items():
            stage_timings.setdefault(stage, []).extend(values)
    return CombinationSummary(
        algorithm=algorithm,
        tracker=tracker,
        results=results,
        detected=detections,
        missed=lost,
        no_own_alert=no_own,
        totals=totals,
        false_alarms=false_alarms,
        mean_tta_frames=(
            sum(time_to_alert) / len(time_to_alert) if time_to_alert else None
        ),
        mean_tta_ms=(
            sum(time_to_alert_ms) / len(time_to_alert_ms) if time_to_alert_ms else None
        ),
        false_alarms_per_hour=rate,
        stage_timings={
            stage: sum(values) / len(values)
            for stage, values in stage_timings.items()
            if values
        },
        events=events,
        detections=detections,
        duplicates=duplicates,
        negative_minutes=negative_minutes,
        false_alarm_rate_meaningful=negative_minutes >= 10.0,
    )


def _format_number(value, digits=1):
    return '—' if value is None else '{:.{}f}'.format(value, digits)


def _percentile(values, fraction):
    """Linearly interpolated percentile for a non-empty list of numbers."""
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def format_blob_debug(detail, kind='false alarm'):
    """Report blob pixels, frame share, box density and track speed."""
    metrics = dict(detail.get('metrics') or {})
    box = detail.get('box') or (None, None, None, None)
    width = detail.get('bbox_width')
    height = detail.get('bbox_height')
    if width is None and box[0] is not None and box[2] is not None:
        width = float(box[2]) - float(box[0])
    if height is None and box[1] is not None and box[3] is not None:
        height = float(box[3]) - float(box[1])

    area = detail.get('area_px')
    area_pct = detail.get('area_pct_frame')
    frame_pixels = detail.get('frame_pixels')
    if area_pct is None and area is not None and frame_pixels:
        area_pct = 100.0 * float(area) / float(frame_pixels)

    speed = metrics.get('speed_body_s')
    if speed is None and metrics.get('speed') is not None and metrics.get('body'):
        speed = float(metrics['speed']) / float(metrics['body'])

    return (
        '{kind} frame {frame}: track {id} (raw {raw}) box={box} '
        'area={area}px ({area_pct}% frame) bbox={width}x{height} '
        'fill={fill} speed={speed}body/s '
        't_stat={t_stat:.2f} net/body={net_body:.3f} '
        'straightness={straightness:.3f} passing={reason} '
        'conditions={conditions}'.format(
            kind=kind,
            frame=int(detail.get('frame', 0)),
            id=int(detail.get('id', 0)),
            raw=detail.get('raw_id'),
            box=detail.get('box'),
            area=_format_number(area, 0),
            area_pct=_format_number(area_pct, 2),
            width=_format_number(width, 0),
            height=_format_number(height, 0),
            fill=_format_number(detail.get('fill_ratio'), 3),
            speed=_format_number(speed, 3),
            t_stat=float(metrics.get('t_stat', 0.0)),
            net_body=float(metrics.get('net_body', 0.0)),
            straightness=float(metrics.get('straightness', 0.0)),
            reason=metrics.get('reason', 'unknown'),
            conditions=metrics.get('conditions', {}),
        )
    )


def format_true_event_debug(detail):
    """Report the same blob diagnostics for the labelled true event."""
    return format_blob_debug(detail, 'true event')


def format_blob_distributions(summaries):
    """Print min/p10/median/p90/max of blob area and fill ratio by algorithm."""
    grouped = {}
    for summary in summaries:
        for result in summary.results:
            pairs = (
                ('false alarm', result.false_alarm_details),
                ('true event', result.true_event_details),
            )
            for kind, details in pairs:
                for detail in details:
                    area = detail.get('area_px')
                    fill = detail.get('fill_ratio')
                    if area is None or fill is None:
                        continue
                    grouped.setdefault((summary.algorithm, kind), []).append(
                        (float(area), float(fill))
                    )

    if not grouped:
        return ''

    quantiles = (0.0, 0.1, 0.5, 0.9, 1.0)
    header = (
        'algorithm', 'event', 'n',
        'area min', 'area p10', 'area median', 'area p90', 'area max',
        'fill min', 'fill p10', 'fill median', 'fill p90', 'fill max',
    )
    rows = []
    for (algorithm, kind), values in sorted(grouped.items()):
        areas = [area for area, _ in values]
        fills = [fill for _, fill in values]
        rows.append((
            ALGORITHM_LABELS.get(algorithm, algorithm),
            kind,
            str(len(values)),
            *(_format_number(_percentile(areas, fraction), 1)
              for fraction in quantiles),
            *(_format_number(_percentile(fills, fraction), 3)
              for fraction in quantiles),
        ))

    widths = [
        max(len(header[index]), *(len(row[index]) for row in rows))
        for index in range(len(header))
    ]
    lines = [
        '--- Blob metric distributions (processing pixels; synthetic clips) ---',
        '  '.join(
            value.ljust(widths[index]) for index, value in enumerate(header)
        ),
        '  '.join('-' * width for width in widths),
    ]
    lines.extend(
        '  '.join(value.ljust(widths[index]) for index, value in enumerate(row))
        for row in rows
    )
    return '\n'.join(lines)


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


def format_false_alarm_debug(detail, kind='false alarm'):
    """Report the confirmation evidence behind one false alarm or duplicate."""
    return format_blob_debug(detail, kind)


def format_summary(summary):
    title = '{} + {}'.format(
        ALGORITHM_LABELS.get(summary.algorithm, summary.algorithm),
        summary.tracker,
    )
    header = (
        'clip', 'frames', 'fps', 'first obj', 'motion start', 'first alert',
        'TTA frames', 'TTA ms', 'motion TTA', 'events', 'detections',
        'duplicates', 'negative min', 'false alarms', 'false alarms/h',
        missed.MISSED, missed.NO_OWN,
    )
    rows = []
    for result in summary.results:
        lost = sum(not found[1] for found in result.objects)
        no_own = sum(not found[2] for found in result.objects)
        rows.append((
            result.name,
            str(result.frame_count),
            '{:.1f}'.format(result.fps),
            str(result.first_frame),
            _format_number(result.motion_start_frame, 0),
            str(result.first_alert_frame or '—'),
            _format_number(result.time_to_alert_frames, 0),
            _format_number(result.time_to_alert_ms, 1),
            _format_number(result.time_from_motion_start_frames, 0),
            str(result.expected_events),
            str(result.expected_events - lost),
            str(result.duplicate_alerts),
            '{:.1f}'.format(result.negative_minutes),
            str(result.false_alarms),
            (
                _format_number(result.false_alarms_per_hour, 1)
                if summary.false_alarm_rate_meaningful else 'n/a'
            ),
            '—' if result.negative else str(lost),
            '—' if result.negative else str(no_own),
        ))
    rows.append((
        'ALL',
        str(sum(result.frame_count for result in summary.results)),
        '—',
        '—',
        '—',
        '—',
        _format_number(summary.mean_tta_frames, 1),
        _format_number(summary.mean_tta_ms, 1),
        '—',
        str(summary.events),
        str(summary.detections),
        str(summary.duplicates),
        '{:.1f}'.format(summary.negative_minutes),
        str(summary.false_alarms),
        (
            _format_number(summary.false_alarms_per_hour, 1)
            if summary.false_alarm_rate_meaningful else 'n/a'
        ),
        str(summary.missed),
        str(summary.no_own_alert),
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

    if summary.totals:
        lines.append(missed.totals_text(summary.totals))
    if not summary.false_alarm_rate_meaningful:
        lines.append(
            'False-alarm rate not statistically meaningful: negative video '
            '{:.2f} min < 10 min; raw false alarms={} '
            '(not statistically meaningful).'.format(
                summary.negative_minutes, summary.false_alarms,
            )
        )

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
        default='subsense,gsoc,mog2',
        help='comma-separated algorithms (default: subsense,gsoc,mog2)',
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
        '--stabilize',
        action='store_true',
        help='align frames to a reference with the app stabilizer before detection',
    )
    parser.add_argument(
        '--stride',
        type=int,
        default=None,
        help='analyse every Nth frame like the live analysis stride; the tracker '
        'gets fps / N (default: every frame, clip FPS not passed)',
    )
    parser.add_argument(
        '--max-frames',
        type=int,
        default=None,
        help='process at most this many frames per clip',
    )
    parser.add_argument(
        '--deterministic',
        action=argparse.BooleanOptionalAction,
        default=True,
        help='single-threaded OpenCV and reseeded rand() so GSOC and SuBSENSE '
        'repeat exactly (default ON; --no-deterministic uses all threads)',
    )
    return parser


def mode_header(deterministic):
    if deterministic:
        return 'mode: deterministic (OpenCV threads=1, rand() seed {})'.format(
            DETERMINISTIC_SEED
        )
    return 'mode: multithreaded (OpenCV threads={})'.format(cv2.getNumThreads())


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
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
    threads = cv2.getNumThreads()
    configure_determinism(args.deterministic)
    try:
        print(mode_header(args.deterministic))
        _run_report(args, labels, settings, algorithms, trackers)
    finally:
        configure_determinism(False, threads=threads)
    return 0


def _run_report(args, labels, settings, algorithms, trackers):
    summaries = []
    for algorithm, tracker in itertools.product(algorithms, trackers):
        results = run_combination(
            args.clips_dir, labels, algorithm, tracker, settings, args
        )
        summary = summarize_combination(algorithm, tracker, results)
        summaries.append(summary)
        print(format_summary(summary))
        if algorithm == 'mog2' and tracker == 'ocsort':
            for result in results:
                print(format_alert_timeline(result))
        for result in results:
            for detail in result.false_alarm_details:
                print(format_false_alarm_debug(detail, 'false alarm'))
            for detail in result.true_event_details:
                print(format_true_event_debug(detail))
            for detail in result.duplicate_alert_details:
                print(format_false_alarm_debug(detail, 'duplicate alert'))

    distributions = format_blob_distributions(summaries)
    if distributions:
        print(distributions)


if __name__ == '__main__':
    raise SystemExit(main())
