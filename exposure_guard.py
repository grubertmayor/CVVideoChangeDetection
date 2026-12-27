"""Detect abrupt global brightness changes (auto-exposure, lights, IR switch).

Pure numpy/OpenCV, no Qt.  ``BaseProcessor`` feeds it the mean brightness of
every processing frame on a ``GRID`` x ``GRID`` grid of cells (ROI ignore
zones excluded) and relearns the background when it reports a jump.  Time is
counted in frames (converted with the source FPS) so live, video and headless
evaluation behave the same.

Jump rule, per cell (both must hold, so a slow drift never qualifies):
  |mean - EMA| / max(EMA, 1)            > threshold
  |mean - mean 3 frames ago| / max(., 1) > threshold / 2
A frame is a jump only when at least ``CELL_AGREEMENT`` of the valid cells
jump in the same direction.  An exposure change moves every cell; a large
bright object that appears at once moves only the cells it covers (measured:
a 6% vehicle raised the global mean by 20% and, with a global rule, made the
guard reset the model and miss the vehicle).

Flicker rule: jumps during a guard warm-up only re-baseline the EMA.  The
``FLICKER_MAX_RESTARTS``-th guard restart within ``FLICKER_WINDOW_S`` starts a
``FLICKER_PAUSE_S`` pause; detection runs normally meanwhile, because a missed
event is worse than a duplicate alert.  The flicker constants are the values
agreed for P0.6 (not user settings).
"""

from collections import deque

import cv2
import numpy as np

from params import PARAM_SPECS


EXPOSURE_KEYS = (
    'exposure_guard_enabled',
    'exposure_jump_threshold_pct',
    'exposure_ema_rate',
    'exposure_warmup_frames',
)
LIGHT_KEY = 'light_switch_guard_enabled'      # S16 L: its restarts count against the same flicker limit
EXPOSURE_DEFAULTS = {key: PARAM_SPECS[key].default for key in EXPOSURE_KEYS}

JUMP_LOOKBACK_FRAMES = 3
GRID = 4
CELL_AGREEMENT = 2.0 / 3.0
MIN_CELL_COVERAGE = 0.5  # a cell counts when >= 50% of it is outside ROI zones
FLICKER_MAX_RESTARTS = 3
FLICKER_WINDOW_S = 60.0
FLICKER_PAUSE_S = 60.0
DEFAULT_FPS = 25.0

# BaseProcessor.warmup_reason while a guard-triggered warm-up runs.
WARMUP_REASON_EXPOSURE = 'exposure'

NO_JUMP = 'none'
JUMP = 'jump'                # restart warm-up and relearn the background
ABSORBED = 'absorbed'        # jump inside a guard warm-up: re-baseline only
SUSPENDED = 'suspended'      # jump while paused after repeated flicker


class FlickerLimit:
    """Counts the restarts of the exposure guard and of the light rule (light_switched) together."""

    def __init__(self):
        self.fps = DEFAULT_FPS
        self.reset()

    def reset(self):
        self._frame = 0
        self._restart_frames = deque()
        self._paused_until = -1

    def tick(self):
        self._frame += 1

    @property
    def suspended(self):
        return self._frame < self._paused_until

    def restart(self):
        """False: paused after repeated flicker, no restart now."""
        if self.suspended:
            return False
        window = FLICKER_WINDOW_S * self.fps
        while self._restart_frames and self._frame - self._restart_frames[0] >= window:
            self._restart_frames.popleft()
        self._restart_frames.append(self._frame)
        if len(self._restart_frames) >= FLICKER_MAX_RESTARTS:
            # This restart still happens; the pause starts with it.
            self._paused_until = self._frame + int(FLICKER_PAUSE_S * self.fps)
            self._restart_frames.clear()
        return True


class ExposureGuard:
    def __init__(self, settings=None):
        self.settings = dict(EXPOSURE_DEFAULTS)
        self.limit = FlickerLimit()
        self.reset()
        self.update_settings(settings or {})

    def reset(self):
        self._ema = None
        self._recent = deque(maxlen=JUMP_LOOKBACK_FRAMES)
        self.limit.reset()

    def forget_level(self):
        """Drop the brightness baseline but keep the flicker history."""
        self._ema = None
        self._recent.clear()

    def update_settings(self, settings):
        for key, default in EXPOSURE_DEFAULTS.items():
            self.settings[key] = settings.get(key, self.settings.get(key, default))
        fps = settings.get('_capture_fps')
        if fps:
            self.limit.fps = max(1.0, float(fps))
        if not self.enabled:
            self.forget_level()
            if not settings.get(LIGHT_KEY, PARAM_SPECS[LIGHT_KEY].default):
                self.limit.reset()               # nobody counts restarts

    @property
    def enabled(self):
        return bool(self.settings['exposure_guard_enabled'])

    @property
    def suspended(self):
        return self.limit.suspended

    @property
    def warmup_frames(self):
        """Guard warm-up length; None means "use the normal warm-up"."""
        frames = int(self.settings['exposure_warmup_frames'])
        return frames if frames > 0 else None

    def observe(self, cell_means, in_guard_warmup=False):
        """Feed one frame's per-cell mean brightness (NaN = excluded cell)."""
        if not self.enabled:
            return NO_JUMP
        self.limit.tick()
        means = np.asarray(cell_means, dtype=np.float64).ravel()
        if self._ema is None or self._ema.shape != means.shape:
            self._rebaseline(means)
            return NO_JUMP
        # Cells that just became valid (ROI edited) start from their value.
        self._ema = np.where(np.isnan(self._ema), means, self._ema)
        if not self._is_jump(means):
            rate = min(1.0, max(0.0, float(self.settings['exposure_ema_rate'])))
            valid = ~np.isnan(means)
            self._ema[valid] += rate * (means[valid] - self._ema[valid])
            self._recent.append(means)
            return NO_JUMP

        self._rebaseline(means)
        if in_guard_warmup:
            return ABSORBED
        return JUMP if self.limit.restart() else SUSPENDED

    def _is_jump(self, means):
        threshold = float(self.settings['exposure_jump_threshold_pct']) / 100.0
        lookback = self._recent[0]
        valid = ~(np.isnan(means) | np.isnan(lookback))
        if not valid.any():
            return False
        current = means[valid]
        ema = self._ema[valid]
        previous = lookback[valid]
        vs_ema = (current - ema) / np.maximum(ema, 1.0)
        vs_lookback = (current - previous) / np.maximum(previous, 1.0)
        up = (vs_ema > threshold) & (vs_lookback > threshold / 2.0)
        down = (vs_ema < -threshold) & (vs_lookback < -threshold / 2.0)
        needed = CELL_AGREEMENT * current.size
        return up.sum() >= needed or down.sum() >= needed

    def _rebaseline(self, means):
        self._ema = means.copy()
        self._recent.clear()
        self._recent.extend([means.copy()] * JUMP_LOOKBACK_FRAMES)


def cell_means(bgr_frame, roi_keep=None):
    """Mean gray level per GRID x GRID cell; NaN where ROI covers the cell.

    ``roi_keep`` is a uint8/float mask, 1 outside ignore zones, or None.
    """
    gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
    if roi_keep is None:
        # uint8 area averaging: means rounded to 1 gray level, ample for a
        # threshold of several percent and much cheaper than float.
        cells = cv2.resize(gray, (GRID, GRID), interpolation=cv2.INTER_AREA)
        return cells.astype(np.float64).ravel()
    gray = gray.astype(np.float32)
    keep = roi_keep.astype(np.float32)
    sums = cv2.resize(gray * keep, (GRID, GRID), interpolation=cv2.INTER_AREA)
    coverage = cv2.resize(keep, (GRID, GRID), interpolation=cv2.INTER_AREA)
    means = np.full(coverage.shape, np.nan, dtype=np.float64)
    usable = coverage >= MIN_CELL_COVERAGE
    means[usable] = sums[usable] / coverage[usable]
    return means.ravel()
