"""The camera changes its exposure: keep the picture the detector sees at one brightness (S13 T6).

One gain for the whole frame, the median of reference / current over a small gray copy, so a person or a car in the picture does
not change it. The reference follows the scene slowly: ``FOLLOW`` pulls it to the corrected picture (new objects, shadows),
``DRIFT`` to the real one, so daylight that changes over minutes is learned and the gain goes back to 1.

Only the detection frame is changed. What a gain cannot repair (a switch to infrared, lights on in a dark room) is left to
``exposure_guard``, which runs behind this.
"""

import cv2
import numpy as np

SIZE = (64, 48)
DARK, BRIGHT = 10, 240                # clipped pixels say nothing about the gain
MIN_USABLE = 0.3
LIMITS = (0.5, 2.0)
FOLLOW, DRIFT = 0.02, 0.002


class BrightnessCompensation:
    def __init__(self, enabled=True):
        self.enabled = bool(enabled)
        self.reset()

    def reset(self):
        """Another scene, or a change no gain repairs: the next frame is the new reference."""
        self._reference = None
        self.gain = 1.0

    def apply(self, frame, ignored=None):
        """``frame`` (BGR, uint8) at the reference brightness; ``ignored``: SIZE mask, non-zero inside ignore zones."""
        if not self.enabled:
            self.reset()                      # switched on later it must not go back to an old brightness
            return frame
        self.measure(frame, ignored)
        return frame if self.gain == 1.0 else cv2.convertScaleAbs(frame, alpha=self.gain)

    def measure(self, frame, ignored=None):
        """Only ``gain``, the frame stays as it is."""
        current = cv2.cvtColor(cv2.resize(frame, SIZE, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
        if self._reference is None:
            self._reference, self.gain = current, 1.0
            return
        reference = self._reference
        usable = (current >= DARK) & (current <= BRIGHT) & (reference >= DARK) & (reference <= BRIGHT)
        total = usable.size
        if ignored is not None:
            usable &= ignored == 0
            total = max(1, int(np.count_nonzero(ignored == 0)))
        self.gain = 1.0
        if np.count_nonzero(usable) >= MIN_USABLE * total:
            self.gain = float(np.clip(np.median(reference[usable] / current[usable]), *LIMITS))
        reference += FOLLOW * (current * self.gain - reference) + DRIFT * (current - reference)
