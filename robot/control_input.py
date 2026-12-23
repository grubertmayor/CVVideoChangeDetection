"""Raw joystick input -> a clean, safe ControlInput snapshot (Qt-free; nothing is sent to the robot here).

    store = MappingStore(folder)                  # joystick_<GUID>.json per device
    mapper = ControlMapper(JoystickSettings(), store)
    mapper.attach(poller)                         # robot.joystick.JoystickPoller
    c = mapper.snapshot()                         # ControlInput, thread-safe
    mapper.take_requests()                        # [Request('arm' | 'disarm' | 'stop' | 'camera_swap_request' | 'note', t)]

Every request is a Request: it unpacks as (kind, t) and also carries `source`, the physical control it came
from for the operator journal (S4.6.1): «Пульт: SF» (the mapping entry's `label`, else the control's short
name such as A5 / B1) or the key given to software_stop(), and `note`, what it did in words when the kind
alone does not say it («СТОП»).

Mapping (DeviceMapping, per device GUID): each function has a Source: `axis N`, `button N`, `hat N dir`,
or `axis N as switch` (2 or 3 positions, thresholds). Analog functions (throttle, steering): invert,
per-axis calibration (min, center, max), dead zone, expo, output scale (None = the JoystickSettings
default). Switch functions (arm, deadman, aux): which positions mean ON. There is no mode switch (S4.6.2:
MANUAL is set by teleop on every ARM) and no estop (S4.6.3: DISARM is the stop); an old file's `mode` /
`estop` entry is ignored, noted once per device (a 'note' request) and dropped when the mapping is saved
again. Aux functions also have button_mode: 'toggle' (each OFF -> ON edge flips the function; release and
holding change nothing) or 'hold' (ON while the control is ON). Defaults (DEFAULT_BUTTON_MODE): toggle for
camera_swap on a button / hat (momentary SA on the TX12), hold on an axis switch and for other aux; files
without the key load with these defaults.

Safety semantics:
- Disconnected (device removed, or no read for joystick_disconnect_s; also judged by the snapshot's own
  age): connected False, throttle / steering 0, deadman False (mapped or not).
- Arm needs a fresh edge: arm / disarm requests come only on switch edges; a switch already ON when the
  device appears (start, reconnect) gives no arm request until it was seen OFF (arm_switch_needs_reset).
  ON -> OFF always gives a disarm request (the robot may still be armed from before a reconnect).
- Dead-man off by default (deadman_required False: the TX12 gimbals self-centre). With deadman_required,
  a released (or unmapped) dead-man forces throttle 0; steering stays.
- Throttle passes through 0: after connect, after an ARM edge and after the dead-man is pressed again,
  throttle stays 0 until the stick was inside the dead zone once. After connect / reconnect / a new mapping
  and after an ARM edge steering does the same (a skid-steer robot turns in place on steering alone);
  steering_blocked says why.
- DISARM is the stop (S4.6.3): the arm switch ON -> OFF blocks throttle AND steering at 0 in the same read
  (BLOCK_DISARMED) until the next ARM edge; the block survives a reconnect and a new mapping. At program
  start the sticks are blocked the same way (BLOCK_START: the robot may still be armed from the last session,
  closing does not disarm) until the first ARM edge. A mapping without a usable arm control lifts the block
  at its next read (nothing else could), with the sticks passing zero.
- Software stop (software_stop(), the console's Space key; the UI STOP button later), applied at once,
  also while the joystick is unplugged: a 'stop' request (teleop: neutral + DISARM) and both sticks blocked
  (BLOCK_STOPPED). Not latched beyond that: an arm switch still ON needs OFF (-> BLOCK_DISARMED) and then a
  fresh OFF -> ON edge, as after any DISARM.
- Toggles never flip on (re)connect: the first read after a connect only records the control's position.
- Camera swap (toggle): each press flips camera_swapped and gives one camera_swap_request; it survives a
  reconnect.
- Reverse (S4.6.7: the SD button, toggle; a switch in hold mode works too): normal at program start, kept
  across a reconnect; a change applies only with both sticks in the dead zone (S4.6.4).
- Smoothing (S4.6.7): the 3-position SB (smoothing_switch, LevelMap: order = positions of off / medium / strong)
  gives expo_levels[level] at once, journaled on each change; a slider (smoothing, S4.6.5) may be mapped
  instead (the switch wins when both are). Without a readable control the last value stays.

User functions (S8.1, «лампа», «сирена», ...): the control side of a function the user named; the robot side
(which channel / relay) is robot.aux_outputs. Kinds (AUX_KINDS): toggle and hold (DeviceMapping.aux, SwitchMap with
button_mode, as camera_swap), levels (aux_levels, AuxLevelMap: a 2- or 3-position switch -> level 0..n-1) and analog
(aux_analog, AnalogMap: a slider -> 0..1, calibration applies, dead zone / expo / scale do not). ControlInput.aux_values
gives every aux function as a share 0..1 (off / on, level / (n - 1), the slider); aux_kinds its kind. Each change of a
function the user named is an AUX request with the control as its source («лампа ON», «режим: рівень 2 з 3»; a slider
once per settle). A toggle never flips on (re)connect; levels and a slider follow the control, and keep the last value
while it cannot be read.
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
ANALOG = ('throttle', 'steering', 'smoothing')
SWITCHES = ('arm', 'deadman')
MAIN_FUNCTIONS = ('throttle', 'steering', 'arm', 'deadman', 'smoothing', 'smoothing_switch')   # the rest: aux
BUTTON_MODES = ('toggle', 'hold')
DEFAULT_BUTTON_MODE = {'camera_swap': 'toggle', 'reverse': 'toggle'}     # any other aux function: hold
CAMERA_SWAP = 'camera_swap'
CAMERA_SWAP_REQUEST = 'camera_swap_request'
REVERSE = 'reverse'               # aux function and its request kind (S4.6.4)
REVERSE_ON_NOTE, REVERSE_OFF_NOTE = 'РЕВЕРС увімкнено', 'реверс вимкнено'
BLOCK_REVERSE = 'реверс зміниться, коли стіки будуть у центрі'
REVERSE_CANCELLED_NOTE = 'реверс не змінено'
SMOOTHING = 'smoothing'           # analog function (the S1 slider) and its request kind (S4.6.5)
SMOOTHING_NOTE = 'згладжування {:.0f} %'
SMOOTHING_SWITCH = 'smoothing_switch'      # S4.6.7: the 3-position SB with fixed levels
LEVEL_NAMES = ('вимкнено', 'середнє', 'сильне')
LEVEL_NOTE = 'згладжування {}'
HOLD_CONNECT = 'чекаю газ 0 після підключення'
HOLD_ARM = 'чекаю газ 0 після ARM'
HOLD_DEADMAN = 'чекаю газ 0 після dead-man'
HOLD_STEER_ARM = 'чекаю кермо 0 після ARM'
HOLD_STEER_CONNECT = 'чекаю кермо 0 після підключення'
BLOCK_DEADMAN = 'dead-man відпущено'
BLOCK_DEADMAN_UNMAPPED = 'dead-man не призначено'
BLOCK_UNMAPPED = 'пульт не налаштовано'
BLOCK_DISCONNECTED = 'пульт відключено'
BLOCK_DISARMED = 'роззброєно перемикачем ARM'
BLOCK_STOPPED = 'СТОП: щоб їхати, перемикач ARM: DISARM → ARM'
BLOCK_START = 'старт: щоб їхати, перемикач ARM: DISARM → ARM'     # the robot may be armed from the last session
JOYSTICK = 'Пульт'
KEYBOARD = 'Клавіатура'
STOP = 'stop'                     # the software stop: teleop sends neutral + DISARM
STOP_NOTE = 'СТОП'
NOTE = 'note'                     # a request that only carries a journal note (teleop journals it, ПОПЕРЕДЖЕННЯ)
NOTE_OPERATOR = 'note'            # the same kind with a source: journaled as the operator's (ІНФО)
# function -> its name; ignored in old files: mode (S4.6.2, MANUAL is set on ARM), estop (S4.6.3, DISARM = stop)
REMOVED_FUNCTIONS = {'mode': 'РЕЖИМ', 'estop': 'АВАРІЙНА ЗУПИНКА'}
IGNORED_NOTE = ('Файл пульта: функцію {} більше не використовується (режим MANUAL ставить програма під час ARM, '
                'стоп = DISARM); запис ігнорується, повторне збереження (pixi run joy_probe --learn) його прибере')
SETTLE_S = 0.5                    # a slider is journaled once it stayed put this long ...
SETTLE_CHANGE = 0.05              # ... and moved at least this much (of its travel) since the last record
SETTLE_NOISE = 0.01               # moves within this are noise, not a new position (TX12 step: 0.001)
AUX_KINDS = ('toggle', 'hold', 'levels', 'analog')   # S8.1: the kinds of a user function's control
AUX = 'aux'                       # S8.1: the request kind of a user function's change (journaled as the operator's)
BUILTIN_AUX = (CAMERA_SWAP, REVERSE)               # aux functions of the program itself (not user functions)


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
        self.stable = None            # the last value that stayed put for stable_s (journaled or not)

    def update(self, value, t):
        if self._anchor is None or abs(value - self._anchor) > self.noise:
            self._anchor, self._since = value, t
            return None
        if t - self._since < self.stable_s:
            return None
        self.stable = value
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
    button_mode: str = None           # aux: 'toggle' | 'hold'; None = DEFAULT_BUTTON_MODE for the function
    label: str = None                 # the control's name on the radio for the journal (TX12: 'SF'); None = A5

    def validate(self):
        if self.button_mode is not None and self.button_mode not in BUTTON_MODES:
            raise ValueError('button_mode must be one of {}, got {!r}'.format(', '.join(BUTTON_MODES),
                                                                           self.button_mode))
        return self


@dataclasses.dataclass
class LevelMap:
    """S4.6.7: a 3-position switch as smoothing levels: order[i] = the switch position of level i
    (0 off, 1 medium, 2 strong); the middle is always medium."""
    source: Source
    order: list = dataclasses.field(default_factory=lambda: [0, 1, 2])
    label: str = None

    def validate(self):
        if self.source.kind != 'axis_switch' or self.source.positions != 3:
            raise ValueError('smoothing levels need a 3-position switch, got {}'.format(self.source.describe()))
        if list(self.order) not in ([0, 1, 2], [2, 1, 0]):
            raise ValueError('smoothing level order must be [0, 1, 2] or [2, 1, 0], got {}'.format(self.order))
        return self

    def level(self, state):
        position = self.source.position(state)
        return None if position is None else list(self.order).index(position)


@dataclasses.dataclass
class AuxLevelMap:
    """S8.1: a 2- or 3-position switch as the levels of a user function: order[i] = the switch position of level i
    (None = position i is level i)."""
    source: Source
    order: list = None
    label: str = None

    def count(self):
        return self.source.positions

    def validate(self):
        if self.source.kind != 'axis_switch' or self.source.positions not in (2, 3):
            raise ValueError('рівні потребують перемикача на 2 або 3 положення, а не {}'.format(
                self.source.describe()))
        if self.order is not None and sorted(self.order) != list(range(self.source.positions)):
            raise ValueError('порядок рівнів має бути перестановкою 0..{}, а не {}'.format(
                self.source.positions - 1, self.order))
        return self

    def level(self, state):
        position = self.source.position(state)
        if position is None:
            return None
        return list(self.order).index(position) if self.order is not None else position


def smoothing_level_text(level, expo):
    """'вимкнено' / 'середнє (40 %)' / 'сильне (80 %)'; a non-zero off level shows its percent too."""
    name = LEVEL_NAMES[level]
    return name if level == 0 and not expo else '{} ({:.0f} %)'.format(name, expo * 100)


@dataclasses.dataclass
class DeviceMapping:
    guid: str
    name: str = ''
    throttle: AnalogMap = None
    steering: AnalogMap = None
    arm: SwitchMap = None
    deadman: SwitchMap = None
    smoothing: AnalogMap = None       # S4.6.5: a slider (S1): bottom = expo 0 .. top = expo_max
    smoothing_switch: LevelMap = None  # S4.6.7: the 3-position SB, expo_levels (wins over the slider)
    aux: dict = dataclasses.field(default_factory=dict)          # name -> SwitchMap (e.g. camera_swap)
    aux_levels: dict = dataclasses.field(default_factory=dict)   # S8.1: name -> AuxLevelMap (a user function)
    aux_analog: dict = dataclasses.field(default_factory=dict)   # S8.1: name -> AnalogMap (a slider, 0..1)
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

        def levels(d):
            if not d:
                return None
            return LevelMap(source(d.get('source')), [int(p) for p in d.get('order', [0, 1, 2])],
                            _label(d.get('label'))).validate()

        def aux_levels(d):
            order = d.get('order')
            return AuxLevelMap(source(d.get('source')), [int(p) for p in order] if order is not None else None,
                               _label(d.get('label'))).validate()

        kinds = [set((data.get(k) or {})) for k in ('aux', 'aux_levels', 'aux_analog')]
        twice = sorted((kinds[0] & kinds[1]) | (kinds[0] & kinds[2]) | (kinds[1] & kinds[2]))
        if twice:                         # review S8.1: one function, one control
            raise ValueError('function(s) {} mapped more than once (aux / aux_levels / aux_analog)'.format(
                ', '.join(map(str, twice))))
        calibration = {}
        for axis, values in (data.get('calibration') or {}).items():
            lo, center, hi = (float(v) for v in values)
            if not lo < center < hi:
                raise ValueError('calibration of axis {} needs min < center < max, got {}'.format(axis, values))
            calibration[str(axis)] = [lo, center, hi]
        return cls(guid=str(data.get('guid', '')), name=str(data.get('name', '')),
                   throttle=analog(data.get('throttle')), steering=analog(data.get('steering')),
                   arm=switch(data.get('arm')), deadman=switch(data.get('deadman')),
                   smoothing=analog(data.get('smoothing')),
                   smoothing_switch=levels(data.get(SMOOTHING_SWITCH)),
                   aux={str(k): switch(v) for k, v in (data.get('aux') or {}).items() if v},
                   aux_levels={str(k): aux_levels(v) for k, v in (data.get('aux_levels') or {}).items() if v},
                   aux_analog={str(k): analog(v) for k, v in (data.get('aux_analog') or {}).items() if v},
                   calibration=calibration, version=int(data.get('version', MAPPING_VERSION)),
                   ignored=[k for k in REMOVED_FUNCTIONS if data.get(k)])

    def entry(self, key):
        """The mapping entry of any function (None when not mapped)."""
        if key in MAIN_FUNCTIONS:
            return getattr(self, key)
        return self.aux.get(key) or self.aux_levels.get(key) or self.aux_analog.get(key)

    def aux_names(self):
        """S8.1: every aux function (camera_swap, reverse and the user's), in file order."""
        return list(dict.fromkeys((*self.aux, *self.aux_levels, *self.aux_analog)))

    def aux_kind(self, key):
        """S8.1: toggle / hold / levels / analog, None when not mapped."""
        if key in self.aux:
            return self.button_mode(key)
        if key in self.aux_levels:
            return 'levels'
        if key in self.aux_analog:
            return 'analog'
        return None

    def labels(self):
        """Function -> the control's name for the journal: its label, else its short name (A5, B1)."""
        out = {}
        for key in (*MAIN_FUNCTIONS, *self.aux_names()):
            entry = self.entry(key)
            if entry is not None:
                out[key] = entry.label or entry.source.short()
        return out

    def switch(self, key):
        """The SwitchMap of an aux function (None when not mapped)."""
        return self.aux.get(key)

    def button_mode(self, key):
        """'toggle' or 'hold' for an aux function: its own button_mode, else the default."""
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
        for key in self.aux:                                 # written explicitly, so the user can change it
            entry = out['aux'][key]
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


def shape(raw, m, calibration, dead_zone, expo, scale, force_expo=None):
    """An analog function's output: calibration -> -1..1, invert, dead zone, expo, scale (per-function
    values in `m` override the given defaults; force_expo, the smoothing slider's, overrides both)."""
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
    e = force_expo if force_expo is not None else (expo if m.expo is None else m.expo)
    n = (1.0 - e) * n + e * n ** 3
    return n * (scale if m.scale is None else m.scale)


@dataclasses.dataclass(frozen=True)
class ControlInput:
    t: float = 0.0                    # time.perf_counter() of the joystick read it comes from
    throttle: float = 0.0             # -1..1
    steering: float = 0.0             # -1..1
    throttle_blocked: str = None      # why throttle is held at 0 (None = it follows the stick)
    steering_blocked: str = None      # why steering is held at 0 (after DISARM / stop, after an ARM edge)
    arm_switch: bool = False
    arm_switch_needs_reset: bool = False
    arm_unusable: bool = False        # a mapping without a usable arm control: a stop block cannot wait for an ARM
    reverse: bool = False             # S4.6.4: REVERSE in effect (teleop applies the steering rule)
    reverse_pending: bool = False     # the switch changed, waiting for both sticks in the dead zone (neutral)
    smoothing: float = None           # S4.6.5: the S1 slider, 0..1 of its travel (None = not read: settings' expo)
    smoothing_level: int = None       # S4.6.7: the SB level 0 off / 1 medium / 2 strong (None = no level read)
    expo: float = None                # the slider's expo (before the factors; it overrides the settings' and the
                                      # mapping file's expo); None without a slider value
    arm_requests: int = 0             # counters of arm / disarm edges (take_requests() gives the events)
    disarm_requests: int = 0
    deadman: bool = None              # None = not mapped
    aux: dict = dataclasses.field(default_factory=dict)       # name -> state (a toggle: its flipped state)
    aux_values: dict = dataclasses.field(default_factory=dict)  # S8.1: every aux function -> share 0..1
    aux_kinds: dict = dataclasses.field(default_factory=dict)   # S8.1: ... -> toggle / hold / levels / analog
    camera_swapped: bool = False
    camera_swap_requests: int = 0
    labels: dict = dataclasses.field(default_factory=dict)    # function -> control name for the journal
    connected: bool = False
    device: str = None
    age_s: float = None


class ControlMapper:
    """Turns JoystickPoller output into ControlInput; on_* run on the poll thread, snapshot() anywhere."""

    def __init__(self, settings=None, store=None, block_at_start=True):
        """block_at_start: BLOCK_START until the first ARM edge (teleop); False for a viewer (joy_probe)."""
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
        self._steer_hold = None           # HOLD_STEER_* until the steering stick was within the dead zone
        # BLOCK_START / _DISARMED / _STOPPED: both sticks at 0 until an ARM edge
        self._stop = BLOCK_START if block_at_start else None
        self._toggles = {}                # aux name -> state; survives reconnects and new mappings
        self._pressed_prev = {}           # ... -> control ON at the previous read (cleared on connect)
        self._camera_swap_requests = 0
        self._deadman_prev = None
        self._labels_cache = (None, {})   # (mapping, its labels())
        self._reverse = False             # in effect; survives reconnects and new mappings
        self._settle = Settle()           # the slider's journal filter; .stable: kept while it cannot be read
        self._reverse_pending = False
        self._level = None                # S4.6.7: the last smoothing level read (None: the slider is in charge)
        self._level_noted = None          # ... the last one journaled (a reconnect does not journal it again)
        self._noted = set()               # device GUIDs whose ignored entries were noted
        self._aux_values = {}             # S8.1: levels / analog functions -> last share (kept while unreadable)
        self._aux_settle = {}             # S8.1: analog function -> Settle (journal once per settle)
        self._aux_primed = set()          # S8.1: analog functions whose first settled value was taken (not journaled)
        self._screen = {}                 # S10 U6: REVERSE / SMOOTHING_SWITCH chosen by a window action
        self._physical = {}               # ... the remote's own value at the last read (a change ends the choice)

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
            aux, values = dict(self._last.aux or {}), dict(self._last.aux_values or {})
            m = self._mapping
            for name in list(aux):        # review S8.1: nobody holds a hold function on a lost joystick
                if m is not None and name in m.aux and m.button_mode(name) == 'hold':
                    aux[name] = self._toggles[name] = False
                    if name in values:
                        values[name] = 0.0
            self._last = dataclasses.replace(self._last, throttle=0.0, steering=0.0, deadman=False,
                                             connected=False, throttle_blocked=BLOCK_DISCONNECTED,
                                             steering_blocked=BLOCK_DISCONNECTED, aux=aux, aux_values=values)

    def on_state(self, state):
        with self._lock:
            self._last = self._compute(state)

    def _switch_on(self, sw, state):
        if sw is None:
            return None
        position = sw.source.position(state)
        return None if position is None else position in sw.on

    def _button(self, m, key, state):
        """Update a toggle / hold aux function from this read; returns its state.
        The first read after a connect only records the position, so a reconnect never flips a toggle."""
        sw = m.switch(key)
        state_before = self._toggles.get(key, False)
        on = None if sw is None else self._switch_on(sw, state)
        if on is None:                                     # not mapped, or the device has no such control
            if sw is not None and m.button_mode(key) == 'hold':
                self._toggles[key] = False                 # review S8.1: an unreadable hold control is released
                return False
            return state_before
        prev = self._pressed_prev.get(key)
        self._pressed_prev[key] = on
        if m.button_mode(key) == 'hold':
            new = on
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
                                disarm_requests=self._disarm_requests, reverse=self._reverse,
                                reverse_pending=self._reverse_pending,
                                camera_swapped=self._toggles.get(CAMERA_SWAP, False),
                                camera_swap_requests=self._camera_swap_requests)
        # arm: requests on edges only; ON at the first read needs a reset. DISARM is the stop (S4.6.3): an
        # ON -> OFF edge blocks both sticks at once; an ARM edge lifts the block, the sticks then pass zero
        arm = self._switch_on(m.arm, state)
        if arm is not None:
            if self._arm_prev is None:
                self._needs_reset = arm
            elif arm and not self._arm_prev and not self._needs_reset:
                self._arm_requests += 1
                self._requests.append(Request('arm', state.t, _source(m, 'arm', self._labels_of(m))))
                self._stop = None
                self._hold, self._steer_hold = HOLD_ARM, HOLD_STEER_ARM
            elif not arm and self._arm_prev:          # disarm on every ON -> OFF edge, reset or not
                self._disarm_requests += 1
                self._requests.append(Request('disarm', state.t, _source(m, 'arm', self._labels_of(m))))
                self._stop = BLOCK_DISARMED
            if not arm:
                self._needs_reset = False
            self._arm_prev = arm
        elif self._stop is not None:
            # no arm control to wait for (not mapped, or the device lacks it): the block goes, the sticks
            # still pass zero (the robot can only be re-armed from elsewhere, e.g. a GCS)
            self._stop = None
            self._hold, self._steer_hold = HOLD_ARM, HOLD_STEER_ARM
        aux = {}
        for name in m.aux:
            before = self._toggles.get(name, False)
            was_pressed = self._pressed_prev.get(name)
            aux[name] = self._button(m, name, state)
            if name == CAMERA_SWAP and was_pressed is False and self._pressed_prev.get(name):
                self._camera_swap_requests += 1
                self._requests.append(Request(CAMERA_SWAP_REQUEST, state.t,
                                              _source(m, CAMERA_SWAP, self._labels_of(m))))
            elif name not in BUILTIN_AUX and aux[name] != before:      # S8.1: a user function changed
                self._requests.append(Request(AUX, state.t, _source(m, name, self._labels_of(m)),
                                              '{} {}'.format(name, 'ON' if aux[name] else 'off')))
        aux_values = self._user_aux(m, state, aux)
        # analog
        def analog(am, scale, force_expo=None):
            if am is None:
                return None
            raw = am.source.value(state)
            if raw is None:
                return None
            cal = m.calibration.get(str(am.source.index)) if am.source.kind == 'axis' else None
            return shape(raw, am, cal, s.dead_zone, s.expo, scale, force_expo)
        level = self._read_level(m, state)
        smoothing = None if level is not None else self._read_smoothing(m, state)
        if level is not None:
            expo = s.expo_levels[level]
        else:
            expo = None if smoothing is None else smoothing * s.expo_max
        throttle = analog(m.throttle, s.throttle_scale, None if expo is None else expo * s.expo_throttle_factor)
        steering = analog(m.steering, s.steering_scale,
                          None if expo is None else expo * s.expo_steering_factor) or 0.0
        # not mapped (a device / mapping without it): kept as it is, never changed behind the operator's back
        wanted = self._with_screen(REVERSE, aux.get(REVERSE), self._reverse,
                                   toggle=REVERSE in m.aux and m.button_mode(REVERSE) == 'toggle')
        self._update_reverse(m, wanted, not throttle and not steering, state.t)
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
            blocked = self._stop or blocked or self._hold
            if blocked:
                throttle = 0.0
        self._deadman_prev = deadman
        if steering == 0.0 and self._steer_hold is not None:
            self._steer_hold = None
        steering_blocked = self._stop or self._steer_hold
        if steering_blocked:
            steering = 0.0
        if self._reverse_pending:
            throttle, steering = 0.0, 0.0
            blocked = blocked or BLOCK_REVERSE
            steering_blocked = steering_blocked or BLOCK_REVERSE
        return ControlInput(t=state.t, throttle=throttle, steering=steering, throttle_blocked=blocked,
                            steering_blocked=steering_blocked,
                            arm_switch=bool(arm), arm_switch_needs_reset=bool(self._needs_reset),
                            arm_unusable=arm is None, reverse=self._reverse,
                            reverse_pending=self._reverse_pending, smoothing=smoothing,
                            smoothing_level=level, expo=expo,
                            arm_requests=self._arm_requests, disarm_requests=self._disarm_requests,
                            deadman=deadman, aux=aux, aux_values=aux_values,
                            aux_kinds={n: m.aux_kind(n) for n in aux_values},
                            camera_swapped=self._toggles.get(CAMERA_SWAP, False),
                            camera_swap_requests=self._camera_swap_requests, labels=self._labels_of(m),
                            connected=self._connected, device=device)

    def _user_aux(self, m, state, aux):
        """S8.1: {name: share 0..1} of every aux function: switches from `aux`, levels and sliders read here
        (journaled on change; a slider once per settle). Lock held."""
        values = {name: 1.0 if on else 0.0 for name, on in aux.items()}
        for name, lm in m.aux_levels.items():
            level, before = lm.level(state), self._aux_values.get(name)
            if level is None:
                values[name] = before if before is not None else 0.0
                continue
            value = level / (lm.count() - 1)
            if before is not None and value != before:
                self._requests.append(Request(AUX, state.t, _source(m, name, self._labels_of(m)),
                                              '{}: рівень {} з {}'.format(name, level + 1, lm.count())))
            values[name] = self._aux_values[name] = value
        for name, am in m.aux_analog.items():
            raw = am.source.value(state)
            if raw is None:
                values[name] = self._aux_values.get(name, 0.0)
                continue
            cal = m.calibration.get(str(am.source.index)) if am.source.kind == 'axis' else None
            plain = dataclasses.replace(am, dead_zone=0.0, expo=0.0, scale=1.0)
            value = max(0.0, min(1.0, (shape(raw, plain, cal, 0.0, 0.0, 1.0) + 1.0) / 2.0))
            settled = self._aux_settle.setdefault(name, Settle()).update(value, state.t)
            if settled is not None and name not in self._aux_primed:
                self._aux_primed.add(name)                 # the first settled value is the slider's start, not a move
            elif settled is not None:
                self._requests.append(Request(AUX, state.t, _source(m, name, self._labels_of(m)),
                                              '{} {:.0f} %'.format(name, settled * 100)))
            values[name] = self._aux_values[name] = value
        return values

    def _read_level(self, m, state):
        """S4.6.7: the SB level, applied at once and journaled when it differs from the last journaled one;
        without a readable switch the last level (None once a slider was read). Lock held."""
        lm = m.smoothing_switch
        level = self._with_screen(SMOOTHING_SWITCH, None if lm is None else lm.level(state), None)
        if level is None:
            if m.smoothing is not None and m.smoothing.source.value(state) is not None:
                self._level = self._level_noted = None   # a slider is read: it is in charge from now on
            return self._level
        self._level = level
        if level != self._level_noted:
            self._level_noted = level
            text = smoothing_level_text(level, self.settings.expo_levels[level])
            self._requests.append(Request(SMOOTHING, state.t, _source(m, SMOOTHING_SWITCH, self._labels_of(m)),
                                          LEVEL_NOTE.format(text)))
        return level

    def _read_smoothing(self, m, state):
        """S4.6.5: the slider as 0..1 (live), journaled once per settle; without it the last settled value
        (None until it was read: the settings' expo applies). Lock held."""
        am = m.smoothing
        raw = None if am is None else am.source.value(state)
        if raw is None:
            return self._settle.stable
        cal = m.calibration.get(str(am.source.index)) if am.source.kind == 'axis' else None
        plain = dataclasses.replace(am, dead_zone=0.0, expo=0.0, scale=1.0)   # the file's values do not apply
        value = (shape(raw, plain, cal, 0.0, 0.0, 1.0) + 1.0) / 2.0
        settled = self._settle.update(value, state.t)
        if settled is not None:
            self._requests.append(Request(SMOOTHING, state.t, _source(m, SMOOTHING, self._labels_of(m)),
                                          SMOOTHING_NOTE.format(settled * 100)))
        return value

    def _update_reverse(self, m, wanted, centred, t):
        """S4.6.4: a reverse change applies only with throttle AND steering in the dead zone (lock held)."""
        source = _source(m, REVERSE, self._labels_of(m))
        if wanted == self._reverse:
            if self._reverse_pending:                     # switched back before the sticks were centred
                self._reverse_pending = False
                self._requests.append(Request(NOTE_OPERATOR, t, source, REVERSE_CANCELLED_NOTE))
            return
        if centred:
            self._reverse, self._reverse_pending = wanted, False
            self._requests.append(Request(REVERSE, t, source, REVERSE_ON_NOTE if wanted else REVERSE_OFF_NOTE))
        elif not self._reverse_pending:
            self._reverse_pending = True
            self._requests.append(Request(NOTE_OPERATOR, t, source, BLOCK_REVERSE))

    def _labels_of(self, m):
        """m.labels(), built once per mapping object (every read would rebuild it under the lock)."""
        if self._labels_cache[0] is not m:
            self._labels_cache = (m, m.labels())
        return self._labels_cache[1]

    def _with_screen(self, key, physical, default, toggle=False):
        """S10 U6: the window's choice while the remote's own control stays where it was; moving it ends the choice
        (the remote wins). A toggle button's press inverts what is in effect. An unreadable reading (None) changes
        nothing. Lock held."""
        if physical is None:
            return self._screen.get(key, default)
        before = self._physical.get(key, physical)
        self._physical[key] = physical
        if key in self._screen:
            if physical == before:
                return self._screen[key]
            if toggle:                        # a press of the toggle: the opposite of the window's choice
                self._screen[key] = not self._screen[key]
                return self._screen[key]
            self._screen.pop(key)
        return physical

    # -- any thread --------------------------------------------------------------------------------
    def screen_reverse(self, wanted, source):
        """S10 U6: reverse on / off from a window action; applied by the next read as the SD switch would be
        (only with both sticks in the dead zone, S4.6.4). Holds until the remote's reverse control moves."""
        with self._lock:
            self._screen[REVERSE] = bool(wanted)
            self._requests.append(Request(NOTE_OPERATOR, time.perf_counter(), source,
                                          'реверс: {} (з вікна)'.format('увімкнути' if wanted else 'вимкнути')))
            return self._reverse

    def screen_smoothing(self, level, source):
        """S10 U6: the smoothing level 0 off / 1 medium / 2 strong from a window action, as the SB switch; holds
        until the SB switch moves. Refused (False) when a slider without the SB switch is in charge."""
        level = int(level)
        if not 0 <= level < len(self.settings.expo_levels):
            raise ValueError('рівень згладжування 0..{}'.format(len(self.settings.expo_levels) - 1))
        with self._lock:
            m = self._mapping
            if m is not None and m.smoothing_switch is None and m.smoothing is not None:
                return False
            self._screen[SMOOTHING_SWITCH] = level
            self._level = self._level_noted = level
            self._requests.append(Request(SMOOTHING, time.perf_counter(), source, LEVEL_NOTE.format(
                smoothing_level_text(level, self.settings.expo_levels[level]))))
            return True

    def software_stop(self, source=KEYBOARD):
        """The software stop (S4.6.3: the console's Space key, the UI STOP button later), at once, also while the
        joystick is unplugged: a 'stop' request (teleop: neutral + DISARM) and both sticks blocked. Not latched:
        driving again needs the arm switch OFF -> ON (if it is ON now, it must go OFF first). Returns the new
        snapshot."""
        now = time.perf_counter()
        with self._lock:
            self._disarm_requests += 1
            self._requests.append(Request(STOP, now, source, STOP_NOTE))
            self._stop = BLOCK_STOPPED
            self._needs_reset = bool(self._arm_prev)
            self._last = dataclasses.replace(self._last, throttle=0.0, steering=0.0, throttle_blocked=BLOCK_STOPPED,
                                             steering_blocked=BLOCK_STOPPED,
                                             arm_switch_needs_reset=self._needs_reset,
                                             disarm_requests=self._disarm_requests)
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
