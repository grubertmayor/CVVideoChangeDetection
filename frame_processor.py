"""
Frame processing algorithms for change detection.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)
import logging
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np

from library.DynamicData import DynamicData
from library.Image import Image
from library.FilePipeline import FilePipeline
from library.utils import StageTimer, filter_blobs, _get_morph_kernels
from ocsort import ASSO_FUNCS, OCSort

_LOGGER = logging.getLogger(__name__)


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
    'gsoc_warmup_frames': 30,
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
    'subsense_morph_open_size': 3,
    'subsense_morph_close_size': 7,
    'morph_open_size': 3,
    'morph_close_size': 7,
    'max_area': 0,
    'fill_ratio': 0.0,
}


DEFAULT_OCSORT_SETTINGS = {
    'ocsort_det_thresh': 0.8,
    'ocsort_fixed_score': 1.0,
    'ocsort_max_age': 30,
    'ocsort_min_hits': 3,
    'ocsort_iou_threshold': 0.3,
    'ocsort_delta_t': 3,
    'ocsort_asso_func': 'iou',
    'ocsort_inertia': 0.2,
    'ocsort_use_byte': False,
}


class SimpleTracker:
    """IoU tracker with velocity-assisted association and motion confirmation."""

    def __init__(self):
        self.tracks = []
        self.next_id = 1
        self.frame_width = 640
        self.frame_height = 480
        self.iou_threshold = 0.3
        self.ioumin_threshold = 0.2
        self.confirm_n = 3
        self.confirm_m = 5
        self.displacement_pct = 10.0
        self._frame_idx = 0

    def configure(self, iou_threshold, ioumin_threshold, confirm_n, confirm_m, displacement_pct):
        self.iou_threshold = iou_threshold
        self.ioumin_threshold = ioumin_threshold
        self.confirm_n = max(1, int(confirm_n))
        self.confirm_m = max(self.confirm_n, int(confirm_m))
        self.displacement_pct = displacement_pct
        for track in self.tracks:
            for key in ('history', 'positions', 'frames'):
                track[key] = deque(track[key], maxlen=self.confirm_m)

    def set_frame_size(self, width, height):
        self.frame_width = width
        self.frame_height = height

    def reset(self):
        self.tracks = []
        self.next_id = 1
        self._frame_idx = 0

    @staticmethod
    def _center(box):
        return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)

    @staticmethod
    def _distance(first, second):
        return ((first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2) ** 0.5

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

    def _touches_edge(self, box):
        margin = 5
        return (box[0] <= margin or box[1] <= margin or
                box[2] >= self.frame_width - margin or
                box[3] >= self.frame_height - margin)

    def _new_track(self, box, frame_idx):
        track = {
            'id': self.next_id,
            'box': tuple(box),
            'history': deque(maxlen=self.confirm_m),
            'positions': deque(maxlen=self.confirm_m),
            'frames': deque(maxlen=self.confirm_m),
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
        predicted = self._predict_box(track, frame_idx)
        center_distance = self._distance(self._center(predicted), self._center(box))
        size = max(
            predicted[2] - predicted[0], predicted[3] - predicted[1],
            box[2] - box[0], box[3] - box[1],
        )
        # A fast object can move more than one box width between frames, so a
        # centre-distance gate supplements IoU/IoMin matching.
        gate = max(2.5 * size, 8.0)
        if center_distance > gate:
            return None
        iou = self._iou(predicted, box)
        ioumin = self._ioumin(predicted, box)
        overlap_score = max(iou, ioumin)
        if iou < self.iou_threshold and ioumin < self.ioumin_threshold:
            overlap_score = min(overlap_score, self.iou_threshold / 2.0)
        return overlap_score + (1.0 - center_distance / gate)

    def _is_confirmed(self, track):
        if track['confirmed']:
            return True
        window = min(self.confirm_n, self.confirm_m)
        if len(track['history']) < window or not all(list(track['history'])[-window:]):
            return False

        positions = list(track['positions'])[-window:]
        if any(box is None for box in positions):
            return False

        displacement = self._distance(
            self._center(positions[-1]),
            self._center(positions[0]),
        )
        diagonal = (self.frame_width ** 2 + self.frame_height ** 2) ** 0.5
        percentage = displacement / diagonal * 100.0 if diagonal > 0 else 0.0
        threshold = self.displacement_pct
        if self._touches_edge(track['box']):
            threshold /= 2.0
        return percentage >= threshold

    def update(self, boxes, frame_idx=None):
        if frame_idx is None:
            self._frame_idx += 1
            frame_idx = self._frame_idx
        else:
            frame_idx = int(frame_idx)
            self._frame_idx = frame_idx

        candidates = []
        for track_index, track in enumerate(self.tracks):
            for box_index, box in enumerate(boxes):
                score = self._match_score(track, box, frame_idx)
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
            if track['missed'] < self.confirm_m or track['history'][-1]
        ]

        for track in self.tracks:
            if self._is_confirmed(track):
                track['confirmed'] = True

        return [
            track['id'] for track in self.tracks
            if track['confirmed'] and track['history'][-1]
        ]

    def get_confirmed_count(self):
        return sum(1 for t in self.tracks if t['confirmed'])

    def update_settings(self, settings):
        self.configure(
            settings.get('tracker_iou_threshold', 0.3),
            settings.get('tracker_ioumin_threshold', 0.2),
            settings.get('tracker_confirm_n', 3),
            settings.get('tracker_confirm_m', 5),
            settings.get('tracker_displacement_pct', 10.0),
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
    def __init__(self, settings):
        self.settings = dict(settings)
        self.tracker = None
        self.frame_idx = 0
        self._last_error_log = -float('inf')
        self.error_log_interval = 5.0
        self._init_tracker()

    def _log_error(self, operation, error):
        now = time.monotonic()
        if now - self._last_error_log < self.error_log_interval:
            return
        self._last_error_log = now
        _LOGGER.error('OC-SORT %s failed: %s', operation, error)

    def _init_tracker(self):
        try:
            self.tracker = OCSort(
                det_thresh=self.settings.get('ocsort_det_thresh', 0.8),
                max_age=self.settings.get('ocsort_max_age', 30),
                min_hits=self.settings.get('ocsort_min_hits', 3),
                iou_threshold=self.settings.get('ocsort_iou_threshold', 0.3),
                delta_t=self.settings.get('ocsort_delta_t', 3),
                asso_func=self.settings.get('ocsort_asso_func', 'iou'),
                inertia=self.settings.get('ocsort_inertia', 0.2),
                use_byte=self.settings.get('ocsort_use_byte', False),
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
                'det_thresh', 'max_age', 'min_hits', 'iou_threshold',
                'delta_t', 'inertia', 'use_byte',
            ):
                setting = 'ocsort_' + key
                if setting in settings:
                    setattr(self.tracker, key, settings[setting])
            if 'ocsort_asso_func' in settings:
                name = settings['ocsort_asso_func']
                if name not in ASSO_FUNCS:
                    raise ValueError('unknown OC-SORT association function: {}'.format(name))
                self.tracker.asso_func = ASSO_FUNCS[name]
        except Exception as error:
            self._log_error('settings update', error)

    def set_frame_size(self, width, height):
        pass

    def reset(self):
        if self.tracker:
            self.tracker.reset()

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
            if len(result) > 0:
                return result[:, 4].astype(int).tolist()
        except Exception as error:
            self._log_error('update', error)
        return []

    def get_confirmed_count(self):
        if self.tracker:
            return self.tracker.get_confirmed_count()
        return 0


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


class FrameProcessor:
    def __init__(self, settings):
        self.settings = dict(settings)
        self.blobs = []
        self.background = None
        self.background_ready = False
        self.detection_enabled = False
        self.calibration_active = False
        self.calibration_target = settings['background_frames']
        self.calibration_count = 0
        self.calibration_sum = None
        self.calibration_samples = []
        self.merge_requested = False
        self.alert_confirmation_frames = settings['signal_frames']
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.tracker = create_tracker(settings)
        self.data = DynamicData().noVisual()
        self.mask_pipe = FilePipeline(
            str(Path(__file__).resolve().parent / 'pipelines' / 'mask.pipe.py'),
            {'blobs': self.blobs},
        )
        self.artifact_filter = None
        self.artifact_notification_pending = False
        self.artifact_detection_frames = 0

    def update_settings(self, settings):
        self.settings = dict(settings)
        self.alert_confirmation_frames = self.settings['signal_frames']
        self.tracker = ensure_tracker(self.tracker, self.settings)
        self.tracker.update_settings(self.settings)

    def start_calibration(self, frames=None):
        if frames is not None:
            self.calibration_target = frames
        self.calibration_active = True
        self.calibration_count = 0
        self.calibration_sum = None
        self.calibration_samples = []
        self.background = None
        self.background_ready = False
        self.detection_enabled = False
        self.reset_alerts()

    def cancel_calibration(self):
        self.calibration_active = False
        self.calibration_count = 0
        self.reset_alerts()

    def start_detection(self):
        self.calibration_active = False
        self.detection_enabled = True
        self.background_ready = True
        self.reset_alerts()

    def request_merge(self):
        if self.background_ready and not self.detection_enabled:
            self.merge_requested = True

    def reset_alerts(self):
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.blobs.clear()
        self.data.nblobs = 0
        self.artifact_notification_pending = False
        self.artifact_detection_frames = 0

    def set_background(self, backgrounds):
        """Set background from list of frames."""
        if backgrounds:
            self.background = backgrounds[0].copy()
            self.background_ready = True
            self.calibration_active = False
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

    def _apply_morphology(self, mask, open_size, close_size):
        open_kernel, close_kernel = _get_morph_kernels(open_size, close_size)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        return mask

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        if (
            not isinstance(bgr_frame, np.ndarray)
            or bgr_frame.dtype != np.uint8
            or bgr_frame.ndim != 3
            or bgr_frame.shape[2] != 3
            or bgr_frame.size == 0
        ):
            raise ValueError('Camera or video returned a frame with an invalid format.')

        output = bgr_frame
        new_alert = False
        detected = False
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

            # Call change_detection_pipe if available (for testing) - use a temp mask
            if hasattr(self, 'change_detection_pipe') and self.change_detection_pipe:
                temp_mask = np.zeros_like(gray)
                background_img = self.change_detection_pipe(Image(temp_mask))
                if background_img is not None:
                    bg_data = background_img.asByte().data
                    if bg_data.ndim == 3 and bg_data.shape[2] == 3:
                        self.background = cv2.cvtColor(bg_data, cv2.COLOR_BGR2GRAY)
                    elif bg_data.ndim == 2:
                        self.background = bg_data.copy()

            # Call blob_pipe if available (for testing)
            if hasattr(self, 'blob_pipe') and self.blob_pipe:
                temp_mask = np.zeros_like(gray)
                self.blob_pipe(Image(temp_mask))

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
                        'alert_confirmed': False,
                        'new_alert': False,
                        'artifact_suspicious': True,
                        'detected': False,
                        'timings': timer.timings,
                    }

            diff = cv2.absdiff(gray, self.background)
            _, thresh = cv2.threshold(diff, self.settings['threshold'], 255, cv2.THRESH_BINARY)
            timer.lap('thresh')
            thresh = self._apply_morphology(thresh, self.settings['morph_open_size'], self.settings['morph_close_size'])
            timer.lap('morph')
            mask_image = Image(thresh)

            # Call change_detection_pipe if available (for testing)
            if hasattr(self, 'change_detection_pipe') and self.change_detection_pipe:
                background_img = self.change_detection_pipe(mask_image)
                if background_img is not None:
                    self.background = cv2.cvtColor(background_img.asByte().data, cv2.COLOR_BGR2GRAY)

            # Call blob_pipe if available (for testing)
            if hasattr(self, 'blob_pipe') and self.blob_pipe:
                self.blob_pipe(mask_image)

            self.blobs[:] = mask_image.extractBlobs(minDistance=8, minArea=self.settings['min_area'])
            timer.lap('blobs')
            max_area_pct = self.settings.get('max_area', 0)
            max_area_px = int(max_area_pct / 100.0 * bgr_frame.shape[0] * bgr_frame.shape[1])
            self.blobs[:] = filter_blobs(self.blobs, max_area_px, self.settings.get('fill_ratio', 0.0))
            timer.lap('filter')
            self.data.nblobs = len(self.blobs)
            for index, blob in enumerate(self.blobs):
                blob.id = index
            detected = bool(self.blobs)
            self.tracker.set_frame_size(bgr_frame.shape[1], bgr_frame.shape[0])
            boxes = [(b.minX, b.minY, b.maxX, b.maxY) for b in self.blobs]
            confirmed = self.tracker.update(boxes, frame_idx)
            if confirmed and not self.alert_confirmed:
                self.alert_confirmed = True
                new_alert = True
            elif not detected:
                self.alert_confirmed = False
                self.tracker.reset()
            timer.lap('track')

            # Call bg_pipe if available (for background update) - skip if artifact_suspicious
            if not artifact_suspicious and hasattr(self, 'bg_pipe') and self.bg_pipe:
                self.bg_pipe(gray)

            output = self.mask_pipe(Image(bgr_frame)).asByte().data
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        if not self.detection_enabled:
            output = bgr_frame

        currently_confirmed = self.tracker.get_confirmed_count() if self.detection_enabled else 0
        result = {
            'frame': output,
            'detection_enabled': self.detection_enabled,
            'calibrating': self.calibration_active,
            'calibration_count': self.calibration_count,
            'calibration_target': self.calibration_target,
            'nblobs': len(self.blobs),
            'nconfirmed': currently_confirmed,
            'alert_confirmed': self.alert_confirmed,
            'new_alert': new_alert,
            'artifact_suspicious': artifact_suspicious,
            'detected': detected,
        }
        if self.detection_enabled and 'timer' in locals():
            result['timings'] = timer.timings
        return result


class MOG2FrameProcessor:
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
        self.tracker = create_tracker(settings)
        self.data = DynamicData().noVisual()
        self.mask_pipe = FilePipeline(
            str(Path(__file__).resolve().parent / 'pipelines' / 'mask.pipe.py'),
            {'blobs': self.blobs},
        )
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

    def update_settings(self, settings):
        previous = self.settings
        self.settings = dict(settings)
        self.alert_confirmation_frames = self.settings['signal_frames']
        self.tracker = ensure_tracker(self.tracker, self.settings)
        self.tracker.update_settings(self.settings)
        if self._model is not None:
            self._model.setVarThreshold(self.settings['mog2_var_threshold'])
            self._model.setBackgroundRatio(self.settings['mog2_background_ratio'])
            self._model.setNMixtures(self.settings['mog2_mixtures'])
            self._model.setVarThresholdGen(self.settings['mog2_var_threshold_gen'])
            self._model.setVarInit(self.settings['mog2_var_init'])
            self._model.setVarMin(self.settings['mog2_var_min'])
            self._model.setVarMax(self.settings['mog2_var_max'])
            self._model.setComplexityReductionThreshold(self.settings['mog2_complexity_reduction'])
            self._model.setShadowValue(self.settings['mog2_shadow_value'])
            self._model.setShadowThreshold(self.settings['mog2_shadow_threshold'])
            if previous.get('mog2_detect_shadows') != self.settings['mog2_detect_shadows']:
                self._reset_model()
            if previous.get('mog2_history') != self.settings['mog2_history']:
                self._reset_model()
            if previous.get('mog2_mixtures') != self.settings['mog2_mixtures']:
                self._reset_model()
            if previous.get('mog2_shadow_value') != self.settings['mog2_shadow_value']:
                self._reset_model()
            if previous.get('mog2_shadow_threshold') != self.settings['mog2_shadow_threshold']:
                self._reset_model()

    def start_detection(self):
        self._reset_model()
        self.calibration_active = False
        self.detection_enabled = True
        self.background_ready = True
        self.reset_alerts()

    def cancel_calibration(self):
        self.calibration_active = False
        self.calibration_count = 0
        self.reset_alerts()

    def reset_alerts(self):
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.blobs.clear()
        self.data.nblobs = 0

    def _apply_morphology(self, mask, open_size, close_size):
        open_kernel, close_kernel = _get_morph_kernels(open_size, close_size)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        return mask

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        if (
            not isinstance(bgr_frame, np.ndarray)
            or bgr_frame.dtype != np.uint8
            or bgr_frame.ndim != 3
            or bgr_frame.shape[2] != 3
            or bgr_frame.size == 0
        ):
            raise ValueError('Camera or video returned a frame with an invalid format.')

        output = bgr_frame
        new_alert = False
        detected = False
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
                    'artifact_suspicious': True,
                    'detected': False,
                    'timings': {},
                }
            timer.lap('apply')
            if self.settings['mog2_detect_shadows']:
                _, foreground = cv2.threshold(foreground, 200, 255, cv2.THRESH_BINARY)
            foreground = self._apply_morphology(
                foreground,
                self.settings['morph_open_size'],
                self.settings['morph_close_size'],
            )
            timer.lap('morph')
            mask_image = Image(foreground)
            self.blobs[:] = mask_image.extractBlobs(minDistance=8, minArea=self.settings['min_area'])
            timer.lap('blobs')
            max_area_pct = self.settings.get('max_area', 0)
            max_area_px = int(max_area_pct / 100.0 * bgr_frame.shape[0] * bgr_frame.shape[1])
            self.blobs[:] = filter_blobs(self.blobs, max_area_px, self.settings.get('fill_ratio', 0.0))
            timer.lap('filter')
            self.data.nblobs = len(self.blobs)
            for index, blob in enumerate(self.blobs):
                blob.id = index
            detected = bool(self.blobs)
            self.tracker.set_frame_size(bgr_frame.shape[1], bgr_frame.shape[0])
            boxes = [(b.minX, b.minY, b.maxX, b.maxY) for b in self.blobs]
            confirmed_tracks = self.tracker.update(boxes, frame_idx)
            currently_confirmed = self.tracker.get_confirmed_count()
            if confirmed_tracks and not self.alert_confirmed:
                self.alert_confirmed = True
                new_alert = True
            elif not detected:
                self.alert_confirmed = False
                self.tracker.reset()
            timer.lap('track')
            output = self.mask_pipe(Image(bgr_frame)).asByte().data
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        if not self.detection_enabled:
            output = bgr_frame

        currently_confirmed = self.tracker.get_confirmed_count() if self.detection_enabled else 0
        result = {
            'frame': output,
            'detection_enabled': self.detection_enabled,
            'calibrating': False,
            'calibration_count': 0,
            'calibration_target': 0,
            'nblobs': len(self.blobs),
            'nconfirmed': currently_confirmed,
            'alert_confirmed': self.alert_confirmed,
            'new_alert': new_alert,
            'artifact_suspicious': artifact_suspicious,
            'detected': detected,
        }
        if self.detection_enabled:
            result['timings'] = timer.timings
        return result


class GSOCFrameProcessor:
    def __init__(self, settings):
        self.settings = dict(settings)
        self.blobs = []
        self.background_ready = False
        self.detection_enabled = False
        self.calibration_active = True
        self.calibration_target = settings.get('gsoc_warmup_frames', 30)
        self.calibration_count = 0
        self.calibration_sum = None
        self.calibration_samples = []
        self.merge_requested = False
        self.alert_confirmation_frames = settings['signal_frames']
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.tracker = create_tracker(settings)
        self.data = DynamicData().noVisual()
        self.mask_pipe = FilePipeline(
            str(Path(__file__).resolve().parent / 'pipelines' / 'mask.pipe.py'),
            {'blobs': self.blobs},
        )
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

    def update_settings(self, settings):
        previous = self.settings
        self.settings = dict(settings)
        self.alert_confirmation_frames = self.settings['signal_frames']
        self.tracker = ensure_tracker(self.tracker, self.settings)
        self.tracker.update_settings(self.settings)
        if self._model is not None:
            if previous.get('gsoc_motion_compensation') != self.settings['gsoc_motion_compensation']:
                self._reset_model()
            if previous.get('gsoc_samples') != self.settings['gsoc_samples']:
                self._reset_model()
            if previous.get('gsoc_replace_rate') != self.settings['gsoc_replace_rate']:
                self._reset_model()
            if previous.get('gsoc_propagation_rate') != self.settings['gsoc_propagation_rate']:
                self._reset_model()
            if previous.get('gsoc_hits_threshold') != self.settings['gsoc_hits_threshold']:
                self._reset_model()
            if previous.get('gsoc_alpha') != self.settings['gsoc_alpha']:
                self._reset_model()
            if previous.get('gsoc_beta') != self.settings['gsoc_beta']:
                self._reset_model()
            if previous.get('gsoc_blinking_suppression_decay') != self.settings['gsoc_blinking_suppression_decay']:
                self._reset_model()
            if previous.get('gsoc_blinking_suppression_multiplier') != self.settings['gsoc_blinking_suppression_multiplier']:
                self._reset_model()
            if previous.get('gsoc_noise_removal_background') != self.settings['gsoc_noise_removal_background']:
                self._reset_model()
            if previous.get('gsoc_noise_removal_foreground') != self.settings['gsoc_noise_removal_foreground']:
                self._reset_model()

    def start_detection(self):
        self._reset_model()
        self.calibration_active = True
        self.calibration_count = 0
        self.detection_enabled = True
        self.background_ready = True
        self.reset_alerts()

    def cancel_calibration(self):
        self.calibration_active = False
        self.calibration_count = 0
        self.reset_alerts()

    def reset_alerts(self):
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.blobs.clear()
        self.data.nblobs = 0

    def _apply_morphology(self, mask, open_size, close_size):
        open_kernel, close_kernel = _get_morph_kernels(open_size, close_size)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        return mask

    def process_frame(self, bgr_frame, use_artifact_filter=False, frame_idx=None):
        if (
            not isinstance(bgr_frame, np.ndarray)
            or bgr_frame.dtype != np.uint8
            or bgr_frame.ndim != 3
            or bgr_frame.shape[2] != 3
            or bgr_frame.size == 0
        ):
            raise ValueError('Camera or video returned a frame with an invalid format.')

        output = bgr_frame
        new_alert = False
        detected = False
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
                    'artifact_suspicious': True,
                    'detected': False,
                    'timings': {},
                }
            timer.lap('apply')
            foreground = self._apply_morphology(
                foreground,
                self.settings['morph_open_size'],
                self.settings['morph_close_size'],
            )
            timer.lap('morph')
            mask_image = Image(foreground)
            self.blobs[:] = mask_image.extractBlobs(minDistance=8, minArea=self.settings['min_area'])
            timer.lap('blobs')
            max_area_pct = self.settings.get('max_area', 0)
            max_area_px = int(max_area_pct / 100.0 * bgr_frame.shape[0] * bgr_frame.shape[1])
            self.blobs[:] = filter_blobs(self.blobs, max_area_px, self.settings.get('fill_ratio', 0.0))
            timer.lap('filter')
            self.data.nblobs = len(self.blobs)
            for index, blob in enumerate(self.blobs):
                blob.id = index
            detected = bool(self.blobs)
            self.tracker.set_frame_size(bgr_frame.shape[1], bgr_frame.shape[0])
            boxes = [(b.minX, b.minY, b.maxX, b.maxY) for b in self.blobs]
            confirmed_tracks = self.tracker.update(boxes, frame_idx)
            currently_confirmed = self.tracker.get_confirmed_count()
            if confirmed_tracks and not self.alert_confirmed:
                self.alert_confirmed = True
                new_alert = True
            elif not detected:
                self.alert_confirmed = False
                self.tracker.reset()
            timer.lap('track')
            output = self.mask_pipe(Image(bgr_frame)).asByte().data
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        if not self.detection_enabled:
            output = bgr_frame

        currently_confirmed = self.tracker.get_confirmed_count() if self.detection_enabled else 0
        result = {
            'frame': output,
            'detection_enabled': self.detection_enabled,
            'calibrating': self.calibration_active,
            'calibration_count': self.calibration_count,
            'calibration_target': self.calibration_target,
            'nblobs': len(self.blobs),
            'nconfirmed': currently_confirmed,
            'alert_confirmed': self.alert_confirmed,
            'new_alert': new_alert,
            'artifact_suspicious': artifact_suspicious,
            'detected': detected,
        }
        if self.detection_enabled:
            result['timings'] = timer.timings
        return result


class SubsenseFrameProcessor:
    """SuBSENSE background subtractor via pybgs with GSOC-style post-processing."""

    def __init__(self, settings):
        self.settings = {}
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
        self.tracker = create_tracker(settings)
        self.data = DynamicData().noVisual()
        self.mask_pipe = FilePipeline(
            str(Path(__file__).resolve().parent / 'pipelines' / 'mask.pipe.py'),
            {'blobs': self.blobs},
        )
        self._model = None
        self.update_settings(settings)
        self._reset_model()

    def _reset_model(self):
        try:
            import pybgs
            self._model = pybgs.SuBSENSE()
        except ImportError:
            raise RuntimeError(
                'SuBSENSE requires pybgs. Install with: pixi run -e default python -c "import pybgs" '
                'or ensure pybgs is available in the Python environment.'
            )

    def update_settings(self, settings):
        previous = self.settings
        self.settings = dict(settings)
        self.alert_confirmation_frames = self.settings['signal_frames']
        self.tracker = ensure_tracker(self.tracker, self.settings)
        self.tracker.update_settings(self.settings)
        # Note: pybgs SuBSENSE doesn't expose parameters at runtime, so we can't update them live.
        # If any SuBSENSE-specific settings changed, we'd need to reset the model (not supported by pybgs).
        # For now, only post-processing params are live-updatable.
        if self._model is not None:
            for key in ('morph_open_size', 'morph_close_size', 'max_area', 'fill_ratio'):
                if previous.get(key) != self.settings[key]:
                    pass  # Post-processing params don't require model reset

    def start_detection(self):
        self._reset_model()
        self.calibration_active = False
        self.detection_enabled = True
        self.background_ready = True
        self.reset_alerts()

    def cancel_calibration(self):
        self.calibration_active = False
        self.calibration_count = 0
        self.reset_alerts()

    def reset_alerts(self):
        self.consecutive_detection_frames = 0
        self.alert_confirmed = False
        self.blobs.clear()
        self.data.nblobs = 0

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
        if (
            not isinstance(bgr_frame, np.ndarray)
            or bgr_frame.dtype != np.uint8
            or bgr_frame.ndim != 3
            or bgr_frame.shape[2] != 3
            or bgr_frame.size == 0
        ):
            raise ValueError('Camera or video returned a frame with an invalid format.')
        output = bgr_frame
        new_alert = False
        detected = False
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
                    'artifact_suspicious': True,
                    'detected': False,
                    'timings': {},
                }
            timer.lap('apply')
            # pybgs returns 0/255 mask
            foreground_mask = np.where(foreground == 255, 255, 0).astype(np.uint8)
            # Adaptive morphology kernels based on resolution
            open_kernel, close_kernel = self._get_adaptive_kernels(
                self.settings['morph_open_size'],
                self.settings['morph_close_size'],
                bgr_frame.shape[1]
            )
            # Only apply if kernel size > 0
            if self.settings.get('subsense_morph_open_size', 3) > 0:
                foreground_mask = cv2.morphologyEx(foreground_mask, cv2.MORPH_OPEN, open_kernel)
            if self.settings.get('subsense_morph_close_size', 7) > 0:
                foreground_mask = cv2.morphologyEx(foreground_mask, cv2.MORPH_CLOSE, close_kernel)
            timer.lap('morph')
            mask_image = Image(foreground_mask)
            self.blobs[:] = mask_image.extractBlobs(
                minDistance=8,
                minArea=self.settings['min_area'],
            )
            timer.lap('blobs')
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
            detected = bool(self.blobs)
            self.tracker.set_frame_size(
                bgr_frame.shape[1], bgr_frame.shape[0]
            )
            boxes = [
                (b.minX, b.minY, b.maxX, b.maxY) for b in self.blobs
            ]
            confirmed_tracks = self.tracker.update(boxes, frame_idx)
            currently_confirmed = self.tracker.get_confirmed_count()
            if confirmed_tracks and not self.alert_confirmed:
                self.alert_confirmed = True
                new_alert = True
            elif not detected:
                self.alert_confirmed = False
                self.tracker.reset()
            timer.lap('track')
            output = self.mask_pipe(Image(bgr_frame)).asByte().data
            timer.lap('mask')
        else:
            self.merge_requested = False
            self.reset_alerts()
            output = bgr_frame

        currently_confirmed = self.tracker.get_confirmed_count() if self.detection_enabled else 0
        result = {
            'frame': output,
            'detection_enabled': self.detection_enabled,
            'calibrating': False,
            'calibration_count': 0,
            'calibration_target': 0,
            'nblobs': len(self.blobs),
            'nconfirmed': currently_confirmed,
            'alert_confirmed': self.alert_confirmed,
            'new_alert': new_alert,
            'artifact_suspicious': artifact_suspicious,
            'detected': detected,
        }
        if self.detection_enabled:
            result['timings'] = timer.timings
        return result