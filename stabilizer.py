"""Reference-frame camera stabilization (pure OpenCV/numpy, no Qt).

Each processing frame is aligned to a slowly updated REFERENCE frame rather
than to the previous frame, so jitter is removed instead of delayed.  The
estimate runs on a gray copy of at most ``ESTIMATE_MAX_DIMENSION`` px with a
Hanning window; pixels inside committed ROI ignore zones get zero weight
(feathered) so waving regions the user excluded cannot bias the estimate.
"""

import logging
import time
from dataclasses import dataclass
from typing import Tuple

import cv2
import numpy as np

from params import PARAM_SPECS
from roi import RoiMaskCache


_LOGGER = logging.getLogger(__name__)
ERROR_LOG_INTERVAL_S = 5.0


ESTIMATE_MAX_DIMENSION = 320
# Gray levels; internal constant, not a user setting (see _update_reference).
REFERENCE_UPDATE_MAX_DIFF = 25.0
ROI_FEATHER_PX = 4.0
# S16 N: headlights in a dark picture pull the estimate with them (up to 24 px before a camera that stands). A shift counts
# only when it brings the picture this much nearer to the reference than the opposite shift, and nearer than none.
AGREES_SHARE = 0.9

STABILIZER_KEYS = (
    'wind_stabilization',
    'stabilization_min_shift_px',
    'stabilization_max_shift_pct',
    'stabilization_min_response',
    'stabilization_reference_ema',
    'stabilization_rereference_frames',
)
# Defaults come from the settings registry (single source of truth).
STABILIZER_DEFAULTS = {key: PARAM_SPECS[key].default for key in STABILIZER_KEYS}

STATUS_DISABLED = 'disabled'
STATUS_REFERENCE = 'reference'
STATUS_ALIGNED = 'aligned'
STATUS_BELOW_MIN = 'below_min'
STATUS_LOW_RESPONSE = 'low_response'
STATUS_ABOVE_MAX = 'above_max'
STATUS_REREFERENCED = 'rereferenced'
STATUS_UNSURE = 'unsure'


def default_stabilizer_settings():
    return dict(STABILIZER_DEFAULTS)


@dataclass
class StabilizationResult:
    """Outcome for one frame.

    ``shift`` is the displacement (dx, dy) in processing px of the current
    frame's content relative to the reference that was compensated by the
    warp; ``(0, 0)`` when no warp was applied.  A box found in ``frame`` maps
    back to the raw frame by adding ``shift``.
    """

    frame: np.ndarray
    shift: Tuple[float, float] = (0.0, 0.0)
    status: str = STATUS_DISABLED
    response: float = 0.0
    rereferenced: bool = False

    @property
    def applied(self):
        return self.shift != (0.0, 0.0)


class FrameStabilizer:
    def __init__(self, settings=None):
        self.settings = default_stabilizer_settings()
        self._reference = None
        self._frames_above_max = 0
        self._frames_unsure = 0
        self._held = (0.0, 0.0)               # the last shift that was right, at the size of the estimate
        self._window = None
        self._window_key = None
        self._roi_cache, self._half_roi_cache = RoiMaskCache(), RoiMaskCache()
        self._last_error_log = float('-inf')
        self.update_settings(settings or {})

    def update_settings(self, settings):
        for key, default in STABILIZER_DEFAULTS.items():
            self.settings[key] = settings.get(key, self.settings.get(key, default))
        if not self.enabled:
            self.reset()

    @property
    def enabled(self):
        return bool(self.settings['wind_stabilization'])

    @property
    def reference(self):
        """Copy of the current reference (estimate resolution, float32) or None."""
        return None if self._reference is None else self._reference.copy()

    def reset(self):
        self._reference = None
        self._frames_above_max = self._frames_unsure = 0
        self._held = (0.0, 0.0)

    def process(self, frame, roi_zones=None):
        if not self.enabled:
            self.reset()
            return StabilizationResult(frame)

        small, scale = self._estimate_gray(frame)
        if self._reference is None or self._reference.shape != small.shape:
            self._take_reference(small)
            return StabilizationResult(frame, status=STATUS_REFERENCE)

        reference, current, window = self._correlation_inputs(small, roi_zones)
        try:
            (small_dx, small_dy), response = cv2.phaseCorrelate(
                reference, current, window
            )
        except cv2.error as error:
            self._log_error(error)
            return StabilizationResult(frame, status=STATUS_LOW_RESPONSE)
        response = float(response)
        clear = np.isfinite(response) and response >= float(self.settings['stabilization_min_response'])
        dx = float(small_dx) / scale
        dy = float(small_dy) / scale
        magnitude = float(np.hypot(dx, dy))
        max_shift = (
            float(self.settings['stabilization_max_shift_pct']) / 100.0
            * frame.shape[1]
        )

        found = (float(small_dx), float(small_dy))
        if not clear or magnitude >= float(self.settings['stabilization_min_shift_px']) and not self._agrees(small, found, roi_zones):
            found, magnitude = self._held, 0.0                 # a camera that was nudged stays there
            if found == (0.0, 0.0) or not self._agrees(small, found, roi_zones):
                return self._unsure(frame, small, scale, response, STATUS_UNSURE if clear else STATUS_LOW_RESPONSE)
        if magnitude > max_shift:
            self._frames_above_max += 1
            limit = max(1, int(self.settings['stabilization_rereference_frames']))
            if self._frames_above_max >= limit:
                self._take_reference(small)
                return StabilizationResult(
                    frame,
                    status=STATUS_REREFERENCED,
                    response=response,
                    rereferenced=True,
                )
            factor = max_shift / magnitude
            shift = (dx * factor, dy * factor)
            return StabilizationResult(
                self._warp(frame, shift),
                shift=shift,
                status=STATUS_ABOVE_MAX,
                response=response,
            )

        self._frames_above_max = self._frames_unsure = 0
        if np.hypot(*found) / scale < float(self.settings['stabilization_min_shift_px']):
            self._update_reference(small)
            self._held = (0.0, 0.0)
            return StabilizationResult(
                frame, status=STATUS_BELOW_MIN, response=response
            )

        self._held = found
        shift = (found[0] / scale, found[1] / scale)
        self._update_reference(self._warp(small, found))
        return StabilizationResult(
            self._warp(frame, shift),
            shift=shift,
            status=STATUS_ALIGNED,
            response=response,
        )

    # -- internals ---------------------------------------------------------

    def _unsure(self, frame, small, scale, response, status):
        """Something else than the camera moves: the picture stays where it was put last. When that lasts, the reference is what
        is old: the new one is what the model gets, so nothing moves for it."""
        held = self._held
        if status == STATUS_UNSURE:
            self._frames_unsure += 1
            if self._frames_unsure >= max(1, int(self.settings['stabilization_rereference_frames'])):
                self._take_reference(small if held == (0.0, 0.0) else self._warp(small, held))
                self._held = held
        if held == (0.0, 0.0):
            return StabilizationResult(frame, status=status, response=response)
        shift = held[0] / scale, held[1] / scale
        return StabilizationResult(self._warp(frame, shift), shift=shift, status=status, response=response)

    def _log_error(self, error):
        now = time.monotonic()
        if now - self._last_error_log < ERROR_LOG_INTERVAL_S:
            return
        self._last_error_log = now
        _LOGGER.error('Stabilizer phase correlation failed: %s', error)

    @staticmethod
    def _estimate_gray(frame):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        height, width = gray.shape[:2]
        longest = max(height, width)
        scale = 1.0
        if longest > ESTIMATE_MAX_DIMENSION:
            scale = ESTIMATE_MAX_DIMENSION / float(longest)
            size = (max(1, round(width * scale)), max(1, round(height * scale)))
            gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
            scale = gray.shape[1] / float(width)
        return gray.astype(np.float32), scale

    def _agrees(self, small, shift, roi_zones=None):
        """The picture moved by ``shift`` lies on the reference. The opposite shift blurs it just as much, so noise alone never
        looks like an improvement; a light or an object counts only up to a limit, an ignore zone not at all."""
        half = small.shape[1] // 2, small.shape[0] // 2                         # as good for this, with a quarter of the work
        picture, reference = (cv2.resize(image, half, interpolation=cv2.INTER_AREA) for image in (small, self._reference))
        dx, dy = shift[0] / 2.0, shift[1] / 2.0
        x, y = int(np.ceil(abs(dx))) + 1, int(np.ceil(abs(dy))) + 1
        if 2 * x >= half[0] or 2 * y >= half[1]:
            return False
        seen = np.zeros(half[::-1], np.uint8)
        seen[y:half[1] - y, x:half[0] - x] = 1
        if roi_zones:
            open_part = seen * (self._half_roi_cache.get(roi_zones, *half) == 0)
            seen = open_part if open_part.any() else seen
        apart = (picture - reference)[::2, ::2]
        reference += float(np.median(apart[seen[::2, ::2] > 0]))                 # the exposure; a lamp does not shift the median

        def difference(image):
            return cv2.mean(cv2.min(cv2.absdiff(image, reference), REFERENCE_UPDATE_MAX_DIFF), seen)[0]

        moved = difference(self._warp(picture, (dx, dy)))
        return moved < difference(picture) and moved < AGREES_SHARE * difference(self._warp(picture, (-dx, -dy)))

    def _take_reference(self, small):
        self._reference = small.copy()
        self._frames_above_max = self._frames_unsure = 0
        self._held = (0.0, 0.0)

    def _update_reference(self, aligned_small):
        """EMA-update the reference only where it agrees with the aligned frame.

        Pixels that differ from the reference by more than
        ``REFERENCE_UPDATE_MAX_DIFF`` gray levels (after removing the global
        mean, so an exposure change is not mistaken for disagreement) belong to
        moving objects; blending them in lets a textured object dominate the
        phase correlation (measured: 3.4 px bias -> 0.15 px with this mask).
        """
        rate = float(self.settings['stabilization_reference_ema'])
        if rate <= 0:
            return
        offset = float(aligned_small.mean()) - float(self._reference.mean())
        diff = cv2.absdiff(aligned_small - offset, self._reference)
        mask = (diff < REFERENCE_UPDATE_MAX_DIFF).astype(np.uint8)
        cv2.accumulateWeighted(aligned_small, self._reference, min(1.0, rate), mask)

    def _correlation_window(self, shape, roi_zones):
        """Hanning window multiplied by a feathered "outside ROI" mask.

        Excluded pixels get zero weight with a soft edge, so the zone border
        itself (identical in both frames) cannot form a correlation peak at
        zero shift.
        """
        key = (shape, tuple(tuple(zone) for zone in (roi_zones or ())))
        if self._window is not None and self._window_key == key:
            return self._window
        window = cv2.createHanningWindow((shape[1], shape[0]), cv2.CV_32F)
        if roi_zones:
            mask = self._roi_cache.get(roi_zones, shape[1], shape[0])
            keep = (mask == 0).astype(np.float32)
            if keep.any():
                keep = cv2.GaussianBlur(keep, (0, 0), ROI_FEATHER_PX)
                keep[mask != 0] = 0.0
                window = window * keep
        self._window = window
        self._window_key = key
        return window

    def _correlation_inputs(self, small, roi_zones):
        """Return fresh zero-mean (reference, current) arrays and the window.

        New arrays every call: OpenCV 4.13 phaseCorrelate modifies its inputs
        in place, which would corrupt the stored reference.  Zero-mean inputs
        make zero window weight mean "no information".
        """
        window = self._correlation_window(small.shape, roi_zones)
        weight = float(window.sum())
        if weight <= 0:
            window = self._correlation_window(small.shape, None)
            weight = float(window.sum())
        reference = self._reference - float((self._reference * window).sum() / weight)
        current = small - float((small * window).sum() / weight)
        return reference, current, window

    @staticmethod
    def _warp(image, shift):
        dx, dy = shift
        matrix = np.float32([[1, 0, -dx], [0, 1, -dy]])
        return cv2.warpAffine(
            image,
            matrix,
            (image.shape[1], image.shape[0]),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )
