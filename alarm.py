"""Loud alarm on every OS (P1.11): our own WAV, played through the first backend that works.

Order: QSoundEffect (QtMultimedia) -> winsound with the WAV *file* (a file, not a system
alias, so the Windows sound scheme cannot silence it) -> paplay/aplay (Linux) or afplay
(macOS) in a loop on a background thread -> QApplication.beep() as the last resort.
Every backend choice and failure is logged (rate-limited); nothing is swallowed.
The sound is loaded once, at program start (S13 A1); no alarm waits for a load or for the sound device.

Volume: QSoundEffect scales itself; the other backends play a copy of the WAV scaled to
the volume (cached per volume step). The app can only lower the level: the ceiling is
the system / per-app volume in the OS mixer.
"""

import logging
import math
import os
import queue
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


class BackendLoading(BackendError):
    """Not ready yet (loading, the device changed): the next backend sounds now, this one is tried on the next alarm."""


class QtSoundBackend:
    """QSoundEffect, loaded once by prepare() at program start; an alarm only sets the volume and restarts it.

    prepare() and start() never wait: QtMultimedia is imported on a thread, the WAV is loaded by Qt in the background,
    poll() (the UI timer, through AlarmPlayer.tick) picks the results up. While it loads, or after a failed load or a
    change of the output device (a reload in the background), start() raises BackendLoading.
    """

    name = 'QSoundEffect'

    def __init__(self, factory=None):
        self._factory = factory                    # tests: a fake effect
        self._unavailable = None                   # why QtMultimedia cannot be used (checked once)
        self._path = None
        self._volume = 1.0
        self._effect = None                        # the loaded (or loading) effect, kept between alarms
        self._import = None                        # the thread importing QtMultimedia
        self._devices = None                       # QMediaDevices: tells when the outputs change
        self._playing = False
        self._resume = False                       # sounding when the device changed: go on once reloaded

    def prepare(self, path):
        """Start loading; returns at once."""
        self._path = path
        if self._unavailable is not None or self._effect is not None or self._import is not None:
            return
        if self._factory is not None:
            self._load()
            return
        self._import = threading.Thread(target=self._import_qt, name='alarm-qtmultimedia', daemon=True)
        self._import.start()

    def _import_qt(self):
        try:
            import PySide6.QtMultimedia  # noqa: F401  (a slow DLL load, ~0.2 s: off the UI thread)
        except ImportError as error:              # e.g. Qt6Multimedia.dll missing in the env
            self._unavailable = 'QtMultimedia is not available: {}'.format(error)

    def _make_effect(self):
        if self._factory is not None:
            return self._factory()
        if self._unavailable is not None:
            raise BackendError(self._unavailable)
        from PySide6.QtMultimedia import QMediaDevices, QSoundEffect
        if self._devices is None:
            self._devices = QMediaDevices()
            self._devices.audioOutputsChanged.connect(self.device_changed)
        if not QMediaDevices.audioOutputs():
            raise BackendLoading('Qt sees no audio output device')     # until audioOutputsChanged
        return QSoundEffect()

    def _load(self):
        from PySide6.QtCore import QUrl
        self._effect = None
        effect = self._make_effect()
        effect.setLoopCount(-2)                    # QSoundEffect::Infinite
        effect.setSource(QUrl.fromLocalFile(str(self._path)))
        self._effect = effect

    def device_changed(self):
        """Another output device: load again in the background; a sounding alarm goes on there."""
        if self._path is None:
            return
        self._resume = self._resume or self._playing
        self._drop()
        self._reload()

    def _reload(self):
        try:
            self._load()
        except BackendError as error:
            _log_rate_limited('qt-reload', logging.WARNING, 'QSoundEffect not reloaded: %s', error)

    def _drop(self):
        effect, self._effect, self._playing = self._effect, None, False
        if effect is not None:
            effect.stop()

    def poll(self):
        """From the UI timer: the import finished -> load; reloaded while sounding -> play on."""
        if self._import is not None and not self._import.is_alive():
            self._import = None
            if self._unavailable is None and self._effect is None:
                self._reload()
        if self._resume and self._effect is not None and _status_name(self._effect.status()) == 'Ready':
            self._resume = False
            self._play(self._effect)

    def _play(self, effect):
        effect.stop()
        effect.setVolume(self._volume)
        effect.play()
        self._playing = True

    def start(self, path, volume):
        if self._unavailable is not None:
            raise BackendError(self._unavailable)
        self._volume = float(volume)
        self._resume = False
        if self._effect is None:
            self.prepare(path)
            if self._effect is None:
                raise BackendLoading('QtMultimedia is still loading')
        status = _status_name(self._effect.status())
        if status == 'Error':
            self._drop()
            self._reload()                         # the next alarm finds it loaded
        if status != 'Ready':
            raise BackendLoading('QSoundEffect has not loaded {} (status {})'.format(path, status))
        self._play(self._effect)

    @property
    def interrupted(self):
        """Was sounding when the output device changed and has not loaded again: another backend sounds meanwhile."""
        return self._resume

    @property
    def sounding(self):
        return self._playing

    def stop(self):
        self._playing = self._resume = False
        if self._effect is not None:
            self._effect.stop()                    # stays loaded


class _SoundThread:
    """Runs a backend's blocking system calls in order, off the UI thread."""

    def __init__(self, name):
        self._name = name
        self._calls = queue.Queue()
        self._thread = None

    def submit(self, call):
        self._calls.put(call)
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()

    def _run(self):
        while True:
            call = self._calls.get()
            try:
                call()
            finally:
                self._calls.task_done()

    def flush(self):
        """Wait until everything submitted has run (tests)."""
        self._calls.join()


class WinsoundBackend:
    """winsound on its own thread: PlaySound(None) alone blocks 15-28 ms, scaling the WAV ~8 ms. A failure there
    shows in ``error``; AlarmPlayer.tick() then goes on to the next backend."""

    name = 'winsound'
    restarts_in_place = True                       # PlaySound replaces the sound that plays: no stop needed before

    def __init__(self, module=None):
        if module is None:
            try:
                import winsound as module
            except ImportError:
                module = None
        self._winsound = module
        self.thread = _SoundThread('alarm-winsound')
        self.error = None

    def start(self, path, volume):
        if self._winsound is None:
            raise BackendError('winsound exists only on Windows')
        self.error = None
        self.thread.submit(lambda: self._play(path, volume))

    def _play(self, path, volume):
        flags = (self._winsound.SND_FILENAME | self._winsound.SND_ASYNC | self._winsound.SND_LOOP
                 | self._winsound.SND_NODEFAULT)
        try:
            self._winsound.PlaySound(str(scaled_wav(path, volume)), flags)
        except (RuntimeError, OSError) as error:          # BackendError (the scaled copy) is a RuntimeError
            self.error = 'winsound could not play {}: {}'.format(path, error)

    def stop(self):
        if self._winsound is not None:
            self.thread.submit(self._purge)

    def _purge(self):
        try:
            self._winsound.PlaySound(None, self._winsound.SND_PURGE)
        except RuntimeError as error:
            _log_rate_limited('winsound-stop', logging.WARNING, 'winsound could not stop: %s', error)


class _PlayerRun:
    """One playing loop: its own stop flag, process and lock (a restart never touches another run)."""

    def __init__(self, program, path, volume, popen):
        self.program, self.path, self.volume, self.popen = program, path, volume, popen
        self.error = None
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.process = None
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        try:
            command = [self.program, str(scaled_wav(self.path, self.volume))]      # off the UI thread too
        except BackendError as error:
            self.error = str(error)
            return
        while not self.stopped.is_set():
            try:
                process = self.popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as error:
                _log_rate_limited('player-start', logging.WARNING, 'Alarm player %s failed: %s',
                                  self.program, error)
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
                                  self.program, process.returncode)
                self.stopped.wait(1.0)

    def stop(self):
        with self.lock:
            self.stopped.set()
            if self.process is not None:
                _terminate(self.process)          # the loop ends by itself: nobody waits for it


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
        self._run = _PlayerRun(program, path, volume, self._popen)
        self._run.thread.start()

    @property
    def error(self):
        return self._run.error if self._run is not None else None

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


class SilentBackend:
    """No sound at all: the tests (FRAMEGUARD_SILENT_ALARM=1) never play the real alarm."""

    name = 'silent'

    def start(self, path, volume):
        pass

    def stop(self):
        pass


class AlarmPlayer:
    """Plays the alarm in a loop until stop(); start() restarts the pattern from the beginning. No call waits for a
    load or for the sound device: prepare() once at program start, tick() from the UI timer."""

    def __init__(self, backends, wav_path=ALARM_WAV):
        self.backends = list(backends)
        self.wav_path = Path(wav_path)
        self.active = None              # the backend playing now
        self.last_backend = ''
        self._selected = 0              # survives stop() and volume changes
        self._volume = 1.0
        self._returning = None          # a backend that reloads after a device change; another one sounds meanwhile

    @classmethod
    def default(cls, beep=None, silent=None):
        if silent is None:
            silent = os.environ.get('FRAMEGUARD_SILENT_ALARM', '') == '1'
        if silent:
            return cls([SilentBackend()])
        return cls([QtSoundBackend(), WinsoundBackend(), CommandLoopBackend(), BeepBackend(beep)])

    def prepare(self):
        """Load the sound in the background; returns at once."""
        for backend in self.backends:
            load = getattr(backend, 'prepare', None)
            if load is not None:
                try:
                    load(self.wav_path)
                except BackendError as error:
                    _log_rate_limited('prepare-' + backend.name, logging.WARNING,
                                      'Alarm backend %s not prepared: %s', backend.name, error)

    def start(self, volume=1.0):
        """(Re)start the alarm; returns the backend name, or '' if none could play."""
        self._volume = volume
        self._drop_returning()
        playing, self.active = self.active, None
        if playing is not None and not (playing is self.backends[self._selected]
                                        and getattr(playing, 'restarts_in_place', False)):
            playing.stop()
        return self._start_from(self._selected, volume)

    def _start_from(self, first, volume):
        loading = None                  # the first backend that is only loading: tried again on the next alarm
        for index in range(first, len(self.backends)):
            backend = self.backends[index]
            try:
                backend.start(self.wav_path, volume)
            except BackendError as error:
                if isinstance(error, BackendLoading) and loading is None:
                    loading = index
                _log_rate_limited('backend-' + backend.name, logging.WARNING,
                                  'Alarm backend %s failed: %s', backend.name, error)
                continue
            self.active = backend
            self._selected = index if loading is None else loading
            if backend.name != self.last_backend:
                LOG.info('Alarm sound via %s (%s)', backend.name, self.wav_path)
            self.last_backend = backend.name
            return backend.name
        self._selected = 0              # no working choice left, allow recovery on the next alarm
        _log_rate_limited('backend-none', logging.ERROR, 'No alarm backend could play %s', self.wav_path)
        return ''

    def _drop_returning(self):
        if self._returning is not None:
            self._returning.stop()
            self._returning = None

    def stop(self):
        self._drop_returning()
        if self.active is not None:
            self.active.stop()
            self.active = None

    def _start_after(self, backend):
        """The next backend sounds in place of ``backend``; an earlier choice that only waits is not forgotten."""
        index, selected = self.backends.index(backend), self._selected
        self._start_from(index + 1, self._volume)
        if selected < index:
            self._selected = selected

    def tick(self):
        for backend in self.backends:
            poll = getattr(backend, 'poll', None)
            if poll is not None:
                poll()
        if getattr(self.active, 'interrupted', False):
            self._returning, self.active = self.active, None
            selected = self._selected
            self._start_after(self._returning)
            self._selected = selected
        elif self._returning is not None and self._returning.sounding:      # loaded on the new device: it goes on
            if self.active is not None:
                self.active.stop()
            self.active, self._returning = self._returning, None
        failed = getattr(self.active, 'error', None)
        if failed:                      # it failed on its own thread: the next backend sounds instead
            backend, self.active = self.active, None
            _log_rate_limited('backend-' + backend.name, logging.WARNING, 'Alarm backend %s failed: %s',
                              backend.name, failed)
            self._start_after(backend)
        if self.active is not None and hasattr(self.active, 'tick'):
            self.active.tick()
