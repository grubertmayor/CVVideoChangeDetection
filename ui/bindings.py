"""S10 U6: bindings of the program's actions to a keyboard key or a remote button, and macros (Qt-free).

    store = BindingStore()                                 # ui_bindings.json in the robot settings folder (this PC)
    store.save([Binding('key:F2', 'press', 'detector.toggle')])
    problem, warnings = check(binding, bindings, joy_used={'B5': 'arm'}, window_keys={'key:R': 'Готовність'})
    tracker = PressTracker(); tracker.feed('key:F2', True, t) -> [('press', 'key:F2')]; tracker.tick(t)
    macros = macros_from_json(data)                        # a profile's 'macros' (per robot)

Where they are kept, and why:
- bindings: per PC, next to the joystick mapping (robot settings folder): a binding names a key of THIS keyboard or a
  button of THE REMOTE ATTACHED HERE, exactly what the joystick mapping describes; the same robot driven from another
  PC with another remote needs other buttons;
- macros: per robot profile (robot_profiles.json): a macro says what to do with THIS robot (its cameras, its
  functions: «лампа», «сирена»), which another robot may not have.

Kinds: press (each press, at once), hold (start on press, end on release: a function is on while held), long (held
for LONG_PRESS_S), double (two presses within DOUBLE_PRESS_S). Space and Pause (STOP) and the remote's ARM switch are
fixed: never bound. Actions never give throttle, steering or ARM and never change the robot's parameters (the catalog
has no such action).
"""
import dataclasses
import json
import logging
import os

from robot.settings import default_robot_settings_dir

log = logging.getLogger(__name__)

BINDINGS_FILE = 'ui_bindings.json'
FORMAT_VERSION = 1
KINDS = ('press', 'hold', 'long', 'double')
KIND_TEXT = {'press': 'натискання', 'hold': 'утримання', 'long': 'довге натискання', 'double': 'подвійне натискання'}
LONG_PRESS_S = 0.8                  # [ПРИПУЩЕННЯ] long enough not to fire on a normal press
DOUBLE_PRESS_S = 0.4                # [ПРИПУЩЕННЯ] the usual double-click interval
FIXED = {'key:Space': 'Пробіл — СТОП (закріплено)', 'key:Pause': 'Pause — СТОП глобально (закріплено)',
         'key:Escape': 'Escape — закриває діалоги'}
FIXED_JOY_FUNCTIONS = {'arm': 'SF — ARM / DISARM (закріплено)', 'throttle': 'газ', 'steering': 'кермо',
                       'deadman': 'кнопка безпеки'}
MACRO_MAX_STEPS = 50
MACRO_MAX_PAUSE_S = 60.0


@dataclasses.dataclass(frozen=True)
class Binding:
    control: str                    # 'key:F2', 'key:Ctrl+F2', 'joy:B5', 'joy:H0 up'
    kind: str                       # KINDS
    action: str                     # a catalog id ('detector.toggle', 'aux:лампа:toggle', 'macro:світло')

    def validate(self):
        if not (self.control.startswith('key:') or self.control.startswith('joy:')) or len(self.control) < 5:
            raise ValueError('орган керування: key:… або joy:…, а не {!r}'.format(self.control))
        if self.kind not in KINDS:
            raise ValueError('вид: {}, а не {!r}'.format(', '.join(KINDS), self.kind))
        if not self.action:
            raise ValueError('дію не вибрано')
        return self

    def to_json(self):
        return {'control': self.control, 'kind': self.kind, 'action': self.action}


def control_text(control):
    """'key:F2' -> 'Клавіша F2', 'joy:B5' -> 'Пульт B5'."""
    kind, _sep, name = control.partition(':')
    return '{} {}'.format('Клавіша' if kind == 'key' else 'Пульт', name)


class BindingStore:
    def __init__(self, directory=None):
        self.directory = directory or default_robot_settings_dir()
        self.path = os.path.join(self.directory, BINDINGS_FILE)
        self.warning = ''

    def load(self):
        """The bindings; a missing file is none; an unreadable file or entry is skipped with a warning."""
        self.warning = ''
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as error:
            self.warning = 'прив’язки дій не прочитано ({}): {}'.format(self.path, error)
            log.warning('%s', self.warning)
            return []
        out = []
        for item in data.get('bindings', []) if isinstance(data, dict) else []:
            try:
                out.append(Binding(str(item['control']), str(item['kind']), str(item['action'])).validate())
            except (KeyError, TypeError, ValueError) as error:
                self.warning = 'прив’язку пропущено: {}'.format(error)
                log.warning('ui bindings: entry skipped: %s', error)
        return out

    def save(self, bindings):
        os.makedirs(self.directory, exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'version': FORMAT_VERSION, 'bindings': [b.validate().to_json() for b in bindings]}, f,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


def check(binding, bindings, joy_used=None, window_keys=None, aux_controls=None):
    """(refusal or None, [warnings]) for a new binding. Refused: STOP keys, the remote's ARM / sticks, the same
    control and kind bound already. Warned: a control the program or the remote mapping uses, another kind on the
    same control, a remote control of a user function (S8)."""
    binding.validate()
    if binding.control in FIXED:
        return FIXED[binding.control], []
    warnings = []
    if binding.control.startswith('joy:'):
        function = (joy_used or {}).get(binding.control[4:])
        if function in FIXED_JOY_FUNCTIONS:
            return 'кнопка пульта {} — {}: її не можна прив’язати'.format(binding.control[4:],
                                                                         FIXED_JOY_FUNCTIONS[function]), []
        if function:
            warnings.append('{} уже має функцію пульта «{}»'.format(control_text(binding.control), function))
        aux = (aux_controls or {}).get(binding.control[4:])
        if aux:
            warnings.append('{} уже вмикає функцію робота «{}»'.format(control_text(binding.control), aux))
    elif binding.control in (window_keys or {}):
        warnings.append('{} уже робить «{}» у вікні'.format(control_text(binding.control),
                                                             window_keys[binding.control]))
    for other in bindings:
        if other.control != binding.control:
            continue
        if other.kind == binding.kind:
            return '{} ({}) уже прив’язано до «{}»'.format(control_text(binding.control), KIND_TEXT[other.kind],
                                                           other.action), []
        warnings.append('{} уже має {} → «{}»'.format(control_text(binding.control), KIND_TEXT[other.kind],
                                                      other.action))
    return None, warnings


class PressTracker:
    """Press / release of the bound controls -> the kinds that fired: [(kind, control), ...]. hold gives
    ('hold', control) on press and ('release', control) on release; press fires at once (a double press fires
    press twice and double once)."""

    def __init__(self, long_s=LONG_PRESS_S, double_s=DOUBLE_PRESS_S):
        self.long_s, self.double_s = long_s, double_s
        self._down = {}                 # control -> press time (while held)
        self._long_fired = set()
        self._last_press = {}           # control -> the last press time

    def feed(self, control, down, t):
        out = []
        if down:
            if control in self._down:   # auto-repeat of a held key
                return out
            self._down[control] = t
            out += [('press', control), ('hold', control)]
            last = self._last_press.get(control)
            if last is not None and t - last <= self.double_s:
                out.append(('double', control))
                self._last_press.pop(control, None)
            else:
                self._last_press[control] = t
        elif control in self._down:
            self._down.pop(control)
            self._long_fired.discard(control)
            out.append(('release', control))
        return out

    def held(self, control):
        return control in self._down

    def held_controls(self):
        return list(self._down)

    def tick(self, t):
        out = []
        for control, since in self._down.items():
            if control not in self._long_fired and t - since >= self.long_s:
                self._long_fired.add(control)
                out.append(('long', control))
        return out

    def release_all(self, t):
        return [event for control in list(self._down) for event in self.feed(control, False, t)]


@dataclasses.dataclass(frozen=True)
class Macro:
    name: str
    steps: tuple = ()               # (action id, pause after it in s)

    def validate(self):
        if not self.name or len(self.name) > 40:
            raise ValueError('назва макросу: 1..40 символів')
        if len(self.steps) > MACRO_MAX_STEPS:
            raise ValueError('у макросі щонайбільше {} кроків'.format(MACRO_MAX_STEPS))
        for action, pause in self.steps:
            if not action or action.startswith('macro:'):
                raise ValueError('крок макросу: дія з каталогу (не інший макрос), а не {!r}'.format(action))
            if not 0.0 <= float(pause) <= MACRO_MAX_PAUSE_S:
                raise ValueError('пауза 0..{:.0f} с'.format(MACRO_MAX_PAUSE_S))
        return self

    def to_json(self):
        return {'name': self.name, 'steps': [[a, float(p)] for a, p in self.steps]}


def macros_from_json(data):
    """A profile's 'macros' list; a bad entry is skipped with a warning (an old file has none)."""
    out = []
    for item in data or []:
        try:
            out.append(Macro(str(item['name']), tuple((str(a), float(p)) for a, p in item.get('steps', []))).validate())
        except (KeyError, TypeError, ValueError) as error:
            log.warning('profile macro skipped: %s', error)
    return tuple(out)
