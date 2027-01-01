"""
Frame processing algorithms for change detection.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)
import logging
import math
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np

from library.Blob import extract_blobs, with_lone_small
from library.DynamicData import DynamicData
from library.utils import StageTimer, filter_blobs, _get_morph_kernels
from motion_confirmer import DEFAULTS as MOTION_DEFAULTS, MotionConfirmer, REFERENCE_FPS, REFERENCE_WIDTH_PX, SMALL_SIGHTS, \
    mostly_small, velocity
from brightness import SIZE as BRIGHTNESS_SIZE
from brightness import BrightnessCompensation
from object_memory import ObjectMemory
from params import PARAM_SPECS, model_restart_keys
from ocsort import ASSO_FUNCS, OCSort
from exposure_guard import (
    JUMP,
    LIGHT_KEY,
    WARMUP_REASON_EXPOSURE,
    ExposureGuard,
    cell_means,
)
from roi import RoiMaskCache, normalize_rects
from camera_turned import CameraTurned
from light_switched import LightSwitched
from mask_cleaner import DEFAULTS as CLEAN_DEFAULTS
from mask_cleaner import MaskCleaner
from second_look import DEFAULTS as SECOND_DEFAULTS
from second_look import SecondLook
from shadow_filter import DEFAULTS as SHADOW_DEFAULTS
from shadow_filter import ShadowFilter

_LOGGER = logging.getLogger(__name__)
_LOG_INTERVAL_S = 30.0
_last_logged = {}
_last_logged_lock = threading.Lock()


def _log_rate_limited(key, message, *args):
    now = time.monotonic()
    with _last_logged_lock:
        if now - _last_logged.get(key, -_LOG_INTERVAL_S) < _LOG_INTERVAL_S:
            return
        _last_logged[key] = now
    _LOGGER.warning(message, *args)


# S14 H: the picture may differ from the model everywhere, a large blob means nothing then
LARGE_AFTER_WARMUP_S = 1.0       # what stood there while the model learned uncovers its background when it leaves
LARGE_GAIN_STEP = 0.05           # the camera's exposure changed by this share from one frame to the next

SMALL_BOX_PX = 160.0             # px² at 320 px: a small blob that is let in alone has a smaller box (S16 S)
SMALL_AT_ONCE, SMALL_PAUSE_S = 1, 2.0       # more of them in one frame are leaves, water or snow: none is let in for so long
KNOWN_OBJECT_SHARE = 0.3         # the blob of an alerted object covers at least this share of its box (S14 S)

# SuBSENSE model errors closer together than this are one burst: one status message.
MODEL_ERROR_BURST_S = 5.0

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
    'ocsort_ioumin_threshold': 0.2,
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
    return MotionConfirmer(
        min_hits=int(min_hits if min_hits is not None else settings.get('tracker_confirm_n', 3)),
        max_step_bodies=settings.get('tracker_max_step_bodies'),
        sigma_floor_px=settings.get('tracker_sigma_floor_px'),
        fps=fps if fps is not None else settings.get('_capture_fps', REFERENCE_FPS),
        frame_size=frame_size,
        thresholds={key: settings.get(key) for key in MOTION_DEFAULTS},
        large_min_pct=settings.get('large_object_min_pct'),
        edge_proof=settings.get('tracker_edge_proof_enabled'),
        edge_entry=settings.get('edge_entry_enabled'),
    )


class FrameClock:
    """Seconds of the analysed frames, from the camera's own times. A clock that jumps back (reconnect, camera restart)
    or stands still counts one frame period; nothing ever sees time run backwards."""

    def __init__(self):
        self.now = 0.0
        self._last = None

    def tick(self, stamp, fps):
        period = 1.0 / max(float(fps), 0.01)
        step = period if stamp is None or self._last is None else float(stamp) - self._last
        if stamp is not None:
            self._last = float(stamp)
        self.now += step if step > 1e-4 else period
        return self.now


class SimpleTracker:
    """Overlap and centre-distance tracker with a predicted place; the shared proof confirms motion. All times are
    seconds: a lost frame or a link pause does not make an object look faster."""

    GATE_PERIODS = 3.0            # the search area grows with the time since the last sight, up to this many frames
    BLIND_S = 3.0                 # unseen for longer in real time: the object memory looks for it, not this track

    def __init__(self):
        self.tracks = []
        self.next_id = 1
        self.max_age = 15
        self.frame_width = 640
        self.frame_height = 480
        self.iou_threshold = 0.3
        self.ioumin_threshold = 0.2
        self.confirm_n = 3
        self.center_gate = 2.5
        self.motion_confirmer = MotionConfirmer(min_hits=self.confirm_n)
        self._frame_idx = 0
        self._now = None
        self._confirmed_tracks = {}
        self._newly_confirmed_ids = []

    def set_frame_size(self, width, height):
        self.frame_width = width
        self.frame_height = height
        self.motion_confirmer.configure(frame_size=(width, height))

    def set_capture_fps(self, fps):
        """The analysed frame rate: ``max_age`` counts its frames, times without a stamp are derived from it."""
        if fps and fps > 0:
            self.motion_confirmer.configure(fps=float(fps))

    def reset(self):
        self.tracks = []
        self.next_id = 1
        self._frame_idx = 0
        self._now = None
        self._confirmed_tracks = {}
        self._newly_confirmed_ids = []

    @staticmethod
    def _overlaps(first, second):
        """(IoU, share of the smaller box)."""
        w = min(first[2], second[2]) - max(first[0], second[0])
        h = min(first[3], second[3]) - max(first[1], second[1])
        inter = max(0.0, w) * max(0.0, h)
        if inter <= 0:
            return 0.0, 0.0
        area1 = (first[2] - first[0]) * (first[3] - first[1])
        area2 = (second[2] - second[0]) * (second[3] - second[1])
        return inter / max(area1 + area2 - inter, 1e-9), inter / max(min(area1, area2), 1e-9)

    def _new_track(self, box, now, small=False):
        track = {'id': self.next_id, 'box': tuple(box), 'times': deque(), 'positions': deque(), 'missed': 0,
                 'confirmed': False, 'metrics': {}, 'velocity': (0.0, 0.0), 'born': now, 'small': deque(maxlen=SMALL_SIGHTS)}
        self.next_id += 1
        self._record_hit(track, box, now, small)
        return track

    def _record_hit(self, track, box, now, small=False):
        track['box'] = tuple(box)
        track['small'].append(bool(small))
        track['times'].append(now)
        track['positions'].append(tuple(box))
        while track['times'][0] < now - self.motion_confirmer.history_s or len(track['times']) > 256:
            track['times'].popleft()
            track['positions'].popleft()
        track['missed'] = 0
        track['velocity'] = velocity(track['times'], track['positions'])

    @staticmethod
    def _predict_box(track, now):
        box, (vx, vy) = track['box'], track['velocity']
        ahead = max(0.0, now - track['times'][-1])
        return box[0] + vx * ahead, box[1] + vy * ahead, box[2] + vx * ahead, box[3] + vy * ahead

    def _candidates(self, boxes, now):
        """[(score, track index, box index)], best first: overlap plus nearness to the predicted place."""
        if not self.tracks or not boxes:
            return []
        predicted = np.array([self._predict_box(track, now) for track in self.tracks], dtype=np.float64)
        periods = np.array([(now - track['times'][-1]) * self.motion_confirmer.fps for track in self.tracks])
        current = np.array(boxes, dtype=np.float64).reshape(-1, 4)
        size = np.maximum(
            np.maximum(predicted[:, 2] - predicted[:, 0], predicted[:, 3] - predicted[:, 1])[:, None],
            np.maximum(current[:, 2] - current[:, 0], current[:, 3] - current[:, 1])[None, :],
        )
        gate = np.maximum(self.center_gate * size, 8.0) * np.clip(periods, 1.0, self.GATE_PERIODS)[:, None]
        dx = ((predicted[:, 0] + predicted[:, 2]) / 2.0)[:, None] - ((current[:, 0] + current[:, 2]) / 2.0)[None, :]
        dy = ((predicted[:, 1] + predicted[:, 3]) / 2.0)[:, None] - ((current[:, 1] + current[:, 3]) / 2.0)[None, :]
        distance = np.sqrt(dx * dx + dy * dy)
        found = []
        for t, b in zip(*np.nonzero(distance <= gate)):
            iou, share = self._overlaps(predicted[t], current[b])
            score = max(iou, share)
            if iou < self.iou_threshold and share < self.ioumin_threshold:
                score = min(score, self.iou_threshold / 2.0)
            found.append((score + 1.0 - distance[t, b] / gate[t, b], int(t), int(b)))
        return sorted(found, reverse=True)

    def update(self, boxes, frame_idx=None, now=None, small=None):
        """``now``: seconds of this frame; without it frame numbers divided by the frame rate. ``small``: which of the boxes
        are small blobs let in although they are below the usual limit."""
        small = small or [False] * len(boxes)
        self._frame_idx = self._frame_idx + 1 if frame_idx is None else int(frame_idx)
        if now is None:
            now = self._frame_idx / self.motion_confirmer.fps
        if self._now is not None and now <= self._now:
            now = self._now + 1.0 / self.motion_confirmer.fps
        self._now = now
        self.tracks = [track for track in self.tracks if now - track['times'][-1] <= self.BLIND_S]
        matched_tracks, matched_boxes = set(), set()
        for _score, t, b in self._candidates(boxes, now):
            if t not in matched_tracks and b not in matched_boxes:
                self._record_hit(self.tracks[t], boxes[b], now, small[b])
                matched_tracks.add(t)
                matched_boxes.add(b)
        for index, track in enumerate(self.tracks):
            if index not in matched_tracks:
                track['missed'] += 1              # analysed frames: a pause without frames does not age a track
        self.tracks = [track for track in self.tracks if track['missed'] < self.max_age]
        self.tracks.extend(self._new_track(box, now, small[index]) for index, box in enumerate(boxes)
                           if index not in matched_boxes)
        self._newly_confirmed_ids = []
        for track in self.tracks:
            if track['confirmed'] or track['missed']:
                continue
            track['metrics'] = self.motion_confirmer.judge(
                track['positions'], track['times'], track['born'], mostly_small(track['small']))
            if track['metrics']['confirmed']:
                track['confirmed'] = True
                self._newly_confirmed_ids.append(track['id'])
        self._confirmed_tracks = {
            track['id']: tuple(track['box']) for track in self.tracks if track['confirmed'] and not track['missed']}
        return list(self._confirmed_tracks)

    def get_confirmed_count(self):
        return sum(1 for t in self.tracks if t['confirmed'])

    def get_alive_confirmed_tracks(self):
        """Confirmed, non-retired tracks, including coasting tracks."""
        return {track['id']: {'box': tuple(track['box']), 'coasting': track['missed'] > 0}
                for track in self.tracks if track['confirmed']}

    def get_confirmed_tracks(self):
        return dict(self._confirmed_tracks)

    def get_confirmed_boxes(self):
        return list(self._confirmed_tracks.values())

    def get_newly_confirmed_ids(self):
        return list(self._newly_confirmed_ids)

    def get_track_states(self):
        """Every track, candidates too, for the object memory."""
        return [{'id': track['id'], 'box': tuple(track['box']), 'times': tuple(track['times']),
                 'boxes': tuple(track['positions']), 'velocity': track['velocity'], 'confirmed': track['confirmed'],
                 'metrics': track['metrics'], 'coasting': track['missed'] > 0, 'born': track['born']} for track in self.tracks]

    def update_settings(self, settings):
        self.iou_threshold = settings.get('tracker_iou_threshold', 0.3)
        self.ioumin_threshold = settings.get('tracker_ioumin_threshold', 0.2)
        self.confirm_n = max(1, int(settings.get('tracker_confirm_n', 3)))
        self.center_gate = max(0.01, float(settings.get('tracker_center_gate', 2.5)))
        self.max_age = max(1, int(settings.get('tracker_max_age', settings.get('ocsort_max_age', 15))))
        self.motion_confirmer = motion_confirmer_from_settings(
            settings, min_hits=self.confirm_n, frame_size=self.motion_confirmer.frame_size,
            fps=settings.get('_capture_fps', self.motion_confirmer.fps))


class OCSortTracker:
    """
    OC-SORT Tracker wrapper for compatibility with existing processor interface.
    
    Parameters:
        max_age: analysed frames a track lives without a blob
        min_hits, iou_threshold, delta_t, asso_func, inertia, center_gate_bodies: see ocsort.OCSort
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
                max_age=self._max_age_from_settings(self.settings),
                min_hits=min_hits,
                iou_threshold=self.settings.get('ocsort_iou_threshold', 0.3),
                delta_t=self.settings.get('ocsort_delta_t', 3),
                asso_func=self.settings.get('ocsort_asso_func', 'iou'),
                inertia=self.settings.get('ocsort_inertia', 0.2),
                motion_confirmer=self.motion_confirmer,
                center_gate_bodies=self.settings.get(
                    'ocsort_center_gate_bodies', 0.0
                ),
                ioumin_threshold=self.settings.get('ocsort_ioumin_threshold', 0.2),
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
                'min_hits', 'iou_threshold', 'ioumin_threshold', 'delta_t', 'inertia', 'center_gate_bodies',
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

    def update(self, boxes, frame_idx=None, now=None, small=None):
        if frame_idx is None:
            self.frame_idx += 1
        else:
            self.frame_idx = int(frame_idx)
        if not self.tracker:
            return []

        dets = np.asarray(boxes, dtype=np.float64).reshape(-1, 4)
        if now is None:
            now = self.frame_idx / (self.motion_confirmer.fps if self.motion_confirmer else REFERENCE_FPS)

        try:
            result = self.tracker.update(dets, now, small)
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
        return [{'id': track.id + 1, 'box': tuple(float(v) for v in track.last_observation[:4]),
                 'times': tuple(track.times), 'boxes': tuple(track.boxes), 'velocity': track.speed(),
                 'confirmed': bool(track.confirmed), 'metrics': track.metrics, 'coasting': track.missed > 0,
                 'born': track.born}
                for track in self.tracker.trackers]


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
        self.alert_confirmed = False
        self.active_ids = []
        self.warmup_target = self._warmup_target_from_settings(settings)
        self.warmup_count = 0
        self.warmup_active = False
        self.alert_cooldown_s = float(settings.get('alert_cooldown_s', 0.1))
        self.alert_dedup_iou = float(settings.get('alert_dedup_iou', 0.3))
        self.alerted_ids = set()
        self.recent_alert_boxes = []
        self._memory = None
        self._fallback_frame = 0
        self.clock = FrameClock()
        self._tracked_at = None          # clock time of the last frame the tracker saw
        self._blind_reason = None        # why frames did not reach the tracker: the model relearned
        self._keep_objects = False       # this warm-up comes from an exposure change: the scene is the same
        self.box_gaps = []               # (id, seconds, reason) of boxes that came back on this frame (S13 T7)
        self._light_error_at = float('-inf')
        self._gain_seen = 1.0            # brightness gain of the last frame
        self._small_pause_until = float('-inf')         # no small blobs are let in before (S16 S)
        self._quiet_since = float('-inf')   # large new objects count only from here on (S14 H)
        self._jump = (float('inf'), float('-inf'))      # the last jump of the brightness, first and last moment
        self.light_ms = 0.0              # compensation + exposure guard on the last frame, for the stage table
        self.box_lost = []               # the same for boxes that never came back
        self._mask = None
        self.confirmed_tracks = {}
        self.alert_details = []
        self.tracker = create_tracker(settings)
        self.data = DynamicData().noVisual()
        self.roi_zones = []
        self.roi_mask_cache = RoiMaskCache()
        self.brightness_mask_cache = RoiMaskCache()     # another size: one cache would rebuild both on every frame
        self.scene_resets = 0
        self.exposure_guard = ExposureGuard(settings)
        self._light_switched = LightSwitched()
        self.brightness = BrightnessCompensation()
        self._light_meter = BrightnessCompensation()    # finds the jumps while the compensation is switched off
        self._light = ShadowFilter()
        self._light_seen_at = None       # clock time of the last frame the empty scene was learned from
        self.light_counts = {'dropped': 0, 'doubt': 0}
        self._cleaner = MaskCleaner()
        self._second_look = SecondLook()
        self.held_tracks = []            # (object number, why) of this frame: kept back by the second look
        self._turned = CameraTurned()
        self.camera_turned = False       # on this frame; the background is learned anew
        self.clean_counts = {}           # parts of the mask removed by each step of mask_cleaner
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
        self._quiet_since = self.clock.now + LARGE_AFTER_WARMUP_S
        self._light.reset()
        self._cleaner.reset()
        self._turned.reset()
        self._second_look.reset()
        self._light_switched.reset()
        self.calibration_active = self.warmup_active
        self.calibration_count = 0
        self.calibration_target = self.warmup_target
        self.tracker.reset()
        self.reset_alerts(self._keep_objects)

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

    def _steady_light(self, bgr_frame):
        """The frame at the brightness the model has learned (S13 T6); the guard behind it sees what is left."""
        self.brightness.enabled = bool(self.settings.get(
            'brightness_compensation_enabled', PARAM_SPECS['brightness_compensation_enabled'].default))
        if not self.detection_enabled and not self.warmup_active and not self.calibration_active:
            self.brightness.reset()
            self._light_meter.reset()
            return bgr_frame
        ignored = self.brightness_mask_cache.get(self.roi_zones, *BRIGHTNESS_SIZE) if self.roi_zones else None
        if self.brightness.enabled or not self._large_rule_on():
            self._light_meter.reset()
        else:
            self._light_meter.measure(bgr_frame, ignored)     # the large-object rule waits on a jump in any case
        return self.brightness.apply(bgr_frame, ignored)

    def _large_rule_on(self):
        return float(self.settings.get('large_object_min_pct', PARAM_SPECS['large_object_min_pct'].default)) > 0

    def _learned_light(self, bgr_frame):
        """The frame for the model: at the learned brightness, or as it is when the guard has just started a new model
        (its first frame must have the brightness of all the later ones)."""
        started = time.perf_counter()
        try:
            steady = self._steady_light(bgr_frame)
        except cv2.error as error:                            # the detector goes on with the frame as it is
            self._light_failed('brightness compensation', error)
            self.brightness.reset()
            steady = bgr_frame
        resets = self.scene_resets
        self._guard_exposure(steady)
        if self._light_rule_on():
            try:
                self._watch_light_switch(steady, looked=self.scene_resets != resets)
            except cv2.error as error:                        # no answer to the light in this frame
                self._light_failed('light switch rule', error)
                self._light_switched.reset()
        if self.scene_resets != resets and steady is not bgr_frame:
            self.exposure_guard.forget_level()                # it has seen the scaled frame
            steady = self._steady_light(bgr_frame)
        gain, before = (self.brightness if self.brightness.enabled else self._light_meter).gain, self._gain_seen
        self._gain_seen = gain
        if abs(gain / before - 1.0) > LARGE_GAIN_STEP:
            now, period = self.clock.now, 1.5 / float(self.settings.get('_capture_fps') or REFERENCE_FPS)
            self._quiet_since = max(self._quiet_since, now)
            self._jump = (self._jump[0] if now <= self._jump[1] else now, now + period)     # a ramp is one jump
        # both switched off: no work at all (S13 U8)
        self.light_ms = (time.perf_counter() - started) * 1000.0 if (
            self.brightness.enabled or self.exposure_guard.enabled or self._light_rule_on()) else 0.0
        return steady

    def _light_failed(self, what, error):
        now = time.perf_counter()
        if now - self._light_error_at >= 10.0:
            self._light_error_at = now
            logging.getLogger(__name__).warning('%s failed: %s', what, error)

    def _light_rule_on(self):
        return bool(self.settings.get(LIGHT_KEY, PARAM_SPECS[LIGHT_KEY].default))

    def _watch_light_switch(self, bgr_frame, looked):
        """S16 L: the light was switched on or off: learn anew, as after an exposure jump. ``looked``: the guard has just
        done it."""
        if not self.exposure_guard.enabled:
            self.exposure_guard.limit.tick()              # the limit of restarts counts frames
        if looked or not self.detection_enabled or self.warmup_active or self.calibration_active:
            self._light_switched.reset()
            return
        ignored = self.brightness_mask_cache.get(self.roi_zones, *BRIGHTNESS_SIZE) if self.roi_zones else None
        if self._light_switched.look(bgr_frame, self.clock.now, ignored) and self.exposure_guard.limit.restart():
            fps = float(self.settings.get('_capture_fps') or REFERENCE_FPS)
            seconds = float(self.settings.get('light_switch_warmup_s', PARAM_SPECS['light_switch_warmup_s'].default))
            self._learn_new_light(max(1, int(round(seconds * fps))))
            self.exposure_guard.forget_level()            # it must not answer the same switch once more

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
        # ABSORBED (a further jump during the guard's own relearn) needs nothing more:
        # the online models are already relearning from scratch
        if event == JUMP:
            self._learn_new_light(self.exposure_guard.warmup_frames)

    def _learn_new_light(self, warmup_frames):
        self._keep_objects = True              # the light changed, not the scene: objects are looked for afterwards
        try:
            if self.reset_for_scene_change(warmup_frames):
                self.warmup_reason = WARMUP_REASON_EXPOSURE
                self._blind_reason = 'reset'
        finally:
            self._keep_objects = False

    def _relearn_background(self, warmup_frames=None):
        self.brightness.reset()
        self._light_meter.reset()
        reset_model = getattr(self, '_reset_model', None)
        if reset_model is not None:
            reset_model()  # recreates the model and restarts warm-up
        else:
            self.start_warmup()
        if warmup_frames is not None and self.warmup_active:
            # One-off length; _consume_warmup_frame restores the setting.
            self.warmup_target = max(0, int(warmup_frames))
            self.calibration_target = self.warmup_target

    def _consume_warmup_frame(self, bgr_frame):
        if not self.warmup_active:
            return False
        if self._scene_needed():
            self._light.learn(bgr_frame)
            self._light_seen_at = self.clock.now
        self.warmup_count += 1
        self.calibration_count = self.warmup_count
        self._quiet_since = self.clock.now + LARGE_AFTER_WARMUP_S
        if self.warmup_count >= self.warmup_target:
            self.warmup_active = False
            self.calibration_active = False
            # A guard warm-up may be shorter; the next warm-up uses the
            # configured length again.
            self.warmup_target = self._warmup_target_from_settings(self.settings)
            self.reset_alerts(keep_objects=self.warmup_reason == WARMUP_REASON_EXPOSURE)
        return True

    def cancel_warmup(self):
        self.calibration_active = False
        self.warmup_active = False
        self.calibration_count = 0
        self.warmup_count = 0
        self.reset_alerts()

    def reset_alerts(self, keep_objects=False):
        self.active_ids = []
        self.alert_confirmed = False
        self.confirmed_tracks = {}
        self.alert_details = []
        self.box_gaps = []
        self.box_lost = []
        self.blobs.clear()
        self.data.nblobs = 0
        if keep_objects:
            if self._memory is not None:
                self._memory.forget_tracks()
            return
        # track ids start over for the user: consumers keyed by id (event screenshots) start over too
        self.alert_generation = getattr(self, 'alert_generation', 0) + 1
        self.alerted_ids.clear()
        self.recent_alert_boxes.clear()
        if self._memory is not None:
            self._memory.reset()

    def video_resumed(self):
        """The same camera is back (reconnect, HD / SD, TCP / UDP): objects are kept and looked for where they should
        be by now (S13 T5)."""
        self._blind_reason = None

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

    def _scene_needed(self):
        """The picture of the empty scene serves the mask cleaner and the shadow filter."""
        return self._shadow_setting('shadow_filter_enabled') or self._shadow_setting('clean_mask_enabled')

    def _clean_mask(self, bgr_frame, mask, timer):
        """The mask without old places, soft shade and mere light (S15 D1)."""
        self.clean_counts = {}
        if not self._shadow_setting('clean_mask_enabled'):
            timer.timings['clean'] = 0.0
            return mask
        if self._light.background is not None:
            small = self._light.fit(bgr_frame)
            if small.shape == self._light.background.shape and self._turned.look(small, self._light.background, self.clock.now):
                self.camera_turned = self.reset_for_scene_change()
                timer.lap('clean')
                return np.zeros_like(mask)
            seconds = 0.0 if self._light_seen_at is None else max(0.0, self.clock.now - self._light_seen_at)
            mask, self.clean_counts = self._cleaner.clean_any_size(
                bgr_frame, mask, self._light, {key: self._shadow_setting(key) for key in CLEAN_DEFAULTS}, seconds)
        timer.lap('clean')
        return mask

    def _smallest_px(self, mask):
        """(area, box) in px² of the smallest blob that is let in alone (S16 S), at this size of the picture; (0, 0): none.
        In a picture below 320 px the limit stays: a few px are a speck there, not a person."""
        smallest = float(self.settings.get('small_object_px', 0) or 0)
        scale = max(1.0, max(mask.shape[:2]) / REFERENCE_WIDTH_PX) ** 2
        return (smallest * scale, SMALL_BOX_PX * scale) if 0 < smallest * scale < self.settings['min_area_px'] else (0, 0)

    def _extract_blobs(self, mask, timer):
        self._mask = mask
        distance, usual = int(self.settings.get('blob_merge_distance', 16)), self.settings['min_area_px']
        smallest, box_limit = self._smallest_px(mask)
        blobs = extract_blobs(mask, min_distance=distance, min_area=smallest or usual)
        self.blobs[:] = with_lone_small(blobs, usual, distance, box_limit) if smallest else blobs
        timer.lap('blobs')

    def _drop_small_crowds(self):
        """Small blobs are let in only in a calm picture: on the real clips water, snow and leaves gave 57 false alerts more
        (123 -> 180), with this condition none. An object that has alerted keeps its blob: without it, it would alert again."""
        small = [blob for blob in self.blobs if getattr(blob, 'small', False)]
        if len(small) > SMALL_AT_ONCE:
            self._small_pause_until = self.clock.now + SMALL_PAUSE_S
        if small and self.clock.now <= self._small_pause_until:
            known = self._known_blobs()
            self.blobs[:] = [blob for index, blob in enumerate(self.blobs) if index in known or not getattr(blob, 'small', False)]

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
        self._drop_small_crowds()
        timer.lap('filter')
        self._drop_light(bgr_frame, timer)
        self.data.nblobs = len(self.blobs)
        for index, blob in enumerate(self.blobs):
            blob.id = index

    def _shadow_setting(self, key):
        return self.settings.get(key, SHADOW_DEFAULTS[key] if key in SHADOW_DEFAULTS else CLEAN_DEFAULTS[key])

    def _drop_light(self, bgr_frame, timer):
        """Blobs that are only sun or shadow never reach the tracker (S14 S); the empty scene is learned around the rest."""
        self.light_counts = {'dropped': 0, 'doubt': 0}
        if not self._scene_needed():
            self._light.reset()                                  # switched on later it starts with a fresh picture
            timer.timings['shadow'] = 0.0
            return
        if self._mask is None:                                   # no mask kept (tools/opt records it itself): nothing to judge
            timer.lap('shadow')
            return
        if self._shadow_setting('shadow_filter_enabled'):
            self._judge_light(bgr_frame)
            self.blobs[:] = self._without_light(self.blobs)
        seconds = 0.0 if self._light_seen_at is None else self.clock.now - self._light_seen_at
        self._light_seen_at = self.clock.now
        shade = self._cleaner.shade if self._shadow_setting('clean_mask_enabled') else None
        self._light.follow(bgr_frame, self._mask if shade is None else cv2.bitwise_or(self._mask, shade), seconds)
        timer.lap('shadow')

    def _judge_light(self, bgr_frame):
        """``light`` of every blob: its share of mere light, None when it cannot be told (it stays) or is a known object."""
        known = self._known_blobs()
        unknown = [blob for index, blob in enumerate(self.blobs) if index not in known]
        smallest, _box = self._smallest_px(bgr_frame)            # what is solid is measured by the size that lets a blob in
        for index in known:
            self.blobs[index].light = None
        shares = self._light.light_shares(
            bgr_frame, self._mask, [(blob.minX, blob.minY, blob.maxX, blob.maxY) for blob in unknown],
            float(self._shadow_setting('shadow_correlation')), float(self._shadow_setting('shadow_color_limit')),
            solid_px=[int(smallest if getattr(blob, 'small', False) else self.settings['min_area_px']) for blob in unknown])
        for blob, share in zip(unknown, shares):
            blob.light = share
            self.light_counts['doubt'] += share is None          # no texture to compare

    def _without_light(self, blobs):
        limit = float(self._shadow_setting('shadow_share'))
        kept = [blob for blob in blobs if blob.light is None or blob.light < limit]
        self.light_counts['dropped'] += len(blobs) - len(kept)
        return kept

    def _known_blobs(self):
        """Indices of the blobs that are the objects which have already alerted, one blob for each: never taken for light.
        Other blobs near them get no such right, else one false alert would let every shadow around it pass."""
        boxes = list(self.confirmed_tracks.values())
        if self._memory is not None:
            boxes += self._memory.lost.values()
        known = set()
        for box in boxes:
            best, area = None, max((box[2] - box[0]) * (box[3] - box[1]), 1e-9)
            for index, blob in enumerate(self.blobs):
                w = min(box[2], blob.maxX) - max(box[0], blob.minX)
                h = min(box[3], blob.maxY) - max(box[1], blob.minY)
                if w <= 0 or h <= 0 or w * h < KNOWN_OBJECT_SHARE * area:
                    continue
                iou = w * h / (area + (blob.maxX - blob.minX) * (blob.maxY - blob.minY) - w * h)
                if best is None or iou > best[0]:
                    best = iou, index
            if best is not None:
                known.add(best[1])
        return known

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

    def _object_memory(self):
        confirmer = getattr(self.tracker, 'motion_confirmer', None) or MotionConfirmer()
        seconds = float(self.settings.get('tracker_box_memory_s', PARAM_SPECS['tracker_box_memory_s'].default))
        if self._memory is None:
            self._memory = ObjectMemory(confirmer, seconds)
        self._memory.confirmer = confirmer
        self._memory.memory_s = seconds
        return self._memory

    def _tick(self, timestamp, frame_idx):
        """The time of this frame on the processor's clock: the camera's time, else frame number / frame rate."""
        fps = float(self.settings.get('_capture_fps') or REFERENCE_FPS)
        if timestamp is None and frame_idx is not None:
            timestamp = int(frame_idx) / fps
        return self.clock.tick(timestamp, fps)

    def _why_no_box(self, box):
        """What stands at the place of a lost object: nothing, something too small, or a blob without a proof."""
        if self._mask is None:
            return 'mask'
        height, width = self._mask.shape[:2]
        x1, y1 = max(0, int(box[0])), max(0, int(box[1]))
        x2, y2 = min(width, int(math.ceil(box[2]))), min(height, int(math.ceil(box[3])))
        if x2 <= x1 or y2 <= y1:
            return 'mask'
        if any(b.minX < x2 and b.maxX > x1 and b.minY < y2 and b.maxY > y1 for b in self.blobs):
            return 'unconfirmed'
        return 'filtered' if cv2.countNonZero(self._mask[y1:y2, x1:x2]) > 0 else 'mask'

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

    def _asked_again(self, confirmer, bgr_frame, now):
        """The second look, ready for this frame, or None: switched off, no mask kept, or a tracker without the shared proof."""
        if not isinstance(confirmer, MotionConfirmer):
            return None
        second = self._second_look
        if self._mask is None or not self._second_setting('second_look_enabled'):
            confirmer.second_look = None
            second.reset()
            return None
        second.still, second.restless = (float(self._second_setting(key)) for key in ('second_look_still', 'second_look_restless'))
        second.see(bgr_frame, self._mask, now, self._light.background)
        confirmer.second_look = second
        return second

    def _second_setting(self, key):
        return self.settings.get(key, SECOND_DEFAULTS[key])

    def _update_tracking(self, bgr_frame, frame_idx, timer, timestamp=None):
        if timestamp is not None:
            self._tick(timestamp, frame_idx)
        now, fps = self.clock.now, float(self.settings.get('_capture_fps') or REFERENCE_FPS)
        detected = bool(self.blobs)
        self.tracker.set_frame_size(bgr_frame.shape[1], bgr_frame.shape[0])
        boxes = [(b.minX, b.minY, b.maxX, b.maxY) for b in self.blobs]
        confirmer = getattr(self.tracker, 'motion_confirmer', None)
        if isinstance(confirmer, MotionConfirmer):               # a settings change makes a new one
            confirmer.quiet_since, confirmer.jump = self._quiet_since, self._jump
        second = self._asked_again(confirmer, bgr_frame, now)
        small = [getattr(b, 'small', False) for b in self.blobs]
        self.tracker.update(boxes, frame_idx, now, **({'small': small} if any(small) else {}))
        elapsed = 0.0 if self._tracked_at is None else now - self._tracked_at
        self._tracked_at = now
        blind_reason, self._blind_reason = self._blind_reason or 'frames', None
        self.box_gaps = []
        self.box_lost = []

        tracking_frame = self._tracking_frame_index(frame_idx)
        states = self._native_track_states()
        held = second.learn(states, now) if second is not None and states is not None else []
        memory = self._object_memory()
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
            if elapsed > 2.5 / fps:                    # frames missing, or a warm-up without tracking
                for number in memory.objects:
                    memory.why_lost(number, blind_reason, elapsed)
            memory.update(states, now, fps, tracking_frame)
            for number, box in memory.lost.items():
                memory.why_lost(number, self._why_no_box(box), min(elapsed, 1.0 / fps))
            self.box_gaps = [(number, seconds, max(why, key=why.get) if why else 'frames')
                             for number, seconds, why in memory.returned]
            self.box_lost = [(number, seconds, max(why, key=why.get)) for number, seconds, why in memory.ended]
            self.confirmed_tracks = dict(memory.confirmed_tracks)
            observed = dict(memory.observed_tracks)
            active_ids = memory.active_ids
            self.alert_details = list(memory.alert_details)
        numbers = {detail.get('raw_id'): detail['id'] for detail in self.alert_details}
        self.held_tracks = [(numbers[raw], why) for raw, why in held if raw in numbers]        # a piece of an object is none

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
            # The object memory has already resolved merge/split continuity.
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
        light, self.light_counts = self.light_counts, {'dropped': 0, 'doubt': 0}     # of this frame only
        cleaned, self.clean_counts = self.clean_counts, {}
        turned, self.camera_turned = self.camera_turned, False
        held, self.held_tracks = self.held_tracks, []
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
            'light': light,
            'cleaned': cleaned,
            'camera_turned': turned,
            'held': held,
            'box_gaps': list(self.box_gaps),
            'box_lost': list(self.box_lost),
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

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None, timestamp=None):
        self._validate_frame(bgr_frame)
        self._tick(timestamp, frame_idx)
        bgr_frame = self._learned_light(bgr_frame)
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
            if self._consume_warmup_frame(bgr_frame):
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
            foreground = self._clean_mask(bgr_frame, self._apply_roi_to_mask(foreground), timer)
            self._extract_blobs(foreground, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )
            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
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

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None, timestamp=None):
        self._validate_frame(bgr_frame)
        self._tick(timestamp, frame_idx)
        bgr_frame = self._learned_light(bgr_frame)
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
            if self._consume_warmup_frame(bgr_frame):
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
            foreground = self._clean_mask(bgr_frame, self._apply_roi_to_mask(foreground), timer)
            self._extract_blobs(foreground, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )
            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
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
        self._last_model_error = None          # monotonic time of the last apply error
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

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None, timestamp=None):
        self._validate_frame(bgr_frame)
        self._tick(timestamp, frame_idx)
        bgr_frame = self._learned_light(bgr_frame)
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
                # No blur for SuBSENSE. Gray by default: presets and optimisation were tuned on it.
                if self.settings.get('subsense_color_input', False):
                    model_input = bgr_frame
                else:
                    model_input = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
                foreground = self._model.apply(model_input)
            except (RuntimeError, cv2.error) as error:
                # pybgs reports C++ (OpenCV) failures as RuntimeError, cv2 as cv2.error, e.g.
                # a frame size or channel change; anything else is a bug and propagates.
                _log_rate_limited('subsense-apply', 'SuBSENSE failed on a %s frame, model reset: %s',
                                  'x'.join(str(v) for v in bgr_frame.shape), error)
                now = time.monotonic()
                new_burst = (self._last_model_error is None
                             or now - self._last_model_error > MODEL_ERROR_BURST_S)
                self._last_model_error = now
                self._reset_model()
                # a complete result of the reset state (warm-up restarted, ids restart with a
                # new alert generation), not a 'sudden frame' notice
                result = self._build_result(output, False, False, False, False, 0, 0, timings={})
                result['model_error'] = (
                    'SuBSENSE: помилка моделі, модель перезапущено ({})'.format(
                        str(error).strip().splitlines()[-1][:120] if str(error).strip() else type(error).__name__)
                    if new_burst else None)
                return result
            timer.lap('apply')
            if self._consume_warmup_frame(bgr_frame):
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
            foreground_mask = self._clean_mask(bgr_frame, self._apply_roi_to_mask(foreground_mask), timer)
            self._extract_blobs(foreground_mask, timer)
            self._filter_blobs(bgr_frame, timer)
            detected, new_alert, _, confirmed_boxes, new_tracks = self._update_tracking(
                bgr_frame, frame_idx, timer
            )
            output = draw_boxes(bgr_frame, confirmed_boxes)
            timer.lap('mask')
        else:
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
