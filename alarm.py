"""Loud alarm on every OS (P1.11): our own WAV, played through the first backend that works.

Order: QSoundEffect (QtMultimedia) -> winsound with the WAV *file* (a file, not a system
alias, so the Windows sound scheme cannot silence it) -> paplay/aplay (Linux) or afplay
(macOS) in a loop on a background thread -> QApplication.beep() as the last resort.
Every backend choice and failure is logged (rate-limited); nothing is swallowed.

Volume: QSoundEffect scales itself; the other backends play a copy of the WAV scaled to
the volume (cached per volume step). The app can only lower the level: the ceiling is
the system / per-app volume in the OS mixer.
"""

import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

LOG = logging.getLogger(__name__)

ALARM_WAV = Path(__file__).resolve().parent / 'assets' / 'alarm.wav'
SAMPLE_RATE = 44100
PEAK_DBFS = -1.0

_LOG_INTERVAL_S = 30.0
_last_logged = {}
_last_logged_lock = threading.Lock()


def _log_rate_limited(key, level, message, *args):
    now = time.monotonic()
    with _last_logged_lock:
        if now - _last_logged.get(key, -_LOG_INTERVAL_S) < _LOG_INTERVAL_S:
            return
        _last_logged[key] = now
    LOG.log(level, message, *args)


# -- the sound ---------------------------------------------------------------------------------

def alarm_samples(rate=SAMPLE_RATE):
    """One loop of the alarm as float samples in [-1, 1], peak at PEAK_DBFS.

    Hi-lo two-tone (2.9 kHz / 1.9 kHz, 125 ms each, 4 cycles = 1.0 s) in the ear's most
    sensitive band (2-4 kHz), with odd harmonics (a rounded square wave) so it cuts
    through room noise. 4 ms fades at every tone edge: no clicks, and the loop starts and
    ends at zero, so it repeats seamlessly.
    """
    tone_s, fade_s = 0.125, 0.004
    n = int(round(tone_s * rate))
    t = np.arange(n) / rate
    fade = np.ones(n)
    ramp = int(round(fade_s * rate))
    fade[:ramp] = np.linspace(0.0, 1.0, ramp)
    fade[-ramp:] = np.linspace(1.0, 0.0, ramp)
    tones = []
    for frequency in (2900.0, 1900.0) * 4:
        phase = 2 * math.pi * frequency * t
        wave_ = np.sin(phase) + np.sin(3 * phase) / 3.0 + np.sin(5 * phase) / 5.0
        tones.append(wave_ * fade)
    samples = np.concatenate(tones)
    peak = 10 ** (PEAK_DBFS / 20.0)
    return samples / np.abs(samples).max() * peak


def write_wav(path, samples, rate=SAMPLE_RATE):
    """16-bit mono PCM; ``samples`` in [-1, 1] (never clipped: the peak is checked)."""
    pcm = np.round(np.asarray(samples) * 32767.0)
    if np.abs(pcm).max() > 32767:
        raise ValueError('alarm samples clip')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.astype('<i2').tobytes())


def read_wav(path):
    """(float samples in [-1, 1], rate) of a 16-bit mono WAV."""
    with wave.open(str(path), 'rb') as handle:
        if handle.getsampwidth() != 2 or handle.getnchannels() != 1:
            raise ValueError('expected 16-bit mono WAV: {}'.format(path))
        rate = handle.getframerate()
        data = handle.readframes(handle.getnframes())
    return np.frombuffer(data, '<i2').astype(np.float64) / 32767.0, rate


class BackendError(RuntimeError):
    """A backend cannot play: the next one is tried."""


_scaled_cache = {}
_scaled_lock = threading.Lock()


def scaled_wav(path, volume):
    """Path of ``path`` scaled to ``volume`` (0-1); the original itself at full volume."""
    volume = min(1.0, max(0.0, float(volume)))
    step = int(round(volume * 100))
    if step >= 100:
        return Path(path)
    key = (str(path), step)
    with _scaled_lock:
        cached = _scaled_cache.get(key)
        if cached is not None and cached.is_file():
            return cached            # never rewritten while this process may be playing it
        # per process: another instance may be playing its own copy right now
        target = Path(tempfile.gettempdir()) / 'cvvideochange_alarm_{}_{}.wav'.format(os.getpid(), step)
        partial = target.with_suffix('.tmp')
        try:
            samples, rate = read_wav(path)
            write_wav(partial, samples * (step / 100.0), rate)
            os.replace(partial, target)
        except (wave.Error, OSError, ValueError) as error:
            raise BackendError('cannot prepare the alarm at {} %: {}'.format(step, error)) from error
        _scaled_cache[key] = target
        return target


# -- backends ----------------------------------------------------------------------------------

def _status_name(status):
    return getattr(status, 'name', str(status))


class QtSoundBackend:
    """QSoundEffect; the load is asynchronous, so start() waits for Ready (or fails over)."""

    name = 'QSoundEffect'
    LOAD_TIMEOUT_MS = 500

    def __init__(self, factory=None, has_output=None):
        self._factory = factory                    # tests: a fake effect
        self._has_output = has_output
        self._unavailable = None                   # why QtMultimedia cannot be used (checked once)
        self._effect = None

    def _make_effect(self):
        if self._factory is not None:
            return self._factory()
        if self._unavailable is not None:
            raise BackendError(self._unavailable)
        try:
            from PySide6.QtMultimedia import QMediaDevices, QSoundEffect
        except ImportError as error:              # e.g. Qt6Multimedia.dll missing in the env
            self._unavailable = 'QtMultimedia is not available: {}'.format(error)
            raise BackendError(self._unavailable) from error
        if not QMediaDevices.audioOutputs():
            raise BackendError('Qt sees no audio output device')
        return QSoundEffect()

    def start(self, path, volume):
        from PySide6.QtCore import QCoreApplication, QEventLoop, QUrl
        effect = self._make_effect()
        effect.setSource(QUrl.fromLocalFile(str(path)))
        effect.setLoopCount(-2)                    # QSoundEffect::Infinite
        effect.setVolume(float(volume))
        deadline = time.monotonic() + self.LOAD_TIMEOUT_MS / 1000.0
        while _status_name(effect.status()) not in ('Ready', 'Error') and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        status = _status_name(effect.status())
        if status != 'Ready':
            raise BackendError('QSoundEffect could not load {} (status {})'.format(path, status))
        effect.play()
        self._effect = effect

    def stop(self):
        if self._effect is not None:
            self._effect.stop()
            self._effect = None


class WinsoundBackend:
    name = 'winsound'

    def __init__(self, module=None):
        if module is None:
            try:
                import winsound as module
            except ImportError:
                module = None
        self._winsound = module

    def start(self, path, volume):
        if self._winsound is None:
            raise BackendError('winsound exists only on Windows')
        flags = (self._winsound.SND_FILENAME | self._winsound.SND_ASYNC | self._winsound.SND_LOOP
                 | self._winsound.SND_NODEFAULT)
        try:
            self._winsound.PlaySound(str(scaled_wav(path, volume)), flags)
        except (RuntimeError, OSError) as error:
            raise BackendError('winsound could not play {}: {}'.format(path, error)) from error

    def stop(self):
        if self._winsound is not None:
            try:
                self._winsound.PlaySound(None, self._winsound.SND_PURGE)
            except RuntimeError as error:
                _log_rate_limited('winsound-stop', logging.WARNING, 'winsound could not stop: %s', error)


class _PlayerRun:
    """One playing loop: its own stop flag, process and lock (a restart never touches another run)."""

    def __init__(self, command, popen):
        self.command, self.popen = command, popen
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.process = None
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self.stopped.is_set():
            try:
                process = self.popen(self.command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as error:
                _log_rate_limited('player-start', logging.WARNING, 'Alarm player %s failed: %s',
                                  self.command[0], error)
                self.stopped.wait(1.0)
                continue
            with self.lock:
                self.process = process
                if self.stopped.is_set():              # stop() came while it was starting
                    _terminate(process)
                    return
            process.wait()
            if process.returncode not in (0, None) and not self.stopped.is_set():
                _log_rate_limited('player-exit', logging.WARNING, 'Alarm player %s exited with %s',
                                  self.command[0], process.returncode)
                self.stopped.wait(1.0)

    def stop(self):
        with self.lock:
            self.stopped.set()
            if self.process is not None:
                _terminate(self.process)
        self.thread.join(1.0)


def _terminate(process):
    if process.poll() is None:
        try:
            process.terminate()
        except OSError as error:
            _log_rate_limited('player-stop', logging.WARNING, 'Could not stop the alarm player: %s', error)


class CommandLoopBackend:
    """paplay / aplay (Linux) or afplay (macOS), repeated on a thread until stop()."""

    def __init__(self, platform=None, which=shutil.which, popen=subprocess.Popen):
        platform = platform or sys.platform
        self._candidates = ('afplay',) if platform == 'darwin' else (
            ('paplay', 'aplay') if platform.startswith('linux') else ())
        self._which, self._popen = which, popen
        self._run = None
        self.name = 'command'

    def start(self, path, volume):
        program = next((found for found in map(self._which, self._candidates) if found), None)
        if program is None:
            raise BackendError('no audio player found ({})'.format(', '.join(self._candidates) or 'not Linux/macOS'))
        self.name = Path(program).name
        self.stop()
        self._run = _PlayerRun([program, str(scaled_wav(path, volume))], self._popen)
        self._run.thread.start()

    def stop(self):
        run, self._run = self._run, None
        if run is not None:
            run.stop()


class BeepBackend:
    """The last resort: the platform beep, repeated by tick() (called from the UI timer)."""

    name = 'beep'

    def __init__(self, beep=None, interval_s=1.0):
        self._beep = beep
        self._interval_s = interval_s
        self._next = None

    def start(self, path, volume):
        if self._beep is None:
            raise BackendError('no beep function')
        self._beep()
        self._next = time.monotonic() + self._interval_s

    def tick(self):
        if self._next is not None and time.monotonic() >= self._next:
            self._beep()
            self._next = time.monotonic() + self._interval_s

    def stop(self):
        self._next = None


class AlarmPlayer:
    """Plays the alarm in a loop until stop(); start() restarts the pattern from the beginning."""

    def __init__(self, backends, wav_path=ALARM_WAV):
        self.backends = list(backends)
        self.wav_path = Path(wav_path)
        self.active = None              # the backend playing now
        self.last_backend = ''
        self._selected = 0              # survives stop() and volume changes

    @classmethod
    def default(cls, beep=None):
        return cls([QtSoundBackend(), WinsoundBackend(), CommandLoopBackend(), BeepBackend(beep)])

    def start(self, volume=1.0):
        """(Re)start the alarm; returns the backend name, or '' if none could play."""
        self.stop()
        for index in range(self._selected, len(self.backends)):
            backend = self.backends[index]
            try:
                backend.start(self.wav_path, volume)
            except BackendError as error:
                _log_rate_limited('backend-' + backend.name, logging.WARNING,
                                  'Alarm backend %s failed: %s', backend.name, error)
                continue
            self.active = backend
            self._selected = index
            if backend.name != self.last_backend:
                LOG.info('Alarm sound via %s (%s)', backend.name, self.wav_path)
            self.last_backend = backend.name
            return backend.name
        self._selected = 0              # no working choice left, allow recovery on the next alarm
        _log_rate_limited('backend-none', logging.ERROR, 'No alarm backend could play %s', self.wav_path)
        return ''

    def stop(self):
        if self.active is not None:
            self.active.stop()
            self.active = None

    def tick(self):
        if self.active is not None and hasattr(self.active, 'tick'):
            self.active.tick()

