"""Raw joystick input -> a clean, safe ControlInput snapshot (Qt-free; nothing is sent to the robot here).

    store = MappingStore(folder)                  # joystick_<GUID>.json per device
    mapper = ControlMapper(JoystickSettings(), store)
    mapper.attach(poller)                         # robot.joystick.JoystickPoller
    c = mapper.snapshot()                         # ControlInput, thread-safe
    mapper.take_requests()                        # [('arm' | 'disarm', t)] switch edges since the last call
    mapper.reset_estop()                          # stage 4: clear a latched estop once it is released

Mapping (DeviceMapping, per device GUID): each function has a Source: `axis N`, `button N`, `hat N dir`,
or `axis N as switch` (2 or 3 positions, thresholds). Analog functions (throttle, steering): invert,
per-axis calibration (min, center, max), dead zone, expo, output scale (None = the JoystickSettings
default). Switch functions (arm, deadman, estop, aux): which positions mean ON; the mode switch: position ->
robot mode name (stage 4).

Safety semantics:
- Disconnected (device removed, or no read for joystick_disconnect_s; also judged by the snapshot's own
  age): connected False, throttle / steering 0, deadman False (mapped or not).
- Arm needs a fresh edge: arm / disarm requests come only on switch edges; a switch already ON when the
  device appears (start, reconnect) gives no arm request until it was seen OFF (arm_switch_needs_reset).
  ON -> OFF always gives a disarm request (the robot may still be armed from before a reconnect).
- Dead-man off by default (deadman_required False: the TX12 gimbals self-centre). With deadman_required,
  a released (or unmapped) dead-man forces throttle 0; steering stays.
- Throttle passes through 0: after connect, after an estop reset and after the dead-man is pressed again,
  throttle stays 0 until the stick was inside the dead zone once.
- Estop latches: on while pressed and afterwards, until released and reset_estop() (stage 4).
"""
import dataclasses
import json
import logging
import os
import threading
import time

from robot.settings import JoystickSettings

log = logging.getLogger(__name__)
MAPPING_VERSION = 1
KINDS = ('axis', 'button', 'hat', 'axis_switch')
HAT_BITS = {'up': 1, 'right': 2, 'down': 4, 'left': 8}
DEFAULT_THRESHOLDS = {2: [0.0], 3: [-0.5, 0.5]}
ANALOG = ('throttle', 'steering')
SWITCHES = ('arm', 'deadman', 'estop')
HOLD_CONNECT = 'чекаю газ 0 після підключення'
HOLD_ESTOP = 'чекаю газ 0 після аварійної зупинки'
HOLD_DEADMAN = 'чекаю газ 0 після dead-man'
BLOCK_DEADMAN = 'dead-man відпущено'
BLOCK_DEADMAN_UNMAPPED = 'dead-man не призначено'
BLOCK_UNMAPPED = 'пульт не налаштовано'
BLOCK_DISCONNECTED = 'пульт відключено'
BLOCK_ESTOP = 'аварійна зупинка'


@dataclasses.dataclass
class Source:
    kind: str                         # axis | button | hat | axis_switch
    index: int
    direction: str = None             # hat: up / right / down / left
    positions: int = None             # axis_switch: 2 or 3
    thresholds: list = None           # axis_switch: the cut points between positions (sorted); None = default

    def validate(self):
        if self.kind not in KINDS:
            raise ValueError('source kind must be one of {}, got {!r}'.format(', '.join(KINDS), self.kind))
        if not isinstance(self.index, int) or self.index < 0:
            raise ValueError('source index must be an int >= 0, got {!r}'.format(self.index))
        if self.kind == 'hat' and self.direction not in HAT_BITS:
            raise ValueError('hat direction must be one of {}, got {!r}'.format(', '.join(HAT_BITS), self.direction))
        if self.kind == 'axis_switch':
            if self.positions not in (2, 3):
                raise ValueError('axis_switch positions must be 2 or 3, got {!r}'.format(self.positions))
            cuts = self.cuts()
            if len(cuts) != self.positions - 1 or cuts != sorted(cuts):
                raise ValueError('axis_switch needs {} sorted thresholds, got {!r}'.format(self.positions - 1, cuts))
        return self

    def cuts(self):
        return list(self.thresholds) if self.thresholds else list(DEFAULT_THRESHOLDS.get(self.positions or 2, [0.0]))

    def value(self, state):
        """The raw analog value (-1..1; a button / hat as 0 or 1), None when the device has no such control."""
        if self.kind in ('axis', 'axis_switch'):
            return state.axes[self.index] if self.index < len(state.axes) else None
        position = self.position(state)
        return None if position is None else float(position)

    def position(self, state):
        """The switch position: button / hat 0 or 1, axis_switch 0..positions-1 (a plain axis: 2 positions)."""
        if self.kind == 'button':
            return int(bool(state.buttons[self.index])) if self.index < len(state.buttons) else None
        if self.kind == 'hat':
            return int(bool(state.hats[self.index] & HAT_BITS[self.direction])) if self.index < len(state.hats) \
                else None
        value = self.value(state)
        if value is None:
            return None
        return sum(1 for cut in self.cuts() if value > cut)

    def describe(self):
        if self.kind == 'hat':
            return 'hat {} {}'.format(self.index, self.direction)
        if self.kind == 'axis_switch':
            return 'axis {} as {}-position switch'.format(self.index, self.positions)
        return '{} {}'.format(self.kind, self.index)


@dataclasses.dataclass
class AnalogMap:
    source: Source
    invert: bool = False
    dead_zone: float = None           # None = JoystickSettings.dead_zone
    expo: float = None                # None = JoystickSettings.expo
    scale: float = None               # None = throttle_scale / steering_scale


@dataclasses.dataclass
class SwitchMap:
    source: Source
    on: list = dataclasses.field(default_factory=lambda: [1])   # positions meaning ON
    modes: list = None                # the mode switch: position -> robot mode name ('' = spare)


@dataclasses.dataclass
class DeviceMapping:
    guid: str
    name: str = ''
    throttle: AnalogMap = None
    steering: AnalogMap = None
    arm: SwitchMap = None
    deadman: SwitchMap = None
    mode: SwitchMap = None
    estop: SwitchMap = None
    aux: dict = dataclasses.field(default_factory=dict)          # name -> SwitchMap (e.g. camera_swap)
    calibration: dict = dataclasses.field(default_factory=dict)  # str(axis) -> [min, center, max]
    version: int = MAPPING_VERSION

    @classmethod
    def from_dict(cls, data):
        """Backward compatible: missing keys are unmapped / defaults, unknown keys are ignored."""
        def source(d):
            d = d or {}
            thresholds = d.get('thresholds')
            return Source(d.get('kind'), d.get('index'), d.get('direction'), d.get('positions'),
                          [float(t) for t in thresholds] if thresholds else None).validate()

        def analog(d):
            if not d:
                return None
            return AnalogMap(source(d.get('source')), bool(d.get('invert', False)), _opt(d.get('dead_zone')),
                             _opt(d.get('expo')), _opt(d.get('scale')))

        def switch(d):
            if not d:
                return None
            return SwitchMap(source(d.get('source')), [int(p) for p in d.get('on', [1])], d.get('modes'))

        calibration = {}
        for axis, values in (data.get('calibration') or {}).items():
            lo, center, hi = (float(v) for v in values)
            if not lo < center < hi:
                raise ValueError('calibration of axis {} needs min < center < max, got {}'.format(axis, values))
            calibration[str(axis)] = [lo, center, hi]
        return cls(guid=str(data.get('guid', '')), name=str(data.get('name', '')),
                   throttle=analog(data.get('throttle')), steering=analog(data.get('steering')),
                   arm=switch(data.get('arm')), deadman=switch(data.get('deadman')), mode=switch(data.get('mode')),
                   estop=switch(data.get('estop')),
                   aux={str(k): switch(v) for k, v in (data.get('aux') or {}).items() if v},
                   calibration=calibration, version=int(data.get('version', MAPPING_VERSION)))

    def to_dict(self):
        out = dataclasses.asdict(self)
        out['version'] = MAPPING_VERSION
        return out


def _opt(value):
    return None if value is None else float(value)


class MappingStore:
    """joystick_<GUID>.json files in a folder (default robot.settings.default_robot_settings_dir())."""

    def __init__(self, folder):
        self.folder = folder

    def path(self, guid):
        return os.path.join(self.folder, 'joystick_{}.json'.format(''.join(c for c in guid if c.isalnum())))

    def load(self, guid):
        path = self.path(guid)
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding='utf-8') as f:
                return DeviceMapping.from_dict(json.load(f))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            log.warning('joystick mapping %s cannot be used: %s', path, exc)
            return None

    def save(self, mapping):
        os.makedirs(self.folder, exist_ok=True)
        path = self.path(mapping.guid)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(mapping.to_dict(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)                   # never a half-written mapping
        return path


def shape(raw, m, calibration, dead_zone, expo, scale):
    """An analog function's output: calibration -> -1..1, invert, dead zone, expo, scale (per-function
    values in `m` override the given defaults)."""
    lo, center, hi = calibration or (-1.0, 0.0, 1.0)
    if raw >= center:
        n = (raw - center) / (hi - center) if hi > center else 0.0
    else:
        n = (raw - center) / (center - lo) if center > lo else 0.0
    n = max(-1.0, min(1.0, n))
    if m.invert:
        n = -n
    dz = dead_zone if m.dead_zone is None else m.dead_zone
    if abs(n) <= dz:
        return 0.0
    n = (abs(n) - dz) / (1.0 - dz) * (1 if n > 0 else -1)
    e = expo if m.expo is None else m.expo
    n = (1.0 - e) * n + e * n ** 3
    return n * (scale if m.scale is None else m.scale)


@dataclasses.dataclass(frozen=True)
class ControlInput:
    t: float = 0.0                    # time.perf_counter() of the joystick read it comes from
    throttle: float = 0.0             # -1..1
    steering: float = 0.0             # -1..1
    throttle_blocked: str = None      # why throttle is held at 0 (None = it follows the stick)
    arm_switch: bool = False
    arm_switch_needs_reset: bool = False
    arm_requests: int = 0             # counters of arm / disarm edges (take_requests() gives the events)
    disarm_requests: int = 0
    deadman: bool = None              # None = not mapped
    mode_position: int = None
    mode_name: str = None             # None for a spare position
    estop: bool = False
    aux: dict = dataclasses.field(default_factory=dict)
    connected: bool = False
    device: str = None
    age_s: float = None


class ControlMapper:
    """Turns JoystickPoller output into ControlInput; on_* run on the poll thread, snapshot() anywhere."""

    def __init__(self, settings=None, store=None):
        self.settings = (settings or JoystickSettings()).validate()
        self.store = store
        self._lock = threading.Lock()
        self._mapping = None
        self._device = None
        self._connected = False
        self._last = ControlInput()
        self._arm_prev = None             # the arm switch at the previous read (None = first read after connect)
        self._needs_reset = False
        self._arm_requests = self._disarm_requests = 0
        self._requests = []
        self._hold = None                 # HOLD_* until the throttle stick was within the dead zone
        self._estop_latched = False
        self._estop_pressed = False
        self._deadman_prev = None

    def attach(self, poller):
        poller.subscribe('connected', self.on_connected)
        poller.subscribe('disconnected', self.on_disconnected)
        poller.subscribe('state', self.on_state)

    @property
    def mapping(self):
        with self._lock:
            return self._mapping

    def set_mapping(self, mapping):
        """A new mapping (learn / calibrate); the same safety resets as a reconnect."""
        with self._lock:
            self._mapping = mapping
            self._arm_prev = None
            self._hold = HOLD_CONNECT

    # -- poll thread -------------------------------------------------------------------------------
    def on_connected(self, info):
        mapping = None
        if self.store is not None:
            mapping = self.store.load(info.guid)
        with self._lock:
            if mapping is None and self._mapping is not None and self._mapping.guid == info.guid:
                mapping = self._mapping
            self._mapping, self._device, self._connected = mapping, info, True
            self._arm_prev = None
            self._deadman_prev = None
            self._hold = HOLD_CONNECT

    def on_disconnected(self, info, reason):
        with self._lock:
            self._connected = False
            self._last = dataclasses.replace(self._last, throttle=0.0, steering=0.0, deadman=False,
                                             connected=False, throttle_blocked=BLOCK_DISCONNECTED)

    def on_state(self, state):
        with self._lock:
            self._last = self._compute(state)

    def _switch_on(self, sw, state):
        if sw is None:
            return None
        position = sw.source.position(state)
        return None if position is None else position in sw.on

    def _compute(self, state):
        m, s = self._mapping, self.settings
        device = self._device.name if self._device else None
        if m is None:
            return ControlInput(t=state.t, connected=self._connected, device=device, throttle_blocked=BLOCK_UNMAPPED,
                                arm_requests=self._arm_requests, disarm_requests=self._disarm_requests)
        # arm: requests on edges only; ON at the first read needs a reset
        arm = self._switch_on(m.arm, state)
        if arm is not None:
            if self._arm_prev is None:
                self._needs_reset = arm
            elif arm and not self._arm_prev and not self._needs_reset:
                self._arm_requests += 1
                self._requests.append(('arm', state.t))
            elif not arm and self._arm_prev:          # disarm on every ON -> OFF edge, reset or not
                self._disarm_requests += 1
                self._requests.append(('disarm', state.t))
            if not arm:
                self._needs_reset = False
            self._arm_prev = arm
        # estop latches
        pressed = bool(self._switch_on(m.estop, state))
        self._estop_pressed = pressed
        if pressed:
            self._estop_latched = True
        # analog
        def analog(am, scale):
            if am is None:
                return None
            raw = am.source.value(state)
            if raw is None:
                return None
            cal = m.calibration.get(str(am.source.index)) if am.source.kind == 'axis' else None
            return shape(raw, am, cal, s.dead_zone, s.expo, scale)
        throttle = analog(m.throttle, s.throttle_scale)
        steering = analog(m.steering, s.steering_scale)
        deadman = self._switch_on(m.deadman, state)
        blocked = None
        if throttle is None:
            blocked, throttle = BLOCK_UNMAPPED, 0.0
        else:
            if throttle == 0.0 and self._hold is not None:
                self._hold = None                          # passed through zero
            if s.deadman_required:
                if deadman is None:
                    blocked = BLOCK_DEADMAN_UNMAPPED
                elif not deadman:
                    blocked = BLOCK_DEADMAN
                elif self._deadman_prev is False and throttle != 0.0:
                    self._hold = HOLD_DEADMAN
            if self._estop_latched:
                blocked = BLOCK_ESTOP
            blocked = blocked or self._hold
            if blocked:
                throttle = 0.0
        self._deadman_prev = deadman
        mode_position = mode_name = None
        if m.mode is not None:
            mode_position = m.mode.source.position(state)
            names = m.mode.modes or []
            if mode_position is not None and mode_position < len(names):
                mode_name = names[mode_position] or None
        aux = {name: bool(self._switch_on(sw, state)) for name, sw in m.aux.items()}
        return ControlInput(t=state.t, throttle=throttle, steering=steering or 0.0, throttle_blocked=blocked,
                            arm_switch=bool(arm), arm_switch_needs_reset=bool(self._needs_reset),
                            arm_requests=self._arm_requests, disarm_requests=self._disarm_requests,
                            deadman=deadman, mode_position=mode_position, mode_name=mode_name,
                            estop=self._estop_latched, aux=aux, connected=self._connected, device=device)

    # -- any thread --------------------------------------------------------------------------------
    def snapshot(self, now=None):
        """The last ControlInput with its age; neutral when disconnected or older than joystick_disconnect_s."""
        now = time.perf_counter() if now is None else now
        with self._lock:
            c = self._last
        age = None if not c.t else max(0.0, now - c.t)
        stale = age is None or age > self.settings.joystick_disconnect_s
        if c.connected and not stale:
            return dataclasses.replace(c, age_s=age)
        return dataclasses.replace(c, throttle=0.0, steering=0.0, connected=False, age_s=age, deadman=False,
                                   throttle_blocked=BLOCK_DISCONNECTED)

    def take_requests(self):
        with self._lock:
            requests, self._requests = self._requests, []
            return requests

    def reset_estop(self):
        """Stage 4: clear the latched estop; refused (False) while it is still pressed."""
        with self._lock:
            if self._estop_pressed:
                return False
            if self._estop_latched:
                self._estop_latched = False
                self._hold = HOLD_ESTOP
            return True
