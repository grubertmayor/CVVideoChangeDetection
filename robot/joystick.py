"""Joystick input (the RadioMaster TX12 in "USB Joystick (HID)" mode, or any game controller), Qt-free.

    poller = JoystickPoller(SdlJoystickSource, JoystickSettings())
    poller.subscribe('connected', lambda info: ...)          # DeviceInfo
    poller.subscribe('disconnected', lambda info, reason: ...)
    poller.subscribe('state', lambda state: ...)              # every successful read (poll thread)
    poller.start()
    poller.state()                                           # the last JoystickState (raw axes -1..1), or None
    poller.close()

JoystickSource is the backend interface: devices() (name, GUID, axis / button / hat counts), open(match)
by GUID or name ('' = the first), read() the raw state (None = no data), poll_events() device added /
removed, close(). SdlJoystickSource uses SDL2 through pysdl2: only the joystick subsystem (no window, no
video), with SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS=1 set before SDL_Init, so input keeps coming while
another window (later the Qt window) has the focus. FakeJoystickSource is scripted, for tests.

JoystickPoller makes every source call on its own thread (SDL wants init and polling on one thread)
at joystick_poll_hz. Disconnected: the device was removed (at once), or no successful read for
joystick_disconnect_s. While disconnected it looks for the chosen device every joystick_rescan_s and
reopens it when it comes back. No Qt, no robot link here.
"""
import collections
import ctypes
import dataclasses
import logging
import threading
import time

from robot.settings import JoystickSettings

log = logging.getLogger(__name__)
AXIS_MAX = 32767.0                # SDL axis range -32768..32767
EVENTS = ('connected', 'disconnected', 'state')


@dataclasses.dataclass(frozen=True)
class DeviceInfo:
    name: str
    guid: str                     # 32 hex digits (SDL joystick GUID)
    axes: int
    buttons: int
    hats: int
    index: int = None             # the backend's device index when listed


@dataclasses.dataclass(frozen=True)
class JoystickState:
    axes: tuple                   # -1..1
    buttons: tuple                # bool
    hats: tuple                   # SDL hat bits: 1 up, 2 right, 4 down, 8 left
    t: float                      # time.perf_counter() of the read


def match_device(devices, match):
    """The device for a joystick_device setting: '' = the first; a GUID; else a name containing it."""
    match = (match or '').strip().lower()
    if not match:
        return devices[0] if devices else None
    for device in devices:
        if device.guid.lower() == match:
            return device
    return next((d for d in devices if match in d.name.lower()), None)


class _RateLimitedLog:
    """Logs the 1st, 10th, 100th and every 1000th occurrence of each kind of error."""

    def __init__(self):
        self.counts = collections.Counter()

    def __call__(self, kind, text, *args):
        self.counts[kind] += 1
        n = self.counts[kind]
        if n in (1, 10, 100) or n % 1000 == 0:
            log.warning('joystick: ' + text + ' (%d so far)', *args, n)


class JoystickSource:
    """The backend interface. Every call is made from the poller's one thread."""

    def devices(self):
        raise NotImplementedError

    def open(self, match):
        """Open the matching device (closing the one open before); its DeviceInfo, or None."""
        raise NotImplementedError

    def read(self):
        """The open device's JoystickState, or None (nothing open, removed, or no data)."""
        raise NotImplementedError

    def poll_events(self):
        """[('added', guid or None) | ('removed', guid or None)] since the last call."""
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class SdlJoystickSource(JoystickSource):
    """SDL2 joystick input through pysdl2 (pysdl2-dll ships SDL2.dll)."""

    def __init__(self):
        import sdl2
        self.sdl = sdl2
        # before SDL_Init: keep delivering input while another window has the focus
        sdl2.SDL_SetHint(sdl2.SDL_HINT_JOYSTICK_ALLOW_BACKGROUND_EVENTS, b'1')
        if sdl2.SDL_Init(sdl2.SDL_INIT_JOYSTICK) != 0:
            raise RuntimeError('SDL_Init(JOYSTICK) failed: {}'.format(sdl2.SDL_GetError().decode(errors='replace')))
        self._joystick = None
        self._info = None
        self._instance = None
        self._event = sdl2.SDL_Event()

    def _guid(self, guid):
        buf = ctypes.create_string_buffer(33)
        self.sdl.SDL_JoystickGetGUIDString(guid, buf, 33)
        return buf.value.decode('ascii')

    def devices(self):
        sdl, found = self.sdl, []
        for index in range(sdl.SDL_NumJoysticks()):
            handle = sdl.SDL_JoystickOpen(index)          # refcounted: also fine for the one we hold
            if not handle:
                continue
            try:
                name = (sdl.SDL_JoystickName(handle) or b'').decode('utf-8', 'replace')
                found.append(DeviceInfo(name, self._guid(sdl.SDL_JoystickGetGUID(handle)),
                                        sdl.SDL_JoystickNumAxes(handle), sdl.SDL_JoystickNumButtons(handle),
                                        sdl.SDL_JoystickNumHats(handle), index))
            finally:
                sdl.SDL_JoystickClose(handle)
        return found

    def open(self, match):
        self._close_device()
        info = match_device(self.devices(), match)
        if info is None:
            return None
        handle = self.sdl.SDL_JoystickOpen(info.index)
        if not handle:
            raise RuntimeError('SDL_JoystickOpen({}) failed: {}'.format(
                info.name, self.sdl.SDL_GetError().decode(errors='replace')))
        self._joystick, self._info = handle, info
        self._instance = self.sdl.SDL_JoystickInstanceID(handle)
        return info

    def read(self):
        sdl, handle = self.sdl, self._joystick
        if handle is None or not sdl.SDL_JoystickGetAttached(handle):
            return None
        sdl.SDL_JoystickUpdate()
        axes = tuple(max(-1.0, sdl.SDL_JoystickGetAxis(handle, i) / AXIS_MAX) for i in range(self._info.axes))
        buttons = tuple(bool(sdl.SDL_JoystickGetButton(handle, i)) for i in range(self._info.buttons))
        hats = tuple(int(sdl.SDL_JoystickGetHat(handle, i)) for i in range(self._info.hats))
        return JoystickState(axes, buttons, hats, time.perf_counter())

    def poll_events(self):
        sdl, events = self.sdl, []
        while sdl.SDL_PollEvent(ctypes.byref(self._event)):
            kind = self._event.type
            if kind == sdl.SDL_JOYDEVICEADDED:
                events.append(('added', None))
            elif kind == sdl.SDL_JOYDEVICEREMOVED:
                ours = self._info is not None and self._event.jdevice.which == self._instance
                events.append(('removed', self._info.guid if ours else None))
        return events

    def _close_device(self):
        if self._joystick is not None:
            self.sdl.SDL_JoystickClose(self._joystick)
        self._joystick = self._info = self._instance = None

    def close(self):
        self._close_device()
        self.sdl.SDL_QuitSubSystem(self.sdl.SDL_INIT_JOYSTICK)


class FakeJoystickSource(JoystickSource):
    """A scripted backend for tests: plug() / unplug() devices, set_axis() / set_button() / set_hat();
    fail_reads = True makes read() return None (a stalled device), raise_on_read an exception."""

    def __init__(self):
        self._lock = threading.Lock()
        self._devices = {}                # guid -> [DeviceInfo, axes list, buttons list, hats list]
        self._events = []
        self._open = None
        self.fail_reads = False
        self.raise_on_read = None
        self.reads = 0
        self.thread_ids = set()

    def plug(self, name, guid, axes=8, buttons=24, hats=0):
        with self._lock:
            self._devices[guid] = [DeviceInfo(name, guid, axes, buttons, hats, len(self._devices)),
                                   [0.0] * axes, [False] * buttons, [0] * hats]
            self._events.append(('added', guid))

    def unplug(self, guid):
        with self._lock:
            self._devices.pop(guid, None)
            self._events.append(('removed', guid))

    def set_axis(self, guid, index, value):
        with self._lock:
            self._devices[guid][1][index] = float(value)

    def set_button(self, guid, index, pressed):
        with self._lock:
            self._devices[guid][2][index] = bool(pressed)

    def set_hat(self, guid, index, bits):
        with self._lock:
            self._devices[guid][3][index] = int(bits)

    def devices(self):
        with self._lock:
            self.thread_ids.add(threading.get_ident())
            return [d[0] for d in self._devices.values()]

    def open(self, match):
        info = match_device(self.devices(), match)
        with self._lock:
            self._open = info.guid if info else None
        return info

    def read(self):
        with self._lock:
            self.thread_ids.add(threading.get_ident())
            self.reads += 1
            if self.raise_on_read is not None:
                raise self.raise_on_read
            device = self._devices.get(self._open)
            if device is None or self.fail_reads:
                return None
            return JoystickState(tuple(device[1]), tuple(device[2]), tuple(device[3]), time.perf_counter())

    def poll_events(self):
        with self._lock:
            self.thread_ids.add(threading.get_ident())
            events, self._events = self._events, []
            return events

    def close(self):
        with self._lock:
            self._open = None


class FileJoystickSource(FakeJoystickSource):
    """S10 U10: the scripted remote of another process (the window's robot process in an end-to-end test): a JSON
    file {"device": {"name", "guid", "axes", "buttons", "hats"}, "axes": {"4": 1.0}, "buttons": {"0": true}} read
    again whenever it changes. Used only when FRAMEGUARD_TEST_JOYSTICK_FILE names it (robot.teleop_process)."""

    def __init__(self, path):
        super().__init__()
        self.path = path
        self._stamp = None
        self._guid = None
        self._load()

    def _load(self):
        import json
        try:                                       # read each time: two writes within one mtime tick both count
            with open(self.path, encoding='utf-8') as f:
                text = f.read()
            if text == self._stamp:
                return
            data = json.loads(text)
        except (OSError, ValueError) as error:     # being replaced / half-written: the next read takes it
            log.debug('test joystick file not read: %s', error)
            return
        self._stamp = text
        try:
            if self._guid is None:
                device = data['device']
                self.plug(device['name'], device['guid'], device.get('axes', 8), device.get('buttons', 24),
                          device.get('hats', 0))
                self._guid = device['guid']
            for index, value in data.get('axes', {}).items():
                self.set_axis(self._guid, int(index), value)
            for index, value in data.get('buttons', {}).items():
                self.set_button(self._guid, int(index), value)
        except (KeyError, IndexError, TypeError, ValueError) as error:     # a wrong file: no remote, said once
            log.warning('test joystick file %s: %s', self.path, error)

    def read(self):
        self._load()
        return super().read()


class JoystickPoller:
    """Polls one JoystickSource on its own thread; see the module docstring."""

    def __init__(self, source_factory, settings=None):
        self.settings = (settings or JoystickSettings()).validate()
        self._factory = source_factory
        self._lock = threading.Lock()
        self._listeners = {name: [] for name in EVENTS}
        self._errors = _RateLimitedLog()
        self._stop = threading.Event()
        self._thread = None
        self._state = None
        self._info = None                 # the open device
        self._connected = False
        self._last_ok = None

    def subscribe(self, event, fn):
        if event not in self._listeners:
            raise ValueError('unknown event {!r}; one of {}'.format(event, ', '.join(EVENTS)))
        self._listeners[event].append(fn)

        def unsubscribe():
            if fn in self._listeners[event]:
                self._listeners[event].remove(fn)
        return unsubscribe

    @property
    def connected(self):
        with self._lock:
            return self._connected

    @property
    def device(self):
        with self._lock:
            return self._info

    def state(self):
        with self._lock:
            return self._state

    def start(self):
        self._thread = threading.Thread(target=self._run, name='joystick-poll', daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                log.warning('joystick: the poll thread did not stop within 2 s')

    # -- the poll thread ---------------------------------------------------------------------------
    def _emit(self, event, *args):
        for fn in list(self._listeners[event]):
            try:
                fn(*args)
            except Exception as exc:          # a consumer's bug must not stop polling
                self._errors('listener', 'listener for %s raised %r', event, exc)

    def _run(self):
        source = None
        period = 1.0 / self.settings.joystick_poll_hz
        next_scan = 0.0
        next_poll = time.perf_counter()
        try:
            while not self._stop.is_set():
                started = time.perf_counter()
                if source is None:
                    try:
                        source = self._factory()
                    except Exception as exc:
                        self._errors('init', 'cannot start the joystick backend: %s', exc)
                        self._stop.wait(self.settings.joystick_rescan_s)
                        continue
                if self._info is None:
                    if started >= next_scan:
                        next_scan = started + self.settings.joystick_rescan_s
                        self._try_open(source, started)
                else:
                    self._poll(source, started)
                next_poll = max(next_poll + period, time.perf_counter() - period)     # no catch-up burst
                self._sleep_until(next_poll)
        finally:
            if source is not None:
                try:
                    source.close()
                except Exception as exc:
                    self._errors('close', 'closing the backend failed: %s', exc)

    def _sleep_until(self, deadline):
        """time.sleep (a high-resolution timer on Windows; Event.wait rounds to ~16 ms there), in short
        slices so close() is quick."""
        while not self._stop.is_set():
            left = deadline - time.perf_counter()
            if left <= 0:
                return
            time.sleep(min(left, 0.05))

    def _try_open(self, source, now):
        try:
            source.poll_events()                      # drop the add / remove backlog
            info = source.open(self.settings.joystick_device)
        except Exception as exc:
            self._errors('open', 'cannot open a joystick: %s', exc)
            return
        if info is None:
            return
        with self._lock:
            self._info, self._last_ok, self._connected = info, now, True
        log.info('joystick: connected %s (%s), %d axes, %d buttons, %d hats', info.name, info.guid, info.axes,
                 info.buttons, info.hats)
        self._emit('connected', info)

    def _poll(self, source, now):
        info = self._info
        try:
            removed = any(kind == 'removed' and guid == info.guid for kind, guid in source.poll_events())
            state = None if removed else source.read()
        except Exception as exc:
            self._errors('read', 'reading %s failed: %s', info.name, exc)
            removed, state = False, None
        if removed:
            self._disconnect(info, 'removed', forget=True)
            return
        if state is not None:
            with self._lock:
                self._state, self._last_ok = state, now
                came_back = not self._connected
                self._connected = True
            if came_back:
                log.info('joystick: %s sends data again', info.name)
                self._emit('connected', info)
            self._emit('state', state)
        elif self._connected and now - self._last_ok >= self.settings.joystick_disconnect_s:
            self._disconnect(info, 'no data for {:g} s'.format(self.settings.joystick_disconnect_s), forget=False)

    def _disconnect(self, info, reason, forget):
        with self._lock:
            was = self._connected
            self._connected = False
            if forget:
                self._info = None             # look for it again (a re-plugged device gets a new index)
        if was:
            log.warning('joystick: %s disconnected: %s', info.name, reason)
            self._emit('disconnected', info, reason)
