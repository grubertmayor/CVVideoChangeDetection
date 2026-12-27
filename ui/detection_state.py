"""S16 B1: what the window shows for the detector: off, warming up or on. It follows the worker's frames; after a click
the wanted state is shown and frames that still carry the old one are ignored, until the worker confirms or CONFIRM_S
is over (then its real state is shown). Qt-free.

    shown = DetectionState()
    shown.ask(False)                 # the click
    shown.seen('on')                 # None: a frame that was already on its way
    shown.seen('off')                # 'off': confirmed
"""
import time

OFF, WARMING, ON = 'off', 'warming', 'on'
CONFIRM_S = 2.0


class DetectionState:
    def __init__(self):
        self.shown = OFF
        self._until = None               # a click waits for the worker until then

    def reset(self):
        self.shown, self._until = OFF, None

    def ask(self, on):
        self.shown = ON if on else OFF
        self._until = time.monotonic() + CONFIRM_S

    def seen(self, state):
        """A frame's state; returns what to show, or None for a frame to ignore."""
        if self._until is not None:
            if (state != OFF) != (self.shown != OFF) and time.monotonic() < self._until:
                return None
            self._until = None
        self.shown = state
        return state
