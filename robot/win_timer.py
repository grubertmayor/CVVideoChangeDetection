"""Windows: 1 ms system timer resolution while teleop runs (S6.10.8).

Python 3.12's time.sleep already uses a high-resolution timer, but a thread waiting for the GIL (and Event /
Condition waits) wakes on the system timer, 15.6 ms by default. With other Python threads busy (the link, the
record, the status block) the send loop woke late and skipped slots: robot1 2026-12-12 sent 21-22 Hz instead
of 25. timeBeginPeriod(1) for the time teleop runs, timeEndPeriod(1) at close (also on errors).

Measured (10 s, the e2e Rig, a pure-Python load thread in the process): 15.6 Hz, interval p95 108 ms, 93 slots
skipped -> 24.2 Hz, p95 58 ms, 7 skipped; with no load p95 45.4 -> 43.0 ms (docs/robot_params.md).
Elsewhere (not Windows, winmm missing) it does nothing.
"""
import logging
import sys
import threading

log = logging.getLogger(__name__)
PERIOD_MS = 1

_lock = threading.Lock()
_users = 0
_winmm = None


def _dll():
    global _winmm
    if _winmm is None:
        import ctypes
        _winmm = ctypes.WinDLL('winmm')
    return _winmm


def acquire():
    """Ask for the 1 ms timer (counted: the last release ends it). True when it is in effect."""
    global _users
    if sys.platform != 'win32':
        return False
    with _lock:
        if _users == 0:
            try:
                result = _dll().timeBeginPeriod(PERIOD_MS)
            except (OSError, AttributeError) as exc:
                log.warning('timeBeginPeriod(%d) unavailable: %s (send rate may be lower)', PERIOD_MS, exc)
                return False
            if result != 0:
                log.warning('timeBeginPeriod(%d) refused: %d (send rate may be lower)', PERIOD_MS, result)
                return False
        _users += 1
        return True


def release():
    """Undo one acquire() that returned True."""
    global _users
    if sys.platform != 'win32':
        return
    with _lock:
        if _users == 0:
            return
        _users -= 1
        if _users == 0:
            try:
                _dll().timeEndPeriod(PERIOD_MS)
            except (OSError, AttributeError) as exc:
                log.warning('timeEndPeriod(%d) failed: %s', PERIOD_MS, exc)
