"""Raw joystick input -> a clean, safe ControlInput snapshot (Qt-free; nothing is sent to the robot here).

    store = MappingStore(folder)                  # joystick_<GUID>.json per device
    mapper = ControlMapper(JoystickSettings(), store)
    mapper.attach(poller)                         # robot.joystick.JoystickPoller
    c = mapper.snapshot()                         # ControlInput, thread-safe
    mapper.take_requests()                        # [Request('arm' | 'disarm' | 'camera_swap_request' | 'estop_off', t)]

Every request is a Request: it unpacks as (kind, t) and also carries `source`, the physical control it came
from for the operator journal (S4.6.1): «Пульт: SF» (the mapping entry's `label`, else the control's short
name such as A5 / B1) or the key given to toggle_estop(), and `note`, what it did in words when the kind
alone does not say it («аварійна зупинка увімкнена»).

Mapping (DeviceMapping, per device GUID): each function has a Source: `axis N`, `button N`, `hat N dir`,
or `axis N as switch` (2 or 3 positions, thresholds). Analog functions (throttle, steering): invert,
per-axis calibration (min, center, max), dead zone, expo, output scale (None = the JoystickSettings
default). Switch functions (arm, deadman, estop, aux): which positions mean ON. There is no mode switch
(S4.6.2: MANUAL is set by teleop on every ARM); an old file's `mode` entry is ignored, noted once per device
(a 'note' request) and dropped when the mapping is saved again. Estop and aux functions also have button_mode: 'toggle' (each OFF -> ON edge flips
the function; release and holding change nothing) or 'hold' (ON while the control is ON). Defaults
(DEFAULT_BUTTON_MODE): toggle for estop and camera_swap on a button / hat (momentary SD / SA on the TX12), hold
on an axis switch (it latches by itself: switch ON = stopped stays true) and for other aux; files without the
key load with these defaults. If the mapping has no estop (or the device lacks its control), a toggled estop is
cleared with a warning, with the usual holds: otherwise nothing could ever clear it.

Safety semantics:
- Disconnected (device removed, or no read for joystick_disconnect_s; also judged by the snapshot's own
  age): connected False, throttle / steering 0, deadman False (mapped or not).
- Arm needs a fresh edge: arm / disarm requests come only on switch edges; a switch already ON when the
  device appears (start, reconnect) gives no arm request until it was seen OFF (arm_switch_needs_reset).
  ON -> OFF always gives a disarm request (the robot may still be armed from before a reconnect).
- Dead-man off by default (deadman_required False: the TX12 gimbals self-centre). With deadman_required,
  a released (or unmapped) dead-man forces throttle 0; steering stays.
- Throttle passes through 0: after connect, after estop OFF and after the dead-man is pressed again,
  throttle stays 0 until the stick was inside the dead zone once. After connect / reconnect / a new mapping
  and after estop OFF steering does the same (a skid-steer robot turns in place on steering alone);
  steering_blocked says why.
- Estop (toggle: first press ON, next press OFF): while ON throttle = 0 AND steering = 0 (blocked flags say
  why); turning ON gives a disarm request (stage 4: HOLD + DISARM) and makes the arm switch need a reset, so
  after OFF only a fresh OFF -> ON edge of the arm switch arms again. Estop survives a reconnect.
- Toggles never flip on (re)connect: the first read after a connect only records the control's position.
- Software estop (toggle_estop(), the console's Space key), applied at once (also while the joystick is
  unplugged): ON sets a latch of its own, OR-ed with the control; OFF (the key, or an SD toggle press)
  clears both; a hold-mode switch held ON keeps the estop ON.
- Camera swap (toggle): each press flips camera_swapped and gives one camera_swap_request; it survives a
  reconnect.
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
BUTTON_MODES = ('toggle', 'hold')
DEFAULT_BUTTON_MODE = {'estop': 'toggle', 'camera_swap': 'toggle'}     # any other estop / aux function: hold
CAMERA_SWAP = 'camera_swap'
CAMERA_SWAP_REQUEST = 'camera_swap_request'
HOLD_CONNECT = 'чекаю газ 0 після підключення'
HOLD_ESTOP = 'чекаю газ 0 після аварійної зупинки'
HOLD_DEADMAN = 'чекаю газ 0 після dead-man'
HOLD_STEER_ESTOP = 'чекаю кермо 0 після аварійної зупинки'
HOLD_STEER_CONNECT = 'чекаю кермо 0 після підключення'
BLOCK_DEADMAN = 'dead-man відпущено'
BLOCK_DEADMAN_UNMAPPED = 'dead-man не призначено'
BLOCK_UNMAPPED = 'пульт не налаштовано'
BLOCK_DISCONNECTED = 'пульт відключено'
BLOCK_ESTOP = 'аварійна зупинка'
JOYSTICK = 'Пульт'
KEYBOARD = 'Клавіатура'
ESTOP_ON_NOTE = 'аварійна зупинка увімкнена'
ESTOP_OFF_NOTE = 'аварійна зупинка вимкнена'
ESTOP_OFF = 'estop_off'
NOTE = 'note'                     # a request that only carries a journal note (teleop journals it, ПОПЕРЕДЖЕННЯ)
REMOVED_FUNCTIONS = {'mode': 'РЕЖИМ'}    # function -> its name; ignored in old files (S4.6.2)
IGNORED_NOTE = ('Файл пульта: функцію {} більше не використовується (режим MANUAL ставить програма під час ARM); '
                'запис ігнорується, повторне збереження (pixi run joy_probe --learn) його прибере')
PROGRAM = 'Програма'
ESTOP_CLEARED_NOTE = 'аварійну зупинку знято: у мапінгу немає її контролу'
SETTLE_S = 0.5                    # a slider is journaled once it stayed put this long ...
SETTLE_CHANGE = 0.05              # ... and moved at least this much (of its travel) since the last record
SETTLE_NOISE = 0.01               # moves within this are noise, not a new position (TX12 step: 0.001)


class Request(tuple):
    """An operator request: unpacks as (kind, t), compares as that tuple; `source` and `note` ride along."""

    def __new__(cls, kind, t, source=None, note=None):
        self = super().__new__(cls, (kind, t))
        self.source, self.note = source, note
        return self

    def __getnewargs__(self):                  # copy / pickle (the control process, stage 7)
        return self[0], self[1], self.source, self.note


class Settle:
    """A slider's value worth journaling: it stayed within SETTLE_NOISE for `stable_s` and differs by at
    least `min_change` from the last value returned (the first settled value is always returned)."""

    def __init__(self, stable_s=SETTLE_S, min_change=SETTLE_CHANGE, noise=SETTLE_NOISE):
        self.stable_s, self.min_change, self.noise = stable_s, min_change, noise
        self._anchor = self._since = self._reported = None

    def update(self, value, t):
        if self._anchor is None or abs(value - self._anchor) > self.noise:
            self._anchor, self._since = value, t
            return None
        if t - self._since < self.stable_s:
            return None
        if self._reported is not None and abs(value - self._reported) < self.min_change:
            return None
        self._reported = value
        return value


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

    def short(self):
        """The name the operator sees in the journal when the mapping has no label: A5, B1, H0 up."""
        if self.kind == 'hat':
            return 'H{} {}'.format(self.index, self.direction)
        return '{}{}'.format('B' if self.kind == 'button' else 'A', self.index)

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
    label: str = None                 # the control's name on the radio for the journal (TX12: 'S1'); None = A3


@dataclasses.dataclass
class SwitchMap:
    source: Source
    on: list = dataclasses.field(default_factory=lambda: [1])   # positions meaning ON
    button_mode: str = None           # estop / aux: 'toggle' | 'hold'; None = DEFAULT_BUTTON_MODE for the function
    label: str = None                 # the control's name on the radio for the journal (TX12: 'SF'); None = A5

    def validate(self):
        if self.button_mode is not None and self.button_mode not in BUTTON_MODES:
            raise ValueError('button_mode must be one of {}, got {!r}'.format(', '.join(BUTTON_MODES),
                                                                           self.button_mode))
        return self


@dataclasses.dataclass
class DeviceMapping:
    guid: str
    name: str = ''
    throttle: AnalogMap = None
    steering: AnalogMap = None
    arm: SwitchMap = None
    deadman: SwitchMap = None
    estop: SwitchMap = None
    aux: dict = dataclasses.field(default_factory=dict)          # name -> SwitchMap (e.g. camera_swap)
    calibration: dict = dataclasses.field(default_factory=dict)  # str(axis) -> [min, center, max]
    version: int = MAPPING_VERSION
    ignored: list = dataclasses.field(default_factory=list)      # removed functions found in the file (not saved)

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
                             _opt(d.get('expo')), _opt(d.get('scale')), _label(d.get('label')))

        def switch(d):
            if not d:
                return None
            return SwitchMap(source(d.get('source')), [int(p) for p in d.get('on', [1])],
                             d.get('button_mode'), _label(d.get('label'))).validate()

        calibration = {}
        for axis, values in (data.get('calibration') or {}).items():
            lo, center, hi = (float(v) for v in values)
            if not lo < center < hi:
                raise ValueError('calibration of axis {} needs min < center < max, got {}'.format(axis, values))
            calibration[str(axis)] = [lo, center, hi]
        return cls(guid=str(data.get('guid', '')), name=str(data.get('name', '')),
                   throttle=analog(data.get('throttle')), steering=analog(data.get('steering')),
                   arm=switch(data.get('arm')), deadman=switch(data.get('deadman')),
                   estop=switch(data.get('estop')),
                   aux={str(k): switch(v) for k, v in (data.get('aux') or {}).items() if v},
                   calibration=calibration, version=int(data.get('version', MAPPING_VERSION)),
                   ignored=[k for k in REMOVED_FUNCTIONS if data.get(k)])

    def entry(self, key):
        """The mapping entry of any function (None when not mapped)."""
        if key in ('throttle', 'steering', 'arm', 'deadman', 'estop'):
            return getattr(self, key)
        return self.aux.get(key)

    def labels(self):
        """Function -> the control's name for the journal: its label, else its short name (A5, B1)."""
        out = {}
        for key in ('throttle', 'steering', 'arm', 'deadman', 'estop', *self.aux):
            entry = self.entry(key)
            if entry is not None:
                out[key] = entry.label or entry.source.short()
        return out

    def switch(self, key):
        """The SwitchMap of 'estop' or an aux function (None when not mapped)."""
        return self.estop if key == 'estop' else self.aux.get(key)

    def button_mode(self, key):
        """'toggle' or 'hold' for 'estop' or an aux function: its own button_mode, else the default."""
        sw = self.switch(key)
        if sw is not None and sw.button_mode:
            return sw.button_mode
        if sw is not None and sw.source.kind == 'axis_switch':
            return 'hold'
        return DEFAULT_BUTTON_MODE.get(key, 'hold')

    def to_dict(self):
        out = dataclasses.asdict(self)
        out.pop('ignored')
        out['version'] = MAPPING_VERSION
        for key in ['estop'] + list(self.aux):               # written explicitly, so the user can change it
            entry = out['estop'] if key == 'estop' else out['aux'][key]
            if entry is not None:
                entry['button_mode'] = self.button_mode(key)
        return out


def _opt(value):
    return None if value is None else float(value)


def _source(mapping, key, labels=None):
    """«Пульт: SF» for a request from a mapped function."""
    if labels is None:
        labels = mapping.labels() if mapping is not None else {}
    return '{}: {}'.format(JOYSTICK, labels[key]) if key in labels else JOYSTICK


def _label(value):
    return str(value).strip() or None if value is not None else None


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
    steering_blocked: str = None      # why steering is held at 0 (estop, after estop OFF)
    arm_switch: bool = False
    arm_switch_needs_reset: bool = False
    arm_requests: int = 0             # counters of arm / disarm edges (take_requests() gives the events)
    disarm_requests: int = 0
    deadman: bool = None              # None = not mapped
    estop: bool = False
    aux: dict = dataclasses.field(default_factory=dict)       # name -> state (a toggle: its flipped state)
    camera_swapped: bool = False
    camera_swap_requests: int = 0
    labels: dict = dataclasses.field(default_factory=dict)    # function -> control name for the journal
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
        self._steer_hold = None           # HOLD_STEER_CONNECT / _ESTOP until the steering stick was within the dead zone
        self._toggles = {}                # 'estop' / aux name -> state; survives reconnects and new mappings
        self._pressed_prev = {}           # ... -> control ON at the previous read (cleared on connect)
        self._camera_swap_requests = 0
        self._deadman_prev = None
        self._soft_estop = False          # toggle_estop() latch when the mapped estop is not a toggle (or none)
        self._estop_button = False        # the mapped estop control's own state at the last read
        self._estop_on = False            # the effective estop (control or software) at the last read
        self._labels_cache = (None, {})   # (mapping, its labels())
        self._noted = set()               # device GUIDs whose ignored entries were noted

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
            self._note_ignored(mapping)
            self._arm_prev = None
            self._pressed_prev = {}
            self._hold, self._steer_hold = HOLD_CONNECT, HOLD_STEER_CONNECT

    # -- poll thread -------------------------------------------------------------------------------
    def on_connected(self, info):
        mapping = None
        if self.store is not None:
            mapping = self.store.load(info.guid)
        with self._lock:
            if mapping is None and self._mapping is not None and self._mapping.guid == info.guid:
                mapping = self._mapping
            self._mapping, self._device, self._connected = mapping, info, True
            self._note_ignored(mapping)
            self._arm_prev = None
            self._pressed_prev = {}
            self._deadman_prev = None
            self._hold, self._steer_hold = HOLD_CONNECT, HOLD_STEER_CONNECT

    def _note_ignored(self, mapping):
        """Once per device: a 'note' request naming the old file's removed functions (lock held)."""
        if mapping is None or not mapping.ignored or mapping.guid in self._noted:
            return
        self._noted.add(mapping.guid)
        names = ', '.join(REMOVED_FUNCTIONS[k] for k in mapping.ignored)
        self._requests.append(Request(NOTE, time.perf_counter(), None, IGNORED_NOTE.format(names)))

    def on_disconnected(self, info, reason):
        with self._lock:
            self._connected = False
            self._last = dataclasses.replace(self._last, throttle=0.0, steering=0.0, deadman=False,
                                             connected=False, throttle_blocked=BLOCK_DISCONNECTED,
                                             steering_blocked=BLOCK_DISCONNECTED)

    def on_state(self, state):
        with self._lock:
            self._last = self._compute(state)

    def _switch_on(self, sw, state):
        if sw is None:
            return None
        position = sw.source.position(state)
        return None if position is None else position in sw.on

    def _button(self, m, key, state):
        """Update a toggle / hold function ('estop' or an aux name) from this read; returns its state.
        The first read after a connect only records the position, so a reconnect never flips a toggle."""
        sw = m.switch(key)
        state_before = self._toggles.get(key, False)
        on = None if sw is None else self._switch_on(sw, state)
        if on is None:                                     # not mapped, or the device has no such control
            if key == 'estop' and state_before:
                log.warning('estop cleared: the mapping has no usable estop control (%s)',
                            'not mapped' if sw is None else sw.source.describe())
                self._toggles[key] = False
                return False
            return state_before
        prev = self._pressed_prev.get(key)
        self._pressed_prev[key] = on
        if m.button_mode(key) == 'hold':
            new = on
        elif key == 'estop' and on and prev is False:
            # an SD press flips the effective estop: OFF clears the key's latch too (one estop, two buttons)
            new = not self._estop_on
            if not new:
                self._soft_estop = False
        else:
            new = not state_before if (on and prev is False) else state_before
        self._toggles[key] = new
        return new

    def _compute(self, state):
        m, s = self._mapping, self.settings
        device = self._device.name if self._device else None
        if m is None:
            return ControlInput(t=state.t, connected=self._connected, device=device, throttle_blocked=BLOCK_UNMAPPED,
                                steering_blocked=BLOCK_UNMAPPED, arm_requests=self._arm_requests,
                                disarm_requests=self._disarm_requests, estop=self._estop_on,
                                camera_swapped=self._toggles.get(CAMERA_SWAP, False),
                                camera_swap_requests=self._camera_swap_requests)
        # estop first: turning it ON disarms and makes the arm switch need a reset
        self._estop_button = self._button(m, 'estop', state)
        estop = self._estop_button or self._soft_estop
        usable = m.estop is not None and m.estop.source.position(state) is not None
        self._apply_estop(estop, state.t, _source(m, 'estop', self._labels_of(m)) if usable else PROGRAM,
                          None if usable else ESTOP_CLEARED_NOTE)
        # arm: requests on edges only; ON at the first read needs a reset; no arm while estop is ON
        arm = self._switch_on(m.arm, state)
        if arm is not None:
            if self._arm_prev is None:
                self._needs_reset = arm or estop
            elif arm and not self._arm_prev and not self._needs_reset:
                self._arm_requests += 1
                self._requests.append(Request('arm', state.t, _source(m, 'arm', self._labels_of(m))))
            elif not arm and self._arm_prev:          # disarm on every ON -> OFF edge, reset or not
                self._disarm_requests += 1
                self._requests.append(Request('disarm', state.t, _source(m, 'arm', self._labels_of(m))))
            if not arm and not estop:
                self._needs_reset = False
            self._arm_prev = arm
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
        steering = analog(m.steering, s.steering_scale) or 0.0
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
            if estop:
                blocked = BLOCK_ESTOP
            blocked = blocked or self._hold
            if blocked:
                throttle = 0.0
        self._deadman_prev = deadman
        if steering == 0.0 and self._steer_hold is not None:
            self._steer_hold = None
        steering_blocked = BLOCK_ESTOP if estop else self._steer_hold
        if steering_blocked:
            steering = 0.0
        aux = {}
        for name in m.aux:
            before = self._toggles.get(name, False)
            aux[name] = self._button(m, name, state)
            if name == CAMERA_SWAP and aux[name] != before:
                self._camera_swap_requests += 1
                self._requests.append(Request(CAMERA_SWAP_REQUEST, state.t,
                                              _source(m, CAMERA_SWAP, self._labels_of(m))))
        return ControlInput(t=state.t, throttle=throttle, steering=steering, throttle_blocked=blocked,
                            steering_blocked=steering_blocked,
                            arm_switch=bool(arm), arm_switch_needs_reset=bool(self._needs_reset),
                            arm_requests=self._arm_requests, disarm_requests=self._disarm_requests,
                            deadman=deadman,
                            estop=estop, aux=aux, camera_swapped=self._toggles.get(CAMERA_SWAP, False),
                            camera_swap_requests=self._camera_swap_requests, labels=self._labels_of(m),
                            connected=self._connected, device=device)

    def _labels_of(self, m):
        """m.labels(), built once per mapping object (every read would rebuild it under the lock)."""
        if self._labels_cache[0] is not m:
            self._labels_cache = (m, m.labels())
        return self._labels_cache[1]

    def _apply_estop(self, estop, t, source, off_note=None):
        """Edges of the effective estop: ON gives a disarm request and makes the arm switch need a reset;
        OFF makes throttle and steering pass through zero (and gives an 'estop_off' request, journal only).
        Called with the lock held."""
        if estop and not self._estop_on:
            self._disarm_requests += 1
            self._requests.append(Request('disarm', t, source, ESTOP_ON_NOTE))
            self._needs_reset = True
        elif self._estop_on and not estop:
            self._hold, self._steer_hold = HOLD_ESTOP, HOLD_STEER_ESTOP
            self._requests.append(Request(ESTOP_OFF, t, source, off_note or ESTOP_OFF_NOTE))
        self._estop_on = estop

    # -- any thread --------------------------------------------------------------------------------
    def toggle_estop(self, source=KEYBOARD):
        """The software estop key (S4.3), at once, also while the joystick is unplugged. Estop OFF -> ON: a
        latch of its own (no mapping, a mapping change or a missing control can clear it). Estop ON -> OFF:
        clears the latch and a toggled SD; a hold-mode switch held ON keeps it ON. An SD press likewise
        turns off an estop the key set. Returns the new snapshot."""
        now = time.perf_counter()
        with self._lock:
            m = self._mapping
            if self._estop_on:
                self._soft_estop = False
                if m is None or m.button_mode('estop') == 'toggle':
                    self._toggles['estop'] = False
                    self._estop_button = False
            else:
                self._soft_estop = True
            estop = self._estop_button or self._soft_estop
            self._apply_estop(estop, now, source)
            if estop:
                self._last = dataclasses.replace(self._last, estop=True, throttle=0.0, steering=0.0,
                                                 throttle_blocked=BLOCK_ESTOP, steering_blocked=BLOCK_ESTOP,
                                                 arm_switch_needs_reset=True, disarm_requests=self._disarm_requests)
            else:
                blocked = (BLOCK_UNMAPPED, BLOCK_UNMAPPED) if m is None else (self._hold, self._steer_hold)
                self._last = dataclasses.replace(self._last, estop=False, throttle=0.0, steering=0.0,
                                                 throttle_blocked=blocked[0], steering_blocked=blocked[1])
        return self.snapshot(now)

    def snapshot(self, now=None):
        """The last ControlInput with its age; neutral when disconnected or older than joystick_disconnect_s."""
        with self._lock:
            c = self._last
        return self._fresh(c, now)

    def _fresh(self, c, now=None):
        now = time.perf_counter() if now is None else now
        age = None if not c.t else max(0.0, now - c.t)
        stale = age is None or age > self.settings.joystick_disconnect_s
        if c.connected and not stale:
            return dataclasses.replace(c, age_s=age)
        return dataclasses.replace(c, throttle=0.0, steering=0.0, connected=False, age_s=age, deadman=False,
                                   throttle_blocked=BLOCK_DISCONNECTED, steering_blocked=BLOCK_DISCONNECTED)

    def snapshot_and_requests(self, now=None):
        """(snapshot, requests) taken together: an edge in the requests is always in the snapshot too."""
        with self._lock:
            requests, self._requests = self._requests, []
            c = self._last
        return self._fresh(c, now), requests

    def take_requests(self):
        with self._lock:
            requests, self._requests = self._requests, []
            return requests
