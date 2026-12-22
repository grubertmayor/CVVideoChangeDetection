"""Corrupted-frame filter: the first stage after resizing to processing size.

Pure numpy/OpenCV, no Qt.  Live, video and ``tools.eval_events`` run every
processing frame through ``CorruptionFilter.process`` before stabilization,
the exposure guard and the background model.  A rejected frame never reaches
them and never updates a baseline.

Metrics are computed on a gray copy whose longest side is <= ``MAX_SIDE`` px
and compared with an EMA baseline built from accepted frames only.  Texture
metrics are divided by the mean gray level, so a global brightness change
(lights on, auto-exposure) keeps them near 1 and is left to the exposure guard.

A frame is rejected when
  * it is near-uniform (black, gray, single colour): gray std below
    ``UNIFORM_ABS_STD``, or relative std below ``corruption_uniform_ratio`` of
    the baseline; or
  * many pixels changed vs the previous accepted frame
    (``corruption_changed_fraction``) AND its texture is abnormal: Laplacian or
    Sobel-gradient ratio below its threshold, or the share of 8-row bands that
    lost their vertical texture (macroblock smearing) above
    ``corruption_smear_share``.  The changed fraction alone never rejects, so a
    gradual focus/fog change or a large object cannot blind the detector.

Safety valve: after ``corruption_valve_frames`` consecutive rejections the
current frame is accepted as the new normal (baselines re-taken) and the
filter reports ``DEGRADED`` once.  While degraded the absolute uniform floor
does not apply, so a persistently black stream is accepted (the exposure
guard decides about the model).  ``RECOVERED`` follows only when a frame
passes every check against the baseline from before the degradation.

Known limit: a flat object covering the full width of the lower half that
appears in one frame looks exactly like a gray-filled smear; it is rejected
until the safety valve accepts it (``corruption_valve_frames`` frames).
"""

import logging
import time
from collections import namedtuple

import cv2
import numpy as np

from params import PARAM_SPECS


CORRUPTION_KEYS = (
    'corruption_filter_enabled',
    'corruption_laplacian_ratio',
    'corruption_gradient_ratio',
    'corruption_smear_share',
    'corruption_changed_fraction',
    'corruption_uniform_ratio',
    'corruption_valve_frames',
)
CORRUPTION_DEFAULTS = {key: PARAM_SPECS[key].default for key in CORRUPTION_KEYS}

MAX_SIDE = 160
BASELINE_EMA = 0.05
COLD_START_FRAMES = 5
UNIFORM_ABS_STD = 1.0      # gray levels at <= 160 px
# Changed area is measured on 8x8 blocks: a block changed when its mean
# absolute difference vs the previous accepted frame exceeds
# max(MIN, FACTOR x the scene's usual (median) block difference).  Averaging
# over a block separates a real content change from sensor noise even when
# the scene has little contrast.
CHANGE_BLOCK = 8
CHANGE_MIN_LEVELS = 1.5
CHANGE_FACTOR = 2.0
BAND_ROWS = 8
BAND_COLLAPSE = 0.25       # band lost its texture: < 25% of its usual share
# A frame rejected only for global texture loss (Laplacian/gradient) may be a
# real, defocused object filling the view: after this many such frames in a
# row the next one is accepted, so a real arrival is delayed by <= 2 frames.
TEXTURE_ONLY_MAX_RUN = 2
_EPS = 1e-3

# Events (state changes) reported by ``process``.
CORRUPTED = 'corrupted'    # ok -> rejecting
RECOVERED = 'recovered'    # rejecting or degraded -> ok
DEGRADED = 'degraded'      # safety valve accepted a suspicious frame

CorruptionResult = namedtuple(
    'CorruptionResult', ('accepted', 'reason', 'event', 'metrics')
)

_LOG = logging.getLogger(__name__)


class CorruptionFilter:
    def __init__(self, settings=None):
        self.settings = dict(CORRUPTION_DEFAULTS)
        self.rejected_total = 0
        self._last_error_log = 0.0
        self.reset()
        self.update_settings(settings or {})

    def reset(self):
        self._baseline = None
        self._accepted = 0
        self._previous = None
        self._run = 0
        self._rejecting = False  # inside a run of rejected frames
        self._texture_run = 0    # consecutive texture-only rejections
        self._degraded = False   # the safety valve took a new normal
        self._normal = None      # (baseline, previous, accepted) before it

    def update_settings(self, settings):
        for key, default in CORRUPTION_DEFAULTS.items():
            self.settings[key] = settings.get(key, self.settings.get(key, default))
        if not self.enabled:
            self.reset()

    @property
    def enabled(self):
        return bool(self.settings['corruption_filter_enabled'])

    @property
    def degraded(self):
        return self._degraded

    def process(self, bgr_frame):
        """Return a ``CorruptionResult`` for one processing frame.

        Events: CORRUPTED when a rejection run starts, RECOVERED when it ends
        (or when the pre-degradation scene returns), DEGRADED once when the
        safety valve takes a new normal.  While degraded, rejection runs are
        not reported again.
        """
        if not self.enabled:
            return CorruptionResult(True, None, None, {})
        try:
            gray = _small_gray(bgr_frame)
            metrics = _measure(gray)
        except cv2.error as error:
            # Never block the pipeline on a measuring error: accept the frame.
            self._log_error('corruption metrics failed: %s', error)
            return CorruptionResult(True, None, None, {})
        if self._previous is not None and self._previous.shape != gray.shape:
            self.reset()  # processing size or aspect changed

        if self._degraded and self._looks_normal_again(gray, metrics):
            # The pre-degradation scene is back: restore its baseline.
            self._baseline, self._previous, self._accepted = self._normal
            self._normal = None
            self._degraded = False
            self._rejecting = False
            self._run = 0
            self._accept(gray, metrics)
            return CorruptionResult(True, None, RECOVERED, metrics)

        reason = self._suspicion(gray, metrics)
        if reason is not None and metrics.get('texture_only'):
            self._texture_run += 1
            if self._texture_run > TEXTURE_ONLY_MAX_RUN:
                reason = None  # likely a real large defocused object
        else:
            self._texture_run = 0
        if reason is None:
            self._texture_run = 0
            event = RECOVERED if self._rejecting and not self._degraded else None
            self._rejecting = False
            self._run = 0
            self._accept(gray, metrics)
            return CorruptionResult(True, None, event, metrics)

        self._run += 1
        valve = int(self.settings['corruption_valve_frames'])
        if self._run > max(1, valve):
            # Never blind for good: take this frame as the new normal.
            event = None
            if not self._degraded:
                self._normal = (self._baseline, self._previous, self._accepted)
                self._degraded = True
                event = DEGRADED
            self._baseline = None
            self._accepted = 0
            self._previous = None  # motion baseline restarts from this frame
            self._rejecting = False
            self._run = 0
            self._accept(gray, metrics)
            return CorruptionResult(True, reason, event, metrics)

        self.rejected_total += 1
        event = CORRUPTED if not self._rejecting and not self._degraded else None
        self._rejecting = True
        return CorruptionResult(False, reason, event, metrics)

    def _looks_normal_again(self, gray, metrics):
        """True when the frame passes every check against the old baseline."""
        if self._normal is None or metrics['std'] < UNIFORM_ABS_STD:
            return False
        current = (self._baseline, self._previous, self._accepted)
        self._baseline, self._previous, self._accepted = self._normal
        self._degraded = False
        try:
            return self._suspicion(gray, dict(metrics)) is None
        finally:
            self._baseline, self._previous, self._accepted = current
            self._degraded = True

    def _suspicion(self, gray, metrics):
        if metrics['std'] < UNIFORM_ABS_STD and not self._degraded:
            return 'uniform frame (std {:.1f})'.format(metrics['std'])
        base = self._baseline
        if base is None or self._accepted < COLD_START_FRAMES:
            return None
        settings = self.settings
        if base['std_n'] > _EPS and (
            metrics['std_n'] < settings['corruption_uniform_ratio'] * base['std_n']
        ):
            return 'uniform frame (contrast {:.2f} of normal)'.format(
                metrics['std_n'] / base['std_n']
            )
        blocks = _block_differences(gray, self._previous)
        level = max(CHANGE_MIN_LEVELS, CHANGE_FACTOR * base['motion'])
        changed = float(np.mean(blocks > level)) if blocks.size else 0.0
        metrics['changed'] = changed
        if changed <= settings['corruption_changed_fraction']:
            return None
        laplacian = metrics['lap_n'] / max(base['lap_n'], _EPS)
        gradient = metrics['grad_n'] / max(base['grad_n'], _EPS)
        smear = _smear_share(metrics['bands'], base['bands'])
        metrics.update(laplacian_ratio=laplacian, gradient_ratio=gradient, smear=smear)
        if smear > settings['corruption_smear_share']:
            return 'macroblock smear ({:.0%} of rows)'.format(smear)
        metrics['texture_only'] = True
        if laplacian < settings['corruption_laplacian_ratio']:
            return 'sharpness lost (laplacian {:.2f} of normal)'.format(laplacian)
        if gradient < settings['corruption_gradient_ratio']:
            return 'edges lost (gradient {:.2f} of normal)'.format(gradient)
        return None

    def _accept(self, gray, metrics):
        if self._previous is None:
            motion = 0.0
        else:
            blocks = _block_differences(gray, self._previous)
            motion = float(np.median(blocks)) if blocks.size else 0.0
        self._previous = gray
        self._accepted += 1
        values = {
            'lap_n': metrics['lap_n'],
            'grad_n': metrics['grad_n'],
            'std_n': metrics['std_n'],
            'bands': metrics['bands'],
            'motion': motion,
        }
        if self._baseline is None:
            self._baseline = {k: np.copy(v) if k == 'bands' else v for k, v in values.items()}
            return
        rate = (
            1.0 / self._accepted
            if self._accepted <= COLD_START_FRAMES
            else BASELINE_EMA
        )
        for key, value in values.items():
            self._baseline[key] = self._baseline[key] + rate * (
                value - self._baseline[key]
            )

    def _log_error(self, message, *args):
        now = time.monotonic()
        if now - self._last_error_log >= 5.0:
            self._last_error_log = now
            _LOG.error(message, *args)


def _small_gray(bgr_frame):
    gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape
    longest = max(height, width)
    if longest > MAX_SIDE:
        scale = MAX_SIDE / longest
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
    return gray.astype(np.float32)


def _measure(gray):
    mean = float(gray.mean())
    scale = max(mean, 1.0)
    laplacian = cv2.Laplacian(gray, cv2.CV_32F)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    magnitude = cv2.magnitude(gx, gy)
    vertical = np.abs(np.diff(gray, axis=0))
    rows = (vertical.shape[0] // BAND_ROWS) * BAND_ROWS
    if rows:
        bands = vertical[:rows].reshape(-1, BAND_ROWS, vertical.shape[1]).mean(axis=(1, 2))
    else:
        bands = np.zeros(0, dtype=np.float32)
    std = float(gray.std())
    return {
        'mean': mean,
        'std': std,
        'std_n': std / scale,
        'lap_n': float(laplacian.std()) / scale,
        'grad_n': float(magnitude.std()) / scale,
        'bands': bands.astype(np.float64) / scale,
    }


def _block_differences(gray, previous):
    """Mean absolute difference per CHANGE_BLOCK x CHANGE_BLOCK block."""
    rows = (gray.shape[0] // CHANGE_BLOCK) * CHANGE_BLOCK
    cols = (gray.shape[1] // CHANGE_BLOCK) * CHANGE_BLOCK
    if not rows or not cols:
        return np.zeros(0, dtype=np.float32)
    difference = np.abs(gray[:rows, :cols] - previous[:rows, :cols])
    return cv2.resize(
        difference, (cols // CHANGE_BLOCK, rows // CHANGE_BLOCK),
        interpolation=cv2.INTER_AREA,
    ).ravel()


def _smear_share(bands, base_bands):
    """Share of 8-row bands whose vertical texture collapsed vs the baseline."""
    if bands.size == 0:
        return 0.0
    ratios = bands / np.maximum(base_bands, _EPS)
    typical = max(float(np.percentile(ratios, 75)), _EPS)
    return float(np.mean(ratios < BAND_COLLAPSE * typical))
