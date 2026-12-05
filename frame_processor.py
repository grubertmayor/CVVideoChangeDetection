"""
Frame processing algorithms for change detection.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)
import logging
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np

from library.Blob import extract_blobs
from library.DynamicData import DynamicData
from library.utils import StageTimer, filter_blobs, _get_morph_kernels
from motion_confirmer import (
    MotionConfirmer,
    DEFAULT_MAX_STEP_BODIES,
    DEFAULT_MIN_DISPLACEMENT_BODIES,
    DEFAULT_MIN_SIZE_GROWTH,
    DEFAULT_SIGMA_FLOOR_PX,
    DEFAULT_SIZE_GROWTH_CV,
    DEFAULT_STAT_WINDOW_MAX,
    DEFAULT_STAT_WINDOW_MIN,
    DEFAULT_STILLNESS_BODIES,
    DEFAULT_STRAIGHTNESS_MIN,
    DEFAULT_T_MIN,
    REFERENCE_FPS,
)
from params import PARAM_SPECS, model_restart_keys
from ocsort import ASSO_FUNCS, OCSort
from exposure_guard import (
    ABSORBED,
    JUMP,
    WARMUP_REASON_EXPOSURE,
    ExposureGuard,
    cell_means,
)
from roi import RoiMaskCache, normalize_rects

_LOGGER = logging.getLogger(__name__)

DEFAULT_WARMUP_FRAMES = 30


def _box_iou(first, second):
    x1 = max(first[0], second[0])
    y1 = max(first[1], second[1])
    x2 = min(first[2], second[2])
    y2 = min(first[3], second[3])
    intersection = max(0, x2 - x1) * max(0, y2 - y1)
    first_area = max(0.0, first[2] - first[0]) * max(0.0, first[3] - first[1])
    second_area = max(0.0, second[2] - second[0]) * max(0.0, second[3] - second[1])
    union = first_area + second_area - intersection
    return intersection / union if union > 0 else 0.0


def draw_boxes(frame, boxes, color=(100, 255, 100), thickness=1):
    """Draw confirmed boxes on a frame using OpenCV only."""
    for box in boxes:
        x1, y1, x2, y2 = box[:4]
        cv2.rectangle(
            frame,
            (int(x1), int(y1)),
            (int(x2), int(y2)),
            color,
            thickness,
        )
    return frame


DEFAULT_MOG2_SETTINGS = {
    'mog2_history': 500,
    'mog2_mixtures': 5,
    'mog2_background_ratio': 0.9,
    'mog2_var_threshold': 16.0,
    'mog2_var_threshold_gen': 9.0,
    'mog2_var_init': 15.0,
    'mog2_var_min': 4.0,
    'mog2_var_max': 75.0,
    'mog2_complexity_reduction': 0.05,
    'mog2_detect_shadows': True,
    'mog2_shadow_value': 127,
    'mog2_shadow_threshold': 0.5,
    'mog2_learning_rate': -1.0,
    'warmup_frames': DEFAULT_WARMUP_FRAMES,
    'preprocessing_blur_size': 5,
    'morph_open_size': 3,
    'morph_close_size': 11,
    'max_area': 0,
    'fill_ratio': 0.0,
}


DEFAULT_GSOC_SETTINGS = {
    'gsoc_motion_compensation': 0,
    'gsoc_samples': 20,
    'gsoc_replace_rate': 0.003,
    'gsoc_propagation_rate': 0.01,
    'gsoc_hits_threshold': 32,
    'gsoc_alpha': 0.01,
    'gsoc_beta': 0.0022,
    'gsoc_blinking_suppression_decay': 0.1,
    'gsoc_blinking_suppression_multiplier': 0.1,
    'gsoc_noise_removal_background': 0.0004,
    'gsoc_noise_removal_foreground': 0.0008,
    'gsoc_learning_rate': -1.0,
    'warmup_frames': DEFAULT_WARMUP_FRAMES,
    'preprocessing_blur_size': 5,
    'morph_open_size': 3,
    'morph_close_size': 11,
    'max_area': 0,
    'fill_ratio': 0.0,
}


DEFAULT_SUBSense_SETTINGS = {
    'subsense_rel_lbsp_threshold': 0.333,
    'subsense_desc_dist_threshold_offset': 3,
    'subsense_min_color_dist_threshold': 30,
    'subsense_bg_samples': 20,
    'subsense_required_bg_samples': 2,
    'subsense_samples_for_moving_avgs': 50,
    'warmup_frames': DEFAULT_WARMUP_FRAMES,
    'morph_open_size': 3,
    'morph_close_size': 7,
    'max_area': 0,
    'fill_ratio': 0.0,
}


DEFAULT_OCSORT_SETTINGS = {
    'ocsort_det_thresh': 0.8,
    'ocsort_fixed_score': 1.0,
    'ocsort_max_age': 15,  # legacy alias; tracker_max_age is authoritative
    'ocsort_min_hits': 3,
    'ocsort_iou_threshold': 0.3,
    'ocsort_delta_t': 3,
    'ocsort_asso_func': 'iou',
    'ocsort_inertia': 0.2,
    'ocsort_use_byte': False,
}

_SUBSENSE_CONFIG_LOCK = threading.Lock()


def _subsense_app_data_directory():
    for name in ('FRAMEGUARD_APP_DATA_DIR', 'LOCALAPPDATA', 'APPDATA', 'XDG_DATA_HOME'):
        value = os.environ.get(name)
        if value:
            directory = Path(value)
            if name == 'FRAMEGUARD_APP_DATA_DIR':
                return directory
            return directory / 'CVVideoChangeDetection'
    return Path.home() / '.cvvideochangedetection'


def _writable_subsense_directory(directory):
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / '.frameguard-write-test'
        probe.write_text('', encoding='utf-8')
        probe.unlink()
        return directory
    except OSError:
        fallback = Path(tempfile.gettempdir()) / 'CVVideoChangeDetection'
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _write_subsense_config(settings):
    """Write the XML that pybgs SuBSENSE reads when its model is constructed."""
    directory = _writable_subsense_directory(_subsense_app_data_directory())
    config_directory = directory / 'config'
    config_directory.mkdir(parents=True, exist_ok=True)
    config_path = config_directory / 'SuBSENSE.xml'
    values = (
        ('fRelLBSPThreshold', repr(float(settings.get(
            'subsense_rel_lbsp_threshold', DEFAULT_SUBSense_SETTINGS[
                'subsense_rel_lbsp_threshold'
            ]
        )))),
        ('nDescDistThresholdOffset', int(settings.get(
            'subsense_desc_dist_threshold_offset',
            DEFAULT_SUBSense_SETTINGS['subsense_desc_dist_threshold_offset'],
        ))),
        ('nMinColorDistThreshold', int(settings.get(
            'subsense_min_color_dist_threshold',
            DEFAULT_SUBSense_SETTINGS['subsense_min_color_dist_threshold'],
        ))),
        ('nBGSamples', int(settings.get(
            'subsense_bg_samples',
            DEFAULT_SUBSense_SETTINGS['subsense_bg_samples'],
        ))),
        ('nRequiredBGSamples', int(settings.get(
            'subsense_required_bg_samples',
            DEFAULT_SUBSense_SETTINGS['subsense_required_bg_samples'],
        ))),
        ('nSamplesForMovingAvgs', int(settings.get(
            'subsense_samples_for_moving_avgs',
            DEFAULT_SUBSense_SETTINGS['subsense_samples_for_moving_avgs'],
        ))),
        ('showOutput', 0),
    )
    lines = ['<?xml version="1.0"?>', '<opencv_storage>']
    lines.extend('<{}>{}</{}>'.format(name, value, name) for name, value in values)
    lines.append('</opencv_storage>')
    config_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return directory


def create_subsense_model(settings):
    """Create pybgs.SuBSENSE from a writable cwd without leaking that chdir."""
    directory = _write_subsense_config(settings)
    import pybgs
    with _SUBSENSE_CONFIG_LOCK:
        previous_directory = os.getcwd()
        try:
            os.chdir(str(directory))
            return pybgs.SuBSENSE()
        finally:
            os.chdir(previous_directory)


def motion_confirmer_from_settings(
    settings, min_hits=None, frame_size=None, fps=None
):
    """Build the shared statistical gate from registered tracking settings.

    Replaced heuristic keys (motion window, path efficiency, direction
    consistency and edge gating) are deliberately not read.
    """
    capture_fps = fps
    if capture_fps is None:
        capture_fps = settings.get('_capture_fps', REFERENCE_FPS)
    return MotionConfirmer(
        min_hits=int(
            min_hits if min_hits is not None else settings.get(
                'tracker_confirm_n', 3
            )
        ),
        min_displacement_bodies=settings.get(
            'tracker_min_displacement_bodies', DEFAULT_MIN_DISPLACEMENT_BODIES
        ),
        t_min=settings.get('tracker_t_stat_min', DEFAULT_T_MIN),
        straightness_min=settings.get(
            'tracker_straightness_min', DEFAULT_STRAIGHTNESS_MIN
        ),
        stat_window_min=settings.get(
            'tracker_stat_window_min', DEFAULT_STAT_WINDOW_MIN
        ),
        stat_window_max=settings.get(
            'tracker_stat_window_max', DEFAULT_STAT_WINDOW_MAX
        ),
        sigma_floor_px=settings.get(
            'tracker_sigma_floor_px', DEFAULT_SIGMA_FLOOR_PX
        ),
        fps=capture_fps,
        frame_size=frame_size,
        min_size_growth=settings.get(
            'tracker_min_size_growth', DEFAULT_MIN_SIZE_GROWTH
        ),
        size_growth_cv=settings.get(
            'tracker_size_growth_cv', DEFAULT_SIZE_GROWTH_CV
        ),
        stillness_bodies=settings.get(
            'tracker_stillness_bodies', DEFAULT_STILLNESS_BODIES
        ),
        max_step_bodies=settings.get(
            'tracker_max_step_bodies', DEFAULT_MAX_STEP_BODIES
        ),
    )


class StickyIdentityTracker:
    """Keep one alert identity across tracker gaps and box splits.

    The native trackers may retire an id while the physical object is still
    visible, or split one merged blob into several fresh raw tracks.  Counting
    those raw ids as new events creates duplicate alerts.  This class maps raw
    tracks back to a retained identity by size-normalised centre continuity,
    keeps the identity confirmed while it is alive, and re-runs the shared
    statistical gate on the combined history when a raw id changes.  It never
    filters an alert by IoU or proximity alone: it only preserves identity.
    """

    MATCH_BODIES = 1.5
    # A raw-id handover is only trusted for a short tracker gap.  Longer gaps
    # are treated as a new physical object so a delayed second object cannot
    # inherit the first object's alert identity.
    HANDOVER_GAP_FRAMES = 10
    # An ALERTED identity is reused only when it was lost for fewer than
    # reuse_frames frames AND the new box is similar (area ratio and centre
    # distance below); otherwise the box is a new object: new identity,
    # statistical confirmation, a new alert (a duplicate beats a miss).
    REUSE_AREA_RATIO = 2.0
    REUSE_CENTER_HEIGHTS = 1.0

    def __init__(self, max_age=15, confirmer=None, reuse_frames=None):
        self.max_age = max(1, int(max_age))
        self.confirmer = confirmer if confirmer is not None else MotionConfirmer()
        # None: unrestricted reuse (the behaviour before tracker_identity_reuse_frames)
        self.reuse_frames = None if reuse_frames is None else max(0, int(reuse_frames))
        self.reset()

    @classmethod
    def _similar(cls, old, new):
        old_area = max(1e-9, (old[2] - old[0]) * (old[3] - old[1]))
        new_area = max(1e-9, (new[2] - new[0]) * (new[3] - new[1]))
        if max(old_area, new_area) / min(old_area, new_area) > cls.REUSE_AREA_RATIO:
            return False
        first, second = cls._center(old), cls._center(new)
        distance = ((first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2) ** 0.5
        return distance <= cls.REUSE_CENTER_HEIGHTS * max(1.0, float(old[3]) - float(old[1]))

    def _reuse_allowed(self, identity, box, frame_index):
        """May ``box`` continue ``identity``?  Only alerted identities are restricted."""
        if self.reuse_frames is None or not identity['ever_confirmed'] or box is None or identity['box'] is None:
            return True
        # processed frames, not frame numbers: frames skipped upstream (corrupt) are not a loss
        lost = self._tick - identity.get('last_box_tick', self._tick) - 1
        if lost <= 0:
            return True
        return lost < self.reuse_frames and self._similar(identity['box'], box)

    def reset(self):
        self._tick = 0               # frames closed by finish_frame()
        self.identities = {}
        self._raw_to_id = {}
        self._next_id = 1
        self._frame_decisions = []
        self.alert_details = []
        self.confirmed_tracks = {}
        self.observed_tracks = {}    # every identity with a box this frame, confirmed or not
        self.active_ids = []

    @staticmethod
    def _center(box):
        return ((float(box[0]) + float(box[2])) / 2.0,
                (float(box[1]) + float(box[3])) / 2.0)

    @staticmethod
    def _body(box):
        return max(abs(float(box[2]) - float(box[0])),
                   abs(float(box[3]) - float(box[1])))

    @classmethod
    def _predict_box(cls, frames, frame_index):
        items = sorted(
            (int(frame), tuple(box))
            for frame, box in frames.items()
            if box is not None
        )
        if not items:
            return None
        last_frame, last_box = items[-1]
        center = cls._center(last_box)
        velocity = (0.0, 0.0)
        if len(items) >= 2:
            previous_frame, previous_box = items[-2]
            elapsed = max(1, last_frame - previous_frame)
            previous_center = cls._center(previous_box)
            velocity = (
                (center[0] - previous_center[0]) / elapsed,
                (center[1] - previous_center[1]) / elapsed,
            )
        delta = max(0, int(frame_index) - last_frame)
        return (
            last_box[0] + velocity[0] * delta,
            last_box[1] + velocity[1] * delta,
            last_box[2] + velocity[0] * delta,
            last_box[3] + velocity[1] * delta,
        )

    @classmethod
    def _identity_distance(cls, frames, frame_index, box):
        predicted = cls._predict_box(frames, frame_index)
        if predicted is None or box is None:
            return float('inf')
        first = cls._center(predicted)
        second = cls._center(box)
        distance = ((first[0] - second[0]) ** 2 +
                    (first[1] - second[1]) ** 2) ** 0.5
        body = max(cls._body(predicted), cls._body(box), 1.0)
        return distance / body

    def _retain_frames(self, frames):
        limit = max(self.confirmer.stat_window_max + 2, 4)
        ordered = sorted(frames, key=lambda value: int(value))
        return {frame: frames[frame] for frame in ordered[-limit:]}

    def _metrics(self, frames, frame_index, observed=False):
        """Statistics over the last window frames; observed=True (a track
        re-associated after a gap): over the last window OBSERVED frames, so
        the statistics continue from the old track instead of restarting."""
        window = max(self.confirmer.stat_window_max, self.confirmer.min_hits)
        if observed:
            indices = sorted(int(f) for f, b in frames.items() if b is not None and int(f) <= int(frame_index))
            indices = indices[-window:]
            return self.confirmer.metrics([frames.get(i) for i in indices], indices)
        first = int(frame_index) - window + 1
        indices = list(range(first, int(frame_index) + 1))
        boxes = [frames.get(index) for index in indices]
        return self.confirmer.metrics(boxes, indices)

    @staticmethod
    def _diagnostic_metrics(metrics):
        body = float(metrics.get('body', 0.0))
        speed = float(metrics.get('speed', 0.0))
        return {
            't_stat': float(metrics.get('t_stat', 0.0)),
            'net_body': float(metrics.get('net_body', 0.0)),
            'straightness': float(metrics.get('straightness', 0.0)),
            'max_step': float(metrics.get('max_step', 0.0)),
            'speed': speed,
            'body': body,
            'speed_body_frame': speed / body if body > 0.0 else 0.0,
            'conditions': dict(metrics.get('conditions') or {}),
            'reason': metrics.get('reason', 'insufficient_history'),
            'points': int(metrics.get('points', 0)),
        }

    def _is_confirmed(self, frames, frame_index, continuation):
        return bool(self._metrics(frames, frame_index)['confirmed'])

    def observe(
        self, raw_id, box, frames, frame_index, raw_confirmed, coasting=False
    ):
        """Observe one raw track and return its effective alert decision."""
        frame_index = int(frame_index)
        raw_id = None if raw_id is None else int(raw_id)
        identity = None
        continuation = False
        detached = False
        if raw_id is not None and raw_id in self._raw_to_id and not coasting and not self._reuse_allowed(
                self.identities[self._raw_to_id[raw_id]], box, frame_index):
            # the native tracker re-associated an alerted track to a different object
            del self._raw_to_id[raw_id]
            detached = True
        if raw_id is not None and raw_id in self._raw_to_id:
            identity = self.identities[self._raw_to_id[raw_id]]
            continuation = raw_id in identity['continued_raw_ids']
        elif detached:
            pass
        else:
            best_score = None
            for candidate in self.identities.values():
                if frame_index - candidate['last_frame'] > self.max_age:
                    continue
                if (
                    frame_index - candidate['last_box_frame']
                    > self.HANDOVER_GAP_FRAMES
                ):
                    continue
                if (
                    candidate['last_frame'] == frame_index
                    and candidate['had_box_this_frame']
                ):
                    continue
                if not self._reuse_allowed(candidate, box, frame_index):
                    continue
                score = self._identity_distance(
                    candidate['frames'], frame_index, box
                )
                if score > self.MATCH_BODIES:
                    continue
                if best_score is None or score < best_score:
                    best_score = score
                    identity = candidate
            continuation = identity is not None

        if identity is None:
            canonical_id = self._next_id
            self._next_id += 1
            identity = {
                'id': canonical_id,
                'raw_id': raw_id,
                'frames': {},
                'box': None,
                'last_frame': frame_index,
                'last_box_frame': frame_index,
                'confirmed': False,
                'ever_confirmed': False,
                'continued_raw_ids': set(),
                'had_box_this_frame': False,
                'since': frame_index if detached else None,
                'handovers': 0,
            }
            self.identities[canonical_id] = identity
        else:
            canonical_id = identity['id']
            identity['raw_id'] = raw_id if raw_id is not None else identity['raw_id']
            identity['last_frame'] = frame_index

        merged = dict(identity['frames'])
        since = identity.get('since')
        for observed_frame, observed_box in (frames or {}).items():
            if observed_box is not None and (since is None or int(observed_frame) >= since):
                merged[int(observed_frame)] = tuple(observed_box)
        identity['had_box_this_frame'] = not coasting and box is not None
        if identity['had_box_this_frame']:
            identity['last_box_tick'] = self._tick
            merged[frame_index] = tuple(box)
            identity['box'] = tuple(box)
            identity['last_box_frame'] = frame_index
        identity['frames'] = self._retain_frames(merged)
        if raw_id is not None:
            self._raw_to_id[raw_id] = canonical_id
            if continuation:
                if raw_id not in identity['continued_raw_ids']:
                    identity['handovers'] = identity.get('handovers', 0) + 1
                identity['continued_raw_ids'].add(raw_id)
            elif detached:
                # a detached track proves its own motion from here on
                identity['continued_raw_ids'].add(raw_id)
                continuation = True

        already_confirmed = identity['ever_confirmed']
        metrics = {}
        if already_confirmed:
            confirmed = True
        elif continuation:
            metrics = self._metrics(identity['frames'], frame_index,
                                    observed=identity.get('handovers', 0) > 0)
            confirmed = bool(metrics['confirmed'])
        else:
            confirmed = bool(raw_confirmed)
            if confirmed:
                # Raw confirmation already happened in the native tracker;
                # recompute the shared statistics here only for diagnostics.
                metrics = self._metrics(identity['frames'], frame_index)
        if confirmed:
            identity['confirmed'] = True
            identity['ever_confirmed'] = True

        first_confirmation = confirmed and not already_confirmed
        if already_confirmed:
            reason = 'same identity'
        elif first_confirmation and continuation:
            reason = 'sticky continuation from raw {}'.format(raw_id)
        elif first_confirmation:
            reason = 'new object'
        else:
            reason = 'candidate'

        decision = {
            'id': canonical_id,
            'raw_id': raw_id,
            'box': identity['box'],
            'frame': frame_index,
            'confirmed': confirmed,
            'new': first_confirmation,
            'coasting': bool(coasting or box is None),
            'reason': reason,
            'metrics': self._diagnostic_metrics(metrics),
        }
        self._frame_decisions.append(decision)
        self.alert_details.append({
            'frame': frame_index,
            'id': canonical_id,
            'raw_id': raw_id,
            'box': identity['box'],
            'reason': reason,
            'confirmed': confirmed,
            'new': first_confirmation,
            'active_ids': [],
            'metrics': decision['metrics'],
        })
        return decision

    def finish_frame(self, frame_index):
        """Close one frame and retire identities older than ``max_age``."""
        frame_index = int(frame_index)
        self._tick += 1
        self.confirmed_tracks = {
            decision['id']: decision['box']
            for decision in self._frame_decisions
            if decision['confirmed'] and not decision['coasting']
            and decision['box'] is not None
        }
        self.observed_tracks = {
            decision['id']: decision['box']
            for decision in self._frame_decisions
            if not decision['coasting'] and decision['box'] is not None
        }
        self.active_ids = sorted({
            decision['id'] for decision in self._frame_decisions
            if decision['confirmed']
        })
        # Only this frame's details are read (BaseProcessor._update_tracking);
        # older ones are dropped so a long stream does not grow the list.
        self.alert_details = [
            detail for detail in self.alert_details
            if detail['frame'] == frame_index
        ]
        for detail in self.alert_details:
            detail['active_ids'] = list(self.active_ids)

        retired = {
            identity_id for identity_id, identity in self.identities.items()
            if frame_index - identity['last_frame'] > self.max_age
        }
        if retired:
            for identity_id in retired:
                self.identities.pop(identity_id, None)
            self._raw_to_id = {
                raw_id: mapped_id for raw_id, mapped_id in self._raw_to_id.items()
                if mapped_id not in retired
            }
        self._frame_decisions = []
        return self.confirmed_tracks


class SimpleTracker:
    """IoU tracker with velocity-assisted association and motion confirmation."""

    def __init__(self):
        self.tracks = []
        self.next_id = 1
        self.max_age = 15
        self.frame_width = 640
        self.frame_height = 480
        self.iou_threshold = 0.3
        self.ioumin_threshold = 0.2
        self.confirm_n = 3
        self.confirm_m = 5
        self.center_gate = 2.5
        self.motion_confirmer = MotionConfirmer(min_hits=self.confirm_n)
        self._frame_idx = 0
        self._confirmed_tracks = {}
        self._newly_confirmed_ids = []

    def configure(
        self,
        iou_threshold,
        ioumin_threshold,
        confirm_n,
        confirm_m,
        displacement_pct=None,
        max_age=None,
        center_gate=2.5,
        motion_window=None,
        path_efficiency=None,
        direction_consistency=None,
        min_displacement_bodies=None,
        min_size_growth=None,
        size_growth_cv=None,
        stillness_bodies=None,
        gating_factor=None,
        net_displacement_pct=None,
        size_change_weight=None,
        t_stat_min=None,
        straightness_min=None,
        stat_window_min=None,
        stat_window_max=None,
        sigma_floor_px=None,
        max_step_bodies=None,
        fps=None,
    ):
        """Configure association and the shared statistical motion gate.

        Legacy heuristic, percent-of-diagonal and additive-size arguments are
        accepted for old callers but deliberately ignored.
        """
        self.iou_threshold = iou_threshold
        self.ioumin_threshold = ioumin_threshold
        self.confirm_n = max(1, int(confirm_n))
        self.confirm_m = max(self.confirm_n, int(confirm_m))
        self.center_gate = max(0.01, float(center_gate))
        self.motion_confirmer.configure(
            min_hits=self.confirm_n,
            min_displacement_bodies=min_displacement_bodies,
            min_size_growth=min_size_growth,
            size_growth_cv=size_growth_cv,
            stillness_bodies=stillness_bodies,
            t_min=t_stat_min,
            straightness_min=straightness_min,
            stat_window_min=stat_window_min,
            stat_window_max=stat_window_max,
            sigma_floor_px=sigma_floor_px,
            max_step_bodies=max_step_bodies,
            fps=fps,
        )
        if max_age is not None:
            self.max_age = max(1, int(max_age))
        history_length = max(self.confirm_m, self.motion_confirmer.stat_window_max)
        for track in self.tracks:
            for key in ('history', 'positions', 'frames'):
                track[key] = deque(track[key], maxlen=history_length)

    def set_frame_size(self, width, height):
        self.frame_width = width
        self.frame_height = height
        self.motion_confirmer.configure(frame_size=(width, height))

    def set_capture_fps(self, fps):
        """Scale confirmation windows and noise floor to the capture rate."""
        if fps and fps > 0:
            self.motion_confirmer.configure(fps=float(fps))
            history_length = max(
                self.confirm_m, self.motion_confirmer.stat_window_max
            )
            for track in self.tracks:
                for key in ('history', 'positions', 'frames'):
                    track[key] = deque(track[key], maxlen=history_length)

    def reset(self):
        self.tracks = []
        self.next_id = 1
        self._frame_idx = 0
        self._confirmed_tracks = {}
        self._newly_confirmed_ids = []

    @staticmethod
    def _center(box):
        return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)

    @staticmethod
    def _distance(first, second):
        return ((first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2) ** 0.5

    @staticmethod
    def _area(box):
        return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])

    def _iou(self, box1, box2):
        x1 = max(box1[0], box2[0])
        y1 = max(box1[1], box2[1])
        x2 = min(box1[2], box2[2])
        y2 = min(box1[3], box2[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        area1 = (box1[2] - box1[0]) * (box1[3] - box1[1])
        area2 = (box2[2] - box2[0]) * (box2[3] - box2[1])
        union = area1 + area2 - inter
        return inter / union if union > 0 else 0

    def _ioumin(self, box1, box2):
        x1 = max(box1[0], box2[0])
        y1 = max(box1[1], box2[1])
        x2 = min(box1[2], box2[2])
        y2 = min(box1[3], box2[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        area1 = (box1[2] - box1[0]) * (box1[3] - box1[1])
        area2 = (box2[2] - box2[0]) * (box2[3] - box2[1])
        return inter / min(area1, area2) if min(area1, area2) > 0 else 0

    def _new_track(self, box, frame_idx):
        history_length = max(self.confirm_m, self.motion_confirmer.stat_window_max)
        track = {
            'id': self.next_id,
            'box': tuple(box),
            'history': deque(maxlen=history_length),
            'positions': deque(maxlen=history_length),
            'frames': deque(maxlen=history_length),
            'missed': 0,
            'confirmed': False,
            'start_center': self._center(box),
            'velocity': None,
            'last_frame': frame_idx,
        }
        self.next_id += 1
        self._record_hit(track, box, frame_idx)
        return track

    def _last_valid_position(self, track):
        for box, frame_idx in zip(reversed(track['positions']), reversed(track['frames'])):
            if box is not None:
                return box, frame_idx
        return track['box'], track['last_frame']

    def _record_hit(self, track, box, frame_idx):
        previous_box, previous_frame = self._last_valid_position(track)
        if frame_idx > previous_frame:
            previous_center = self._center(previous_box)
            current_center = self._center(box)
            delta = frame_idx - previous_frame
            track['velocity'] = (
                (current_center[0] - previous_center[0]) / delta,
                (current_center[1] - previous_center[1]) / delta,
            )
        track['box'] = tuple(box)
        track['last_frame'] = frame_idx
        track['missed'] = 0
        track['history'].append(True)
        track['positions'].append(tuple(box))
        track['frames'].append(frame_idx)

    def _record_miss(self, track, frame_idx):
        track['missed'] += 1
        track['history'].append(False)
        track['positions'].append(None)
        track['frames'].append(frame_idx)

    def _predict_box(self, track, frame_idx):
        box, last_frame = self._last_valid_position(track)
        velocity = track.get('velocity')
        if velocity is None or frame_idx <= last_frame:
            return box
        delta = frame_idx - last_frame
        return (
            box[0] + velocity[0] * delta,
            box[1] + velocity[1] * delta,
            box[2] + velocity[0] * delta,
            box[3] + velocity[1] * delta,
        )

    def _match_score(self, track, box, frame_idx):
        return self._score_predicted(
            self._predict_box(track, frame_idx),
            self._last_valid_position(track)[1], box, frame_idx,
        )

    def _score_predicted(self, predicted, last_frame, box, frame_idx):
        center_distance = self._distance(self._center(predicted), self._center(box))
        size = max(
            predicted[2] - predicted[0], predicted[3] - predicted[1],
            box[2] - box[0], box[3] - box[1],
        )
        # A fast object can move more than one box width between frames. Scale
        # the centre gate by the frame-number delta so skipped frames never
        # cause an existing track to be replaced by a new identity.
        elapsed = max(1, frame_idx - last_frame)
        # _gated_pairs pre-checks this same gate in numpy: change both together.
        gate = max(self.center_gate * size, 8.0) * min(elapsed, 30)
        if center_distance > gate:
            return None
        iou = self._iou(predicted, box)
        ioumin = self._ioumin(predicted, box)
        overlap_score = max(iou, ioumin)
        if iou < self.iou_threshold and ioumin < self.ioumin_threshold:
            overlap_score = min(overlap_score, self.iou_threshold / 2.0)
        return overlap_score + (1.0 - center_distance / gate)

    def _gated_pairs(self, boxes, frame_idx):
        """(track index, box index, predicted box, last frame) of the pairs that
        may pass the centre gate (the formula of _score_predicted: change both
        together).  A vectorized pre-check with a small margin;
        _score_predicted then applies the exact gate, so the result equals
        scoring every pair."""
        if not self.tracks or not boxes:
            return []
        predictions = [
            (self._predict_box(track, frame_idx), self._last_valid_position(track)[1])
            for track in self.tracks
        ]
        predicted = np.array([p for p, _ in predictions], dtype=np.float64)
        elapsed = np.minimum(np.maximum(
            1, frame_idx - np.array([f for _, f in predictions], dtype=np.float64)
        ), 30)
        current = np.array(boxes, dtype=np.float64).reshape(-1, 4)
        size = np.maximum(
            np.maximum(predicted[:, 2] - predicted[:, 0], predicted[:, 3] - predicted[:, 1])[:, None],
            np.maximum(current[:, 2] - current[:, 0], current[:, 3] - current[:, 1])[None, :],
        )
        gate = np.maximum(self.center_gate * size, 8.0) * elapsed[:, None]
        dx = ((predicted[:, 0] + predicted[:, 2]) / 2.0)[:, None] - ((current[:, 0] + current[:, 2]) / 2.0)[None, :]
        dy = ((predicted[:, 1] + predicted[:, 3]) / 2.0)[:, None] - ((current[:, 1] + current[:, 3]) / 2.0)[None, :]
        near = np.sqrt(dx * dx + dy * dy) <= gate * (1.0 + 1e-9) + 1e-6
        return [
            (int(t), int(b), predictions[t][0], predictions[t][1])
            for t, b in zip(*np.nonzero(near))
        ]

    def _is_confirmed(self, track):
        if track['confirmed']:
            return True
        confirmer = self.motion_confirmer
        last_frame = track['frames'][-1]
        first_frame = last_frame - confirmer.stat_window_max + 1
        # Fewer observations than the confirmer requires: its answer is a
        # rejection ('insufficient_history'), so skip building the history.
        observed_count = sum(
            1 for frame_idx, box in zip(track['frames'], track['positions'])
            if box is not None and frame_idx >= first_frame
        )
        if observed_count < confirmer.required_observations:
            confirmer.reject_insufficient()
            return False
        # Rebuild a frame-aligned history: missing detections stay as None so
        # the shared MotionConfirmer can see pauses and gaps correctly.
        observed = dict(zip(track['frames'], track['positions']))
        frames = list(range(first_frame, last_frame + 1))
        boxes = [observed.get(frame_idx) for frame_idx in frames]
        return self.motion_confirmer.is_confirmed(boxes, frames)

    def update(self, boxes, frame_idx=None):
        if frame_idx is None:
            self._frame_idx += 1
            frame_idx = self._frame_idx
        else:
            frame_idx = int(frame_idx)
            self._frame_idx = frame_idx

        candidates = []
        for track_index, box_index, predicted, last_frame in self._gated_pairs(boxes, frame_idx):
            score = self._score_predicted(predicted, last_frame, boxes[box_index], frame_idx)
            if score is not None:
                candidates.append((score, track_index, box_index))

        candidates.sort(reverse=True)
        matched_tracks = set()
        matched_boxes = set()
        for _, track_index, box_index in candidates:
            if track_index in matched_tracks or box_index in matched_boxes:
                continue
            self._record_hit(self.tracks[track_index], boxes[box_index], frame_idx)
            matched_tracks.add(track_index)
            matched_boxes.add(box_index)

        for index, track in enumerate(self.tracks):
            if index not in matched_tracks:
                self._record_miss(track, frame_idx)

        for box_index, box in enumerate(boxes):
            if box_index not in matched_boxes:
                self.tracks.append(self._new_track(box, frame_idx))

        self.tracks = [
            track for track in self.tracks
            if track['missed'] < self.max_age or track['history'][-1]
        ]

        previous_ids = {
            track['id'] for track in self.tracks if track['confirmed']
        }
        for track in self.tracks:
            if self._is_confirmed(track):
                track['confirmed'] = True

        visible = [
            track for track in self.tracks
            if track['confirmed'] and track['history'][-1]
        ]
        self._confirmed_tracks = {track['id']: tuple(track['box']) for track in visible}
        self._newly_confirmed_ids = [
            track['id'] for track in visible if track['id'] not in previous_ids
        ]
        return [track['id'] for track in visible]

    def get_confirmed_count(self):
        return sum(1 for t in self.tracks if t['confirmed'])

    def get_alive_confirmed_tracks(self):
        """Confirmed, non-retired tracks, including coasting tracks."""
        return {
            track['id']: {
                'box': tuple(track['box']),
                'coasting': not track['history'][-1],
            }
            for track in self.tracks
            if track['confirmed']
        }

    def get_confirmed_tracks(self):
        return dict(self._confirmed_tracks)

    def get_confirmed_boxes(self):
        return list(self._confirmed_tracks.values())

    def get_newly_confirmed_ids(self):
        return list(self._newly_confirmed_ids)

    def get_track_states(self):
        """Expose all tracks, including candidates, for sticky identities."""
        states = []
        for track in self.tracks:
            observed = dict(zip(
                (int(frame) for frame in track['frames']), track['positions']
            ))
            states.append({
                'id': track['id'],
                'box': tuple(track['box']),
                'frames': observed,
                'confirmed': bool(track['confirmed']),
                'coasting': not bool(track['history'][-1]) if track['history'] else False,
            })
        return states

    def update_settings(self, settings):
        self.configure(
            settings.get('tracker_iou_threshold', 0.3),
            settings.get('tracker_ioumin_threshold', 0.2),
            settings.get('tracker_confirm_n', 3),
            settings.get('tracker_confirm_m', 5),
            max_age=settings.get(
                'tracker_max_age', settings.get('ocsort_max_age', 15)
            ),
            center_gate=settings.get('tracker_center_gate', 2.5),
            min_displacement_bodies=settings.get('tracker_min_displacement_bodies'),
            min_size_growth=settings.get('tracker_min_size_growth'),
            size_growth_cv=settings.get('tracker_size_growth_cv'),
            stillness_bodies=settings.get('tracker_stillness_bodies'),
            t_stat_min=settings.get('tracker_t_stat_min'),
            straightness_min=settings.get('tracker_straightness_min'),
            stat_window_min=settings.get('tracker_stat_window_min'),
            stat_window_max=settings.get('tracker_stat_window_max'),
            sigma_floor_px=settings.get('tracker_sigma_floor_px'),
            max_step_bodies=settings.get('tracker_max_step_bodies'),
            fps=settings.get('_capture_fps'),
        )


class OCSortTracker:
    """
    OC-SORT Tracker wrapper for compatibility with existing processor interface.
    
    Parameters:
        det_thresh: Detection confidence threshold (use 0.8 for our fixed score)
        max_age: Maximum frames to keep a track without updates
        min_hits: Minimum hits to confirm a track
        iou_threshold: IoU threshold for association
        delta_t: Time steps for velocity estimation
        asso_func: Association function ('iou', 'giou', 'ciou', 'diou', 'ct_dist')
        inertia: Weight for velocity direction consistency
        use_byte: Whether to use BYTE association for low-confidence detections
    """
    def __init__(self, settings, strict=False):
        self.settings = dict(settings)
        self.strict = bool(strict or settings.get('strict', False))
        self.tracker = None
        self.frame_idx = 0
        self._last_error_log = -float('inf')
        self.error_log_interval = 5.0
        self._confirmed_tracks = {}
        self._alive_confirmed_tracks = {}
        self._newly_confirmed_ids = []
        self._previous_ids = set()
        self.motion_confirmer = None
        self._init_tracker()

    @staticmethod
    def _max_age_from_settings(settings):
        """One frame count controls OC-SORT retirement and track memory."""
        value = settings.get('tracker_max_age', settings.get('ocsort_max_age', 15))
        return max(1, int(value))

    def _log_error(self, operation, error):
        if self.strict:
            raise error
        now = time.monotonic()
        if now - self._last_error_log < self.error_log_interval:
            return
        self._last_error_log = now
        _LOGGER.error('OC-SORT %s failed: %s', operation, error)

    def _init_tracker(self):
        try:
            min_hits = int(self.settings.get('ocsort_min_hits', 3))
            self.motion_confirmer = motion_confirmer_from_settings(
                self.settings,
                min_hits=min_hits,
                fps=self.settings.get('_capture_fps'),
            )
            self.tracker = OCSort(
                det_thresh=self.settings.get('ocsort_det_thresh', 0.8),
                max_age=self._max_age_from_settings(self.settings),
                min_hits=min_hits,
                iou_threshold=self.settings.get('ocsort_iou_threshold', 0.3),
                delta_t=self.settings.get('ocsort_delta_t', 3),
                asso_func=self.settings.get('ocsort_asso_func', 'iou'),
                inertia=self.settings.get('ocsort_inertia', 0.2),
                use_byte=self.settings.get('ocsort_use_byte', False),
                motion_confirmer=self.motion_confirmer,
                center_gate_bodies=self.settings.get(
                    'ocsort_center_gate_bodies', 0.0
                ),
            )
        except Exception as error:
            self._log_error('initialization', error)
            self.tracker = None

    def configure(self, iou_threshold, ioumin_threshold, confirm_n, confirm_m, displacement_pct):
        # OC-SORT uses different parameters, but we keep this for compatibility
        if self.tracker:
            self.tracker.iou_threshold = iou_threshold
            self.tracker.min_hits = confirm_n
            self.tracker.max_age = confirm_m * 2  # approximate

    def update_settings(self, settings):
        """Update all OC-SORT specific settings."""
        self.settings = dict(settings)
        if not self.tracker:
            return
        try:
            for key in (
                'det_thresh', 'min_hits', 'iou_threshold',
                'delta_t', 'inertia', 'use_byte', 'center_gate_bodies',
            ):
                setting = 'ocsort_' + key
                if setting in settings:
                    setattr(self.tracker, key, settings[setting])
            self.tracker.max_age = self._max_age_from_settings(settings)
            min_hits = int(self.settings.get('ocsort_min_hits', 3))
            self.motion_confirmer = motion_confirmer_from_settings(
                self.settings,
                min_hits=min_hits,
                frame_size=getattr(self.motion_confirmer, 'frame_size', None),
                fps=self.settings.get(
                    '_capture_fps',
                    getattr(self.motion_confirmer, 'fps', REFERENCE_FPS),
                ),
            )
            self.tracker.min_hits = min_hits
            self.tracker.motion_confirmer = self.motion_confirmer
            if 'ocsort_asso_func' in settings:
                name = settings['ocsort_asso_func']
                if name not in ASSO_FUNCS:
                    raise ValueError('unknown OC-SORT association function: {}'.format(name))
                self.tracker.asso_func = ASSO_FUNCS[name]
        except Exception as error:
            self._log_error('settings update', error)

    def set_frame_size(self, width, height):
        if self.motion_confirmer is not None:
            self.motion_confirmer.configure(frame_size=(width, height))

    def set_capture_fps(self, fps):
        """Scale confirmation windows and noise floor to the capture rate."""
        if fps and fps > 0 and self.motion_confirmer is not None:
            self.motion_confirmer.configure(fps=float(fps))

    def reset(self):
        if self.tracker:
            self.tracker.reset()
        self._confirmed_tracks = {}
        self._alive_confirmed_tracks = {}
        self._newly_confirmed_ids = []
        self._previous_ids = set()

    def update(self, boxes, frame_idx=None):
        if frame_idx is None:
            self.frame_idx += 1
        else:
            self.frame_idx = int(frame_idx)
        if not self.tracker:
            return []

        dets = np.asarray(boxes, dtype=np.float32).reshape(-1, 4)
        # OC-SORT requires a five-column array even when there are no detections.
        fixed_score = self.settings.get('ocsort_fixed_score', 1.0)
        if len(dets):
            scores = np.full((len(dets), 1), fixed_score, dtype=np.float32)
            dets = np.concatenate([dets, scores], axis=1)
        else:
            dets = np.empty((0, 5), dtype=np.float32)

        try:
            result = self.tracker.update(dets)
            ids = [int(track_id) for track_id in result[:, 4]]
            alive = None
            if hasattr(self.tracker, 'get_alive_confirmed_tracks'):
                try:
                    alive = self.tracker.get_alive_confirmed_tracks()
                except Exception as error:
                    self._log_error('alive tracks', error)
            if not isinstance(alive, dict):
                alive = {
                    track_id: {
                        'box': tuple(float(value) for value in result[index, :4]),
                        'coasting': False,
                    }
                    for index, track_id in enumerate(ids)
                }
            self._alive_confirmed_tracks = {
                int(track_id): dict(info) for track_id, info in alive.items()
            }
            self._confirmed_tracks = {
                track_id: info['box']
                for track_id, info in self._alive_confirmed_tracks.items()
                if not info.get('coasting', False)
            }
            alive_ids = sorted(self._alive_confirmed_tracks)
            self._newly_confirmed_ids = [
                track_id for track_id in alive_ids
                if track_id not in self._previous_ids
            ]
            self._previous_ids = set(alive_ids)
            return [
                track_id for track_id in alive_ids
                if not self._alive_confirmed_tracks[track_id].get('coasting', False)
            ]
        except Exception as error:
            self._log_error('update', error)
            # Keep the last known confirmed state instead of making every box
            # vanish for a frame when the native tracker raises.
            self._newly_confirmed_ids = []
            return sorted(self._confirmed_tracks)

    def get_confirmed_count(self):
        if self.tracker:
            return self.tracker.get_confirmed_count()
        return 0

    def get_alive_confirmed_tracks(self):
        """Alive confirmed tracks, including coasting tracks."""
        if self.tracker:
            try:
                alive = self.tracker.get_alive_confirmed_tracks()
                if isinstance(alive, dict):
                    return alive
            except Exception as error:
                self._log_error('alive tracks', error)
        return dict(self._alive_confirmed_tracks)

    def get_confirmed_tracks(self):
        return dict(self._confirmed_tracks)

    def get_confirmed_boxes(self):
        return list(self._confirmed_tracks.values())

    def get_newly_confirmed_ids(self):
        return list(self._newly_confirmed_ids)

    def get_track_states(self):
        """Expose all OC-SORT tracks, including candidates, for sticky IDs."""
        if not self.tracker:
            return []
        states = []
        for track in self.tracker.trackers:
            frames = {
                self.frame_idx - (track.age - int(age)): tuple(float(value) for value in box[:4])
                for age, box in track.observations.items()
                if box is not None
            }
            states.append({
                'id': track.id + 1,
                'box': tuple(float(value) for value in track.last_observation[:4]),
                'frames': frames,
                'confirmed': bool(track.confirmed),
                'coasting': track.time_since_update > 0,
            })
        return states


def _legacy_aware_value(settings, new_key, legacy_key, new_default, legacy_default):
    """Resolve a newly exposed key without breaking older saved settings.

    Older settings may customize ``legacy_key`` while never having seen
    ``new_key``.  Keep that customization effective until the new key is set
    to a non-default value.
    """
    new_value = settings.get(new_key)
    legacy_value = settings.get(legacy_key)
    if new_value is None:
        return legacy_value if legacy_value is not None else new_default
    if (
        legacy_value is not None
        and legacy_value != legacy_default
        and new_value == new_default
    ):
        return legacy_value
    return new_value


def create_tracker(settings):
    """Create the tracker selected by the current settings."""
    if settings.get('tracker_type', 'simple') == 'ocsort':
        return OCSortTracker(settings)
    tracker = SimpleTracker()
    tracker.update_settings(settings)
    return tracker


def ensure_tracker(current_tracker, settings):
    """Replace the tracker only when the selected tracker type changed."""
    expected = OCSortTracker if settings.get('tracker_type', 'simple') == 'ocsort' else SimpleTracker
    if isinstance(current_tracker, expected):
        return current_tracker
    return create_tracker(settings)


class BaseProcessor:
    """Shared post-processing for all change-detection processors."""

    def __init__(self, settings):
        self.settings = dict(settings)
        self.blobs = []
        self.background_ready = False
        self.detection_enabled = False
        self.calibration_active = False
        self.calibration_target = 0
        self.calibration_count = 0
        self.calibration_sum = None
        self.calibration_samples = []
        self.merge_requested = False
        self.alert_confirmation_frames = settings['signal_frames']
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.active_ids = []
        self.warmup_target = self._warmup_target_from_settings(settings)
        self.warmup_count = 0
        self.warmup_active = False
        self.alert_cooldown_s = float(settings.get('alert_cooldown_s', 0.1))
        self.alert_dedup_iou = float(settings.get('alert_dedup_iou', 0.3))
        self.alerted_ids = set()
        self.recent_alert_boxes = []
        self._sticky = None
        self._fallback_frame = 0
        self.confirmed_tracks = {}
        self.alert_details = []
        self.tracker = create_tracker(settings)
        self.data = DynamicData().noVisual()
        self.roi_zones = []
        self.roi_mask_cache = RoiMaskCache()
        self.scene_resets = 0
        self.exposure_guard = ExposureGuard(settings)
        # WARMUP_REASON_EXPOSURE while a guard-triggered warm-up runs.
        self.warmup_reason = None

    def set_roi_zones(self, zones):
        """Replace committed ignore zones without touching model or warm-up."""
        self.roi_zones = normalize_rects(zones)

    def _roi_mask(self, array):
        return self.roi_mask_cache.get(
            self.roi_zones,
            array.shape[1],
            array.shape[0],
        )

    def _apply_roi_to_input(self, frame):
        if not self.roi_zones:
            return frame
        frame[self._roi_mask(frame) != 0] = 0
        return frame

    def _apply_roi_to_mask(self, mask):
        if not self.roi_zones:
            return mask
        mask[self._roi_mask(mask) != 0] = 0
        return mask

    def _box_center_in_roi(self, box, bgr_frame):
        """Return True when a track box center lands in a committed zone.

        Detection already zeroes the input and foreground inside committed
        zones, but tracking can extrapolate a box over a zone. This defensive
        check uses the same cached processing-resolution ROI mask so such a
        track produces neither a drawn box nor a new alert. Boxes whose center
        is outside zones are unaffected.
        """
        if not self.roi_zones:
            return False
        height, width = bgr_frame.shape[:2]
        if width <= 0 or height <= 0:
            return False
        x1, y1, x2, y2 = box
        center_x = int(round((float(x1) + float(x2)) / 2.0))
        center_y = int(round((float(y1) + float(y2)) / 2.0))
        if not (0 <= center_x < width and 0 <= center_y < height):
            return False
        return bool(self._roi_mask(bgr_frame)[center_y, center_x])

    @staticmethod
    def _warmup_target_from_settings(settings):
        value = settings.get('warmup_frames', DEFAULT_WARMUP_FRAMES)
        return max(0, int(value))

    def update_settings(self, settings):
        self.settings = dict(settings)
        self.alert_confirmation_frames = self.settings['signal_frames']
        self.alert_cooldown_s = float(self.settings.get('alert_cooldown_s', 0.1))
        self.alert_dedup_iou = float(self.settings.get('alert_dedup_iou', 0.3))
        if not self.detection_enabled and not self.warmup_active:
            self.warmup_target = self._warmup_target_from_settings(settings)
        self.exposure_guard.update_settings(self.settings)
        self.tracker = ensure_tracker(self.tracker, self.settings)
        self.tracker.update_settings(self.settings)

    def _restart_settings_changed(self, previous, algorithm):
        """True when a registry ``restarts_model`` key of ``algorithm`` changed."""
        return any(
            previous.get(key) != self.settings.get(key)
            for key in model_restart_keys(algorithm)
        )

    def start_warmup(self, frames=None):
        """Feed the model without producing tracks or alerts for ``frames`` frames."""
        if frames is not None:
            self.warmup_target = max(0, int(frames))
        self.warmup_count = 0
        self.warmup_active = self.warmup_target > 0
        self.calibration_active = self.warmup_active
        self.calibration_count = 0
        self.calibration_target = self.warmup_target
        self.tracker.reset()
        self.reset_alerts()

    def restart_warmup(self):
        """Restart warm-up only when detection is currently active."""
        if self.detection_enabled:
            self.start_warmup()

    def reset_for_scene_change(self, warmup_frames=None):
        """Relearn the background after a global scene change.

        Used when the whole image changes at once (camera bumped/re-aimed,
        exposure jump).  The background model is recreated and warm-up starts
        again, so no tracks or alerts survive.  ``warmup_frames`` overrides the
        warm-up length for this one warm-up only.  Returns True when a reset
        was performed (detection active), False otherwise.
        """
        if not self.detection_enabled:
            return False
        self._relearn_background(warmup_frames)
        self.scene_resets += 1
        return True

    def _guard_exposure(self, bgr_frame):
        """Feed the exposure guard; relearn the background on a jump."""
        warming = self.warmup_active or self.calibration_active
        if self.warmup_reason is not None and not warming:
            self.warmup_reason = None
        if not self.exposure_guard.enabled:
            return
        guard_warmup = self.warmup_reason == WARMUP_REASON_EXPOSURE and warming
        if not self.detection_enabled and not guard_warmup:
            # No model to protect; forget the level so a later start does not
            # compare against stale brightness.
            self.exposure_guard.forget_level()
            return
        keep = None
        if self.roi_zones:
            keep = (self._roi_mask(bgr_frame) == 0).astype(np.uint8)
        event = self.exposure_guard.observe(
            cell_means(bgr_frame, keep), in_guard_warmup=guard_warmup
        )
        if event == ABSORBED:
            self._exposure_changed_during_relearn()
        elif event == JUMP and self.reset_for_scene_change(
            self.exposure_guard.warmup_frames
        ):
            self.warmup_reason = WARMUP_REASON_EXPOSURE

    def _relearn_background(self, warmup_frames=None):
        reset_model = getattr(self, '_reset_model', None)
        if reset_model is not None:
            reset_model()  # recreates the model and restarts warm-up
        else:
            self.start_warmup()
        if warmup_frames is not None and self.warmup_active:
            # One-off length; _consume_warmup_frame restores the setting.
            self.warmup_target = max(0, int(warmup_frames))
            self.calibration_target = self.warmup_target

    def _exposure_changed_during_relearn(self):
        """Hook for a further jump while the background is being relearned."""

    def _consume_warmup_frame(self):
        if not self.warmup_active:
            return False
        self.warmup_count += 1
        self.calibration_count = self.warmup_count
        if self.warmup_count >= self.warmup_target:
            self.warmup_active = False
            self.calibration_active = False
            # A guard warm-up may be shorter; the next warm-up uses the
            # configured length again.
            self.warmup_target = self._warmup_target_from_settings(self.settings)
            self.reset_alerts()
        return True

    def cancel_calibration(self):
        self.calibration_active = False
        self.warmup_active = False
        self.calibration_count = 0
        self.warmup_count = 0
        self.reset_alerts()

    def reset_alerts(self):
        # track ids restart after this: consumers keyed by id (event screenshots) start over
        self.alert_generation = getattr(self, 'alert_generation', 0) + 1
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.active_ids = []
        self.alerted_ids.clear()
        self.recent_alert_boxes.clear()
        self.confirmed_tracks = {}
        self.alert_details = []
        if self._sticky is not None:
            self._sticky.reset()
        self.blobs.clear()
        self.data.nblobs = 0

    @staticmethod
    def _validate_frame(bgr_frame):
        if (
            not isinstance(bgr_frame, np.ndarray)
            or bgr_frame.dtype != np.uint8
            or bgr_frame.ndim != 3
            or bgr_frame.shape[2] != 3
            or bgr_frame.size == 0
        ):
            raise ValueError('Camera or video returned a frame with an invalid format.')

    @staticmethod
    def _apply_morphology(mask, open_size, close_size):
        open_kernel, close_kernel = _get_morph_kernels(open_size, close_size)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        return mask

    def _extract_blobs(self, mask, timer):
        self.blobs[:] = extract_blobs(
            mask,
            min_distance=int(self.settings.get('blob_merge_distance', 16)),
            min_area=self.settings['min_area_px'],
        )
        timer.lap('blobs')

    def _filter_blobs(self, bgr_frame, timer):
        max_area_pct = self.settings.get('max_area', 0)
        max_area_px = int(
            max_area_pct / 100.0 * bgr_frame.shape[0] * bgr_frame.shape[1]
        )
        self.blobs[:] = filter_blobs(
            self.blobs,
            max_area_px,
            self.settings.get('fill_ratio', 0.0),
        )
        timer.lap('filter')
        self.data.nblobs = len(self.blobs)
        for index, blob in enumerate(self.blobs):
            blob.id = index

    def _attach_blob_diagnostics(self, bgr_frame):
        """Add source-mask metrics to newly confirmed alert details."""
        frame_pixels = max(
            1, int(bgr_frame.shape[0]) * int(bgr_frame.shape[1])
        )
        for detail in self.alert_details:
            if not detail.get('new', True) or not detail.get('confirmed', True):
                continue
            detail['frame_pixels'] = frame_pixels
            box = detail.get('box')
            blob = None
            matched_box = None
            if box is not None and self.blobs:
                best_iou = 0.0
                for candidate in self.blobs:
                    candidate_box = (
                        candidate.minX, candidate.minY,
                        candidate.maxX, candidate.maxY,
                    )
                    score = _box_iou(box, candidate_box)
                    if score > best_iou:
                        best_iou = score
                        blob = candidate
                        matched_box = candidate_box
                if best_iou < 0.5:
                    blob = None
                    matched_box = None
            if blob is None:
                continue

            numeric = (int, float, np.integer, np.floating)
            width = int(matched_box[2]) - int(matched_box[0])
            height = int(matched_box[3]) - int(matched_box[1])
            box_area = width * height
            blob_area = getattr(blob, 'area', None)
            if not isinstance(blob_area, numeric):
                blob_area = box_area
            blob_fill = getattr(blob, 'fill', None)
            if not isinstance(blob_fill, numeric):
                blob_fill = blob_area / float(box_area) if box_area > 0 else 0.0
            detail['area_px'] = int(blob_area)
            detail['area_pct_frame'] = 100.0 * float(blob_area) / frame_pixels
            detail['bbox_width'] = width
            detail['bbox_height'] = height
            detail['fill_ratio'] = float(blob_fill)

    def _sticky_max_age(self):
        if isinstance(self.tracker, SimpleTracker):
            return self.tracker.max_age
        if isinstance(self.tracker, OCSortTracker):
            return self.tracker._max_age_from_settings(self.tracker.settings)
        return int(self.settings.get('tracker_max_age', 15))

    def _sticky_for_current_tracker(self):
        confirmer = getattr(self.tracker, 'motion_confirmer', None)
        if confirmer is None:
            confirmer = MotionConfirmer()
        max_age = self._sticky_max_age()
        reuse = int(self.settings.get(
            'tracker_identity_reuse_frames', PARAM_SPECS['tracker_identity_reuse_frames'].default))
        if (
            self._sticky is None
            or self._sticky.confirmer is not confirmer
            or self._sticky.max_age != max_age
        ):
            self._sticky = StickyIdentityTracker(max_age, confirmer, None if reuse < 0 else reuse)
        # a negative value (evaluation only, outside the UI range) keeps the unrestricted reuse
        self._sticky.reuse_frames = None if reuse < 0 else reuse
        return self._sticky

    def _tracking_frame_index(self, frame_idx):
        if frame_idx is not None:
            return int(frame_idx)
        if hasattr(self.tracker, 'frame_idx'):
            return int(self.tracker.frame_idx)
        if hasattr(self.tracker, '_frame_idx'):
            return int(self.tracker._frame_idx)
        self._fallback_frame += 1
        return self._fallback_frame

    def _native_track_states(self):
        """Return all raw track states, or None for a custom/mock tracker."""
        getter = getattr(self.tracker, 'get_track_states', None)
        if not callable(getter):
            return None
        try:
            states = getter()
        except Exception:
            return None
        if not isinstance(states, (list, tuple)):
            return None
        return list(states)

    @staticmethod
    def _alive_track_dict(tracker):
        getter = getattr(tracker, 'get_alive_confirmed_tracks', None)
        alive = getter() if callable(getter) else None
        if not isinstance(alive, dict):
            getter = getattr(tracker, 'get_confirmed_tracks', None)
            alive = getter() if callable(getter) else None
        return alive if isinstance(alive, dict) else {}

    def _update_tracking(self, bgr_frame, frame_idx, timer):
        detected = bool(self.blobs)
        self.tracker.set_frame_size(bgr_frame.shape[1], bgr_frame.shape[0])
        boxes = [(b.minX, b.minY, b.maxX, b.maxY) for b in self.blobs]
        self.tracker.update(boxes, frame_idx)

        tracking_frame = self._tracking_frame_index(frame_idx)
        states = self._native_track_states()
        sticky = self._sticky_for_current_tracker()
        legacy_new_ids = []
        if states is None:
            # Custom trackers and test doubles may only expose the legacy
            # confirmed/new-id interface.  Keep that path working unchanged.
            alive_tracks = self._alive_track_dict(self.tracker)
            self.confirmed_tracks = {
                int(track_id): info['box']
                for track_id, info in alive_tracks.items()
                if not info.get('coasting', False)
            }
            active_ids = [int(track_id) for track_id in alive_tracks]
            observed = dict(self.confirmed_tracks)
            self.alert_details = []
            getter = getattr(self.tracker, 'get_newly_confirmed_ids', None)
            if callable(getter):
                try:
                    legacy_new_ids = [int(track_id) for track_id in getter()]
                except Exception:
                    legacy_new_ids = []
        else:
            for state in states:
                sticky.observe(
                    state['id'],
                    state['box'],
                    state['frames'],
                    tracking_frame,
                    state['confirmed'],
                    coasting=state['coasting'],
                )
            sticky.finish_frame(tracking_frame)
            self.confirmed_tracks = dict(sticky.confirmed_tracks)
            observed = dict(sticky.observed_tracks)
            active_ids = sticky.active_ids
            self.alert_details = [
                detail for detail in sticky.alert_details
                if detail['frame'] == tracking_frame
            ]

        ignored_ids = set()
        confirmed_tracks = {}
        for track_id, box in self.confirmed_tracks.items():
            # Defensive ROI rule: a confirmed box whose center is inside a
            # committed ignore zone is suppressed for drawing and alerts.
            if self._box_center_in_roi(box, bgr_frame):
                ignored_ids.add(int(track_id))
                continue
            confirmed_tracks[int(track_id)] = box
        self.active_ids = sorted(
            int(track_id)
            for track_id in active_ids
            if int(track_id) not in ignored_ids
        )
        confirmed_boxes = [tuple(box) for box in confirmed_tracks.values()]
        # ids in the same order, for the labels on the canvas, and the boxes of every track
        # (also not yet confirmed: the event screenshots look for the earliest one); matched
        # by identity in _build_result
        track_boxes = {
            int(track_id): tuple(box) for track_id, box in observed.items()
            if int(track_id) not in ignored_ids and not self._box_center_in_roi(box, bgr_frame)
        }
        self._confirmed_box_ids = (confirmed_boxes, [int(track_id) for track_id in confirmed_tracks], track_boxes)
        now = time.monotonic()
        self.recent_alert_boxes = [
            (alerted_at, box)
            for alerted_at, box in self.recent_alert_boxes
            if now - alerted_at <= self.alert_cooldown_s
        ]

        candidates = [
            (int(detail['id']), detail)
            for detail in self.alert_details
            if detail['new'] and detail['confirmed']
        ]
        candidates.extend((track_id, None) for track_id in legacy_new_ids)
        new_tracks = []
        considered_ids = set()
        for track_id, detail in candidates:
            if (
                track_id in considered_ids
                or track_id in self.alerted_ids
                or track_id not in confirmed_tracks
            ):
                continue
            considered_ids.add(track_id)
            box = confirmed_tracks[track_id]
            # Sticky identities have already resolved merge/split continuity.
            # IoU de-dup is only a legacy fallback for trackers without native
            # states; applying it here would suppress a second real object
            # that enters the same place at the same time.
            if detail is None and box is not None and any(
                _box_iou(box, alerted_box) > self.alert_dedup_iou
                for _, alerted_box in self.recent_alert_boxes
            ):
                continue
            new_tracks.append(track_id)
            self.alerted_ids.add(track_id)
            if detail is None:
                detail = {
                    'frame': tracking_frame,
                    'id': track_id,
                    'raw_id': track_id,
                    'box': box,
                    'active_ids': list(self.active_ids),
                    'reason': 'new object',
                    'confirmed': True,
                    'new': True,
                }
                self.alert_details.append(detail)
            detail['alerted'] = True
            if box is not None:
                self.recent_alert_boxes.append((now, box))

        self._attach_blob_diagnostics(bgr_frame)
        self.alert_confirmed = bool(self.active_ids)
        timer.lap('track')
        return (
            detected,
            bool(new_tracks),
            self.tracker.get_confirmed_count(),
            confirmed_boxes,
            new_tracks,
        )

    def _ids_for(self, confirmed_boxes):
        """Track ids of ``confirmed_boxes`` when they are this frame's tracking output, else None each."""
        boxes, ids, _tracks = getattr(self, '_confirmed_box_ids', (None, [], {}))
        if confirmed_boxes is not None and confirmed_boxes is boxes:
            return list(ids)
        return [None] * len(confirmed_boxes or [])

    def _track_boxes_for(self, confirmed_boxes):
        """{id: box} of every track in this frame's tracking output, else {}."""
        boxes, _ids, tracks = getattr(self, '_confirmed_box_ids', (None, [], {}))
        if confirmed_boxes is not None and confirmed_boxes is boxes:
            return dict(tracks)
        return {}

    def _build_result(
        self,
        output,
        detected,
        new_alert,
        artifact_suspicious,
        calibrating,
        calibration_count,
        calibration_target,
        timings=None,
        confirmed_boxes=None,
        new_tracks=None,
    ):
        result = {
            'frame': output,
            'detection_enabled': self.detection_enabled,
            'calibrating': calibrating,
            'calibration_count': calibration_count,
            'calibration_target': calibration_target,
            'nblobs': len(self.blobs),
            'nconfirmed': self.tracker.get_confirmed_count() if self.detection_enabled else 0,
            'alert_confirmed': self.alert_confirmed,
            'new_alert': new_alert,
            'artifact_suspicious': artifact_suspicious,
            'detected': detected,
            'confirmed_boxes': list(confirmed_boxes or []),
            'confirmed_ids': self._ids_for(confirmed_boxes),
            'track_boxes': self._track_boxes_for(confirmed_boxes),
            'alert_generation': getattr(self, 'alert_generation', 0),
            'new_tracks': list(new_tracks or []),
            'active_ids': list(self.active_ids),
            'warmup_reason': (
                self.warmup_reason
                if self.warmup_active or self.calibration_active
                else None
            ),
            'exposure_guard_suspended': self.exposure_guard.suspended,
        }
        if timings is not None:
            result['timings'] = timings
        return result


class FrameProcessor(BaseProcessor):
    def __init__(self, settings):
        super().__init__(settings)
        self.background = None
        self.calibration_target = settings['background_frames']
        self.artifact_filter = None
        self.artifact_notification_pending = False
        self.artifact_detection_frames = 0

    def start_calibration(self, frames=None):
        self.start_warmup(frames)
        self.calibration_sum = None
        self.calibration_samples = []
        self.background = None
        self.background_ready = False
        self.detection_enabled = False

    def start_detection(self):
        self.calibration_active = False
        self.detection_enabled = True
        self.background_ready = True
        self.reset_alerts()

    def _relearn_background(self, warmup_frames=None):
        # The static background is useless after a global change: rebuild it
        # from the next ``background_frames`` frames (process_frame does this
        # while calibration_active is set).  The guard warm-up length does not
        # apply: a shorter average would give a noisier static background.
        self.start_calibration(self.settings['background_frames'])

    def _exposure_changed_during_relearn(self):
        # Never average frames from both sides of a second jump.
        self.start_calibration(self.settings['background_frames'])

    def request_merge(self):
        if self.background_ready and not self.detection_enabled:
            self.merge_requested = True

    def reset_alerts(self):
        super().reset_alerts()
        self.artifact_notification_pending = False
        self.artifact_detection_frames = 0

    def set_background(self, backgrounds):
        """Set background from list of frames."""
        if backgrounds:
            self.background = backgrounds[0].copy()
            self.background_ready = True
            self.calibration_active = False
            self.warmup_active = False
            self.calibration_count = 0
            self.detection_enabled = True
            self.reset_alerts()

    def _update_alert_state(self, detected, artifact_suspicious):
        if detected and artifact_suspicious:
            self.artifact_detection_frames += 1
            # Return True ONLY the first time we reach the threshold
            if self.artifact_detection_frames == self.settings.get('artifact_stable_frames', 3):
                self.artifact_notification_pending = True
                return True
        elif not detected:
            self.artifact_detection_frames = 0
            self.artifact_notification_pending = False
        return False

    def _is_frame_corrupted(self, gray_frame):
        """Check if frame is corrupted/abrupt using Laplacian and gradient std."""
        laplacian_threshold = self.settings.get('corruption_laplacian_threshold', 0.0)
        gradient_std_threshold = self.settings.get('corruption_gradient_std_threshold', 0.0)
        
        # Use artifact_sensitivity as fallback threshold (normalized to 0-1 range)
        if laplacian_threshold <= 0 and gradient_std_threshold <= 0:
            sensitivity = self.settings.get('artifact_sensitivity', 0)
            if sensitivity > 0:
                laplacian_threshold = sensitivity / 100.0 * 100.0  # Convert 0-100 to reasonable threshold
                gradient_std_threshold = sensitivity / 100.0 * 10.0
            else:
                return False

        # Laplacian variance (measure of focus/blur)
        if laplacian_threshold > 0:
            laplacian = cv2.Laplacian(gray_frame, cv2.CV_64F).var()
            if laplacian < laplacian_threshold:
                return True

        # Gradient standard deviation (measure of contrast/texture)
        if gradient_std_threshold > 0:
            grad_x = cv2.Sobel(gray_frame, cv2.CV_64F, 1, 0, ksize=3)
            grad_y = cv2.Sobel(gray_frame, cv2.CV_64F, 0, 1, ksize=3)
            grad_mag = cv2.magnitude(grad_x, grad_y)
            if grad_mag.std() < gradient_std_threshold:
                return True

        return False

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        self._validate_frame(bgr_frame)
        self._guard_exposure(bgr_frame)
        bgr_frame = self._apply_roi_to_input(bgr_frame)

        output = bgr_frame
        new_alert = False
        detected = False
        confirmed_boxes = []
        new_tracks = []
        artifact_suspicious = False

        if self.calibration_active:
            timer = StageTimer()
            gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
            if self.calibration_sum is None:
                self.calibration_sum = gray
            else:
                cv2.accumulate(gray, self.calibration_sum)
            self.calibration_count += 1
            self.calibration_samples.append(gray)
            output = bgr_frame
            timer.lap('calibration')
            if self.calibration_count >= self.calibration_target:
                self.background = (self.calibration_sum / self.calibration_target).astype(np.uint8)
                self.background_ready = True
                self.calibration_active = False
                self.warmup_active = False
                self.detection_enabled = True
                self.reset_alerts()

        elif self.merge_requested:
            timer = StageTimer()
            gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
            cv2.accumulateWeighted(gray, self.background.astype(np.float32), 0.5)
            self.merge_requested = False
            self.detection_enabled = True
            self.background_ready = True
            timer.lap('merge')
            output = bgr_frame

        elif self.detection_enabled:
            if self.background is None:
                self.background = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)

            timer = StageTimer()
            gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
            blur_size = self.settings.get('preprocessing_blur_size', 5)
            if blur_size > 0:
                gray = cv2.GaussianBlur(gray, (blur_size, blur_size), 0)
            timer.lap('blur')

            # Artifact filter: detect corrupted/abrupt frames
            artifact_suspicious = False
            if use_artifact_filter:
                artifact_suspicious = self._is_frame_corrupted(gray)
                if artifact_suspicious:
                    # Abrupt frame detected - don't update background, skip detection
                    timer.lap('artifact')
                    return {
                        'frame': bgr_frame,
                        'detection_enabled': self.detection_enabled,
                        'calibrating': self.calibration_active,
                        'calibration_count': self.calibration_count,
                        'calibration_target': self.calibration_target,
                        'nblobs': 0,
                        'alert_confirmed': bool(self.active_ids),
                        'new_alert': False,
                        'confirmed_boxes': [],
                        'new_tracks': [],
                        'active_ids': list(self.active_ids),
                        'artifact_suspicious': True,
                        'detected': False,
                        'timings': timer.timings,
                    }

            diff = cv2.absdiff(gray, self.background)
            _, thresh = cv2.threshold(diff, self.settings['threshold'], 255, cv2.THRESH_BINARY)
            timer.lap('thresh')
            thresh = self._apply_morphology(thresh, self.settings['morph_open_size'], self.settings['morph_close_size'])
            timer.lap('morph')
            thresh = self._apply_roi_to_mask(thresh)
            self._extract_blobs(thresh, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )

            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        if not self.detection_enabled:
            output = bgr_frame

        timings = (
            timer.timings
            if self.detection_enabled and 'timer' in locals()
            else None
        )
        return self._build_result(
            output,
            detected,
            new_alert,
            artifact_suspicious,
            self.calibration_active,
            self.calibration_count,
            self.calibration_target,
            timings=timings,
            confirmed_boxes=confirmed_boxes,
            new_tracks=new_tracks,
        )


class MOG2FrameProcessor(BaseProcessor):
    def __init__(self, settings):
        super().__init__(settings)
        self._model = None
        self._shadow_model = None
        self.update_settings(settings)
        self._reset_model()

    def _reset_model(self):
        self._model = cv2.createBackgroundSubtractorMOG2(
            history=self.settings['mog2_history'],
            varThreshold=self.settings['mog2_var_threshold'],
            detectShadows=self.settings['mog2_detect_shadows'],
        )
        self._model.setBackgroundRatio(self.settings['mog2_background_ratio'])
        self._model.setNMixtures(self.settings['mog2_mixtures'])
        self._model.setVarThreshold(self.settings['mog2_var_threshold'])
        self._model.setVarThresholdGen(self.settings['mog2_var_threshold_gen'])
        self._model.setVarInit(self.settings['mog2_var_init'])
        self._model.setVarMin(self.settings['mog2_var_min'])
        self._model.setVarMax(self.settings['mog2_var_max'])
        self._model.setComplexityReductionThreshold(self.settings['mog2_complexity_reduction'])
        self._model.setShadowValue(self.settings['mog2_shadow_value'])
        self._model.setShadowThreshold(self.settings['mog2_shadow_threshold'])
        self.restart_warmup()

    def update_settings(self, settings):
        previous = self.settings
        super().update_settings(settings)
        if self._model is not None:
            if self._restart_settings_changed(previous, 'mog2'):
                self._reset_model()
                return
            self._model.setVarThreshold(self.settings['mog2_var_threshold'])
            self._model.setBackgroundRatio(self.settings['mog2_background_ratio'])
            self._model.setVarThresholdGen(self.settings['mog2_var_threshold_gen'])
            self._model.setVarInit(self.settings['mog2_var_init'])
            self._model.setVarMin(self.settings['mog2_var_min'])
            self._model.setVarMax(self.settings['mog2_var_max'])
            self._model.setComplexityReductionThreshold(self.settings['mog2_complexity_reduction'])
            self._model.setShadowValue(self.settings['mog2_shadow_value'])
            self._model.setShadowThreshold(self.settings['mog2_shadow_threshold'])

    def start_detection(self):
        self.calibration_active = False
        self.detection_enabled = True
        self.background_ready = True
        self._reset_model()
        self.reset_alerts()

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        self._validate_frame(bgr_frame)
        self._guard_exposure(bgr_frame)
        bgr_frame = self._apply_roi_to_input(bgr_frame)

        output = bgr_frame
        new_alert = False
        detected = False
        confirmed_boxes = []
        new_tracks = []
        artifact_suspicious = False

        if self.detection_enabled:
            timer = StageTimer()
            blur_size = self.settings.get('preprocessing_blur_size', 5)
            if blur_size > 0:
                detection_frame = cv2.GaussianBlur(bgr_frame, (blur_size, blur_size), 0)
            else:
                detection_frame = bgr_frame
            timer.lap('blur')
            try:
                foreground = self._model.apply(
                    detection_frame,
                    learningRate=self.settings['mog2_learning_rate'],
                )
            except Exception:
                self._reset_model()
                return {
                    'frame': output,
                    'detection_enabled': self.detection_enabled,
                    'calibrating': False,
                    'calibration_count': 0,
                    'calibration_target': 0,
                    'nblobs': 0,
                    'alert_confirmed': False,
                    'new_alert': False,
                    'confirmed_boxes': [],
                    'new_tracks': [],
                    'active_ids': [],
                    'artifact_suspicious': True,
                    'detected': False,
                    'timings': {},
                }
            timer.lap('apply')
            if self._consume_warmup_frame():
                return self._build_result(
                    bgr_frame,
                    False,
                    False,
                    False,
                    self.calibration_active,
                    self.calibration_count,
                    self.calibration_target,
                    timings=timer.timings,
                )
            if self.settings['mog2_detect_shadows']:
                _, foreground = cv2.threshold(foreground, 200, 255, cv2.THRESH_BINARY)
            foreground = self._apply_morphology(
                foreground,
                self.settings['morph_open_size'],
                self.settings['morph_close_size'],
            )
            timer.lap('morph')
            foreground = self._apply_roi_to_mask(foreground)
            self._extract_blobs(foreground, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )
            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        if not self.detection_enabled:
            output = bgr_frame

        timings = timer.timings if self.detection_enabled else None
        return self._build_result(
            output,
            detected,
            new_alert,
            artifact_suspicious,
            False,
            0,
            0,
            timings=timings,
            confirmed_boxes=confirmed_boxes,
            new_tracks=new_tracks,
        )


class GSOCFrameProcessor(BaseProcessor):
    def __init__(self, settings):
        super().__init__(settings)
        self.calibration_active = True
        self.calibration_target = settings.get('gsoc_warmup_frames', 30)
        self._model = None
        self.update_settings(settings)
        self._reset_model()

    def _reset_model(self):
        # OpenCV 4.13 and 5.1 both expose these positional parameters in the
        # order documented below; keyword names differ from settings keys.
        # mc, nSamples, replaceRate, propagationRate, hitsThreshold, alpha,
        # beta, blinkingSupressionDecay, blinkingSupressionMultiplier,
        # noiseRemovalThresholdFacBG, noiseRemovalThresholdFacFG.
        self._model = cv2.bgsegm.createBackgroundSubtractorGSOC(
            self.settings['gsoc_motion_compensation'],
            self.settings['gsoc_samples'],
            self.settings['gsoc_replace_rate'],
            self.settings['gsoc_propagation_rate'],
            self.settings['gsoc_hits_threshold'],
            self.settings['gsoc_alpha'],
            self.settings['gsoc_beta'],
            self.settings['gsoc_blinking_suppression_decay'],
            self.settings['gsoc_blinking_suppression_multiplier'],
            self.settings['gsoc_noise_removal_background'],
            self.settings['gsoc_noise_removal_foreground'],
        )
        self.restart_warmup()

    def update_settings(self, settings):
        previous = self.settings
        super().update_settings(settings)
        if self._model is not None and self._restart_settings_changed(previous, 'gsoc'):
            self._reset_model()

    def start_detection(self):
        self.detection_enabled = True
        self.background_ready = True
        self._reset_model()
        self.reset_alerts()

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        self._validate_frame(bgr_frame)
        self._guard_exposure(bgr_frame)
        bgr_frame = self._apply_roi_to_input(bgr_frame)

        output = bgr_frame
        new_alert = False
        detected = False
        confirmed_boxes = []
        new_tracks = []
        artifact_suspicious = False

        if self.detection_enabled:
            timer = StageTimer()
            blur_size = self.settings.get('preprocessing_blur_size', 5)
            if blur_size > 0:
                detection_frame = cv2.GaussianBlur(bgr_frame, (blur_size, blur_size), 0)
            else:
                detection_frame = bgr_frame
            timer.lap('blur')
            try:
                foreground = self._model.apply(
                    detection_frame,
                    learningRate=self.settings['gsoc_learning_rate'],
                )
            except Exception:
                self._reset_model()
                return {
                    'frame': output,
                    'detection_enabled': self.detection_enabled,
                    'calibrating': False,
                    'calibration_count': 0,
                    'calibration_target': 0,
                    'nblobs': 0,
                    'alert_confirmed': False,
                    'new_alert': False,
                    'confirmed_boxes': [],
                    'new_tracks': [],
                    'active_ids': [],
                    'artifact_suspicious': True,
                    'detected': False,
                    'timings': {},
                }
            timer.lap('apply')
            if self._consume_warmup_frame():
                return self._build_result(
                    bgr_frame,
                    False,
                    False,
                    False,
                    self.calibration_active,
                    self.calibration_count,
                    self.calibration_target,
                    timings=timer.timings,
                )
            foreground = self._apply_morphology(
                foreground,
                self.settings['morph_open_size'],
                self.settings['morph_close_size'],
            )
            timer.lap('morph')
            foreground = self._apply_roi_to_mask(foreground)
            self._extract_blobs(foreground, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )
            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        if not self.detection_enabled:
            output = bgr_frame

        timings = timer.timings if self.detection_enabled else None
        return self._build_result(
            output,
            detected,
            new_alert,
            artifact_suspicious,
            self.calibration_active,
            self.calibration_count,
            self.calibration_target,
            timings=timings,
            confirmed_boxes=confirmed_boxes,
            new_tracks=new_tracks,
        )


class SubsenseFrameProcessor(BaseProcessor):
    """SuBSENSE background subtractor via pybgs with GSOC-style post-processing."""

    def __init__(self, settings):
        super().__init__(settings)
        self.settings = {}
        self._model = None
        self.update_settings(settings)
        self._reset_model()

    def _reset_model(self):
        try:
            self._model = create_subsense_model(self.settings)
        except ImportError:
            raise RuntimeError(
                'SuBSENSE requires pybgs. Install with: pixi run -e default python -c "import pybgs" '
                'or ensure pybgs is available in the Python environment.'
            )
        self.restart_warmup()

    def update_settings(self, settings):
        previous = self.settings
        super().update_settings(settings)
        # pybgs reads its parameters from config/SuBSENSE.xml at construction
        # time, so a changed XML-backed key needs a new model.
        if self._model is not None and self._restart_settings_changed(previous, 'subsense'):
            self._reset_model()

    def start_detection(self):
        self.detection_enabled = True
        self.background_ready = True
        self._reset_model()
        self.reset_alerts()

    @staticmethod
    def _get_adaptive_kernels(open_size, close_size, frame_width):
        """Scale morphology kernels based on frame width for consistent effect."""
        scale = max(1.0, frame_width / 640.0)
        open_k = max(1, int(round(open_size * scale)))
        close_k = max(1, int(round(close_size * scale)))
        if open_k % 2 == 0:
            open_k += 1
        if close_k % 2 == 0:
            close_k += 1
        open_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (open_k, open_k))
        close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_k, close_k))
        return open_kernel, close_kernel

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        self._validate_frame(bgr_frame)
        self._guard_exposure(bgr_frame)
        bgr_frame = self._apply_roi_to_input(bgr_frame)
        output = bgr_frame
        new_alert = False
        detected = False
        confirmed_boxes = []
        new_tracks = []
        artifact_suspicious = False

        if self.detection_enabled:
            timer = StageTimer()
            timer.lap('apply_prep')
            try:
                # No blur for SuBSENSE as requested
                gray_frame = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
                foreground = self._model.apply(gray_frame)
            except Exception:
                self._reset_model()
                return {
                    'frame': output,
                    'detection_enabled': self.detection_enabled,
                    'calibrating': False,
                    'calibration_count': 0,
                    'calibration_target': 0,
                    'nblobs': 0,
                    'alert_confirmed': False,
                    'new_alert': False,
                    'confirmed_boxes': [],
                    'new_tracks': [],
                    'active_ids': [],
                    'artifact_suspicious': True,
                    'detected': False,
                    'timings': {},
                }
            timer.lap('apply')
            if self._consume_warmup_frame():
                return self._build_result(
                    bgr_frame,
                    False,
                    False,
                    False,
                    self.calibration_active,
                    self.calibration_count,
                    self.calibration_target,
                    timings=timer.timings,
                )
            # pybgs returns 0/255 mask
            foreground_mask = np.where(foreground == 255, 255, 0).astype(np.uint8)
            # Shared morphology settings: 0 means that operation is disabled.
            open_size = int(self.settings.get('morph_open_size', 3))
            close_size = int(self.settings.get('morph_close_size', 7))
            if open_size > 0 or close_size > 0:
                open_kernel, close_kernel = self._get_adaptive_kernels(
                    open_size,
                    close_size,
                    bgr_frame.shape[1],
                )
                if open_size > 0:
                    foreground_mask = cv2.morphologyEx(
                        foreground_mask, cv2.MORPH_OPEN, open_kernel
                    )
                if close_size > 0:
                    foreground_mask = cv2.morphologyEx(
                        foreground_mask, cv2.MORPH_CLOSE, close_kernel
                    )
            timer.lap('morph')
            foreground_mask = self._apply_roi_to_mask(foreground_mask)
            self._extract_blobs(foreground_mask, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )
            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        timings = timer.timings if self.detection_enabled else None
        return self._build_result(
            output,
            detected,
            new_alert,
            artifact_suspicious,
            False,
            0,
            0,
            timings=timings,
            confirmed_boxes=confirmed_boxes,
            new_tracks=new_tracks,
        )
