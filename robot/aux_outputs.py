"""User functions, the robot side (S8.1): where a function named by the user («лампа», «сирена») goes on the robot.

    out = parse_output('лампа', ['rc', '9', '1100', '1900'])      # AuxOutput, ValueError in Ukrainian
    check_output(out, drive_mapping, params)                       # refuses the drive / ARM / mode / motor channels
    store = AuxOutputStore(folder)                                 # aux_outputs.json: {robot key: {name: output}}
    out.value(share)                                               # PWM / relay 0-1 / command params for 0..1

The control side (which button / switch / slider on the radio) belongs to the joystick (robot.control_input,
DeviceMapping.aux / aux_levels / aux_analog); a function exists by its name on both sides, either side may be missing
(a control without an output on this robot is ignored, «не налаштовано на цьому роботі»; an output without a control
is used only by `robot_aux check`).

Output types:
- rc N: an RC channel (1..16) in RC_CHANNELS_OVERRIDE, PWM per state (2 values: off / on; 3: levels) or a range
  (analog). For an output that copies RCINn (robot1's pass-through) or an RCn_OPTION function the autopilot runs.
- servo N: MAV_CMD_DO_SET_SERVO (183) on output N (1..16), PWM per state or a range.
- relay N: MAV_CMD_DO_SET_RELAY (181), relay instance N (0..15), on / off only.
- command: any COMMAND_LONG id with 7 params per state (advanced, for custom firmware).
A control's state is a share 0..1 (robot.control_input.ControlInput.aux_values): a discrete output takes the value
nearest to it (share * (n - 1), rounded half up), an analog one interpolates.

Each output keeps: verified (stand-checked by `robot_aux check`; S8.0: unchecked works, marked «не перевірено»),
when_disarmed (sent while not armed; default yes: a light works while parked), on_link_loss (what we expect the robot
to do when our commands stop: informational, robot.aux_functions.link_loss_text), startup (a share sent at connect,
None = leave the robot as it is), stop_off (STOP / DISARM puts it to its off state; default no: a light stays on).

Stored next to rc_mapping.json in its own file, keyed by the same robot identity (sysid + board uid): the drive mapping
file keeps its format (an older program reads it unchanged) and a function is checked and copied on its own.
"""
import dataclasses
import json
import math
import os
import re

from robot.link import _RateLimitedLog
from robot.settings import default_robot_settings_dir

AUX_FILE = 'aux_outputs.json'
TYPES = ('rc', 'servo', 'relay', 'command')
TYPE_TEXT = {'rc': 'канал RC', 'servo': 'вихід (DO_SET_SERVO)', 'relay': 'реле (DO_SET_RELAY)',
             'command': 'команда (COMMAND_LONG)'}
NUMBER_RANGE = {'rc': (1, 16), 'servo': (1, 16), 'relay': (0, 15), 'command': (0, 65535)}
PWM_LIMITS = (800, 2200)
LINK_LOSS = ('', 'hold', 'off', 'trim', 'unknown')        # '' = by the output type (aux_functions.link_loss_text)
LINK_LOSS_TEXT = {'hold': 'тримає останній стан', 'off': 'вимикається', 'trim': 'іде в trim / нейтраль',
                  'unknown': 'невідомо'}
NAME_MAX = 24
NAME_RE = re.compile(r'^[\w\-.]{1,%d}$' % NAME_MAX)
RESERVED = ('throttle', 'steering', 'arm', 'deadman', 'smoothing', 'smoothing_switch', 'camera_swap', 'reverse')
SOURCE_TEXT = {'user': 'задано вручну', 'copied': 'скопійовано'}
# ArduPilot RCn_OPTION values (RC_Channel.h 4.7.3) that arm, stop the motors or change the mode: never an aux
# function's channel by default (a lamp's PWM there would disarm the robot or switch it to HOLD)
ARM_OPTIONS = {41: 'ArmDisarm (старий)', 153: 'ArmDisarm', 154: 'ArmDisarm з AirMode', 165: 'ARM / аварійна зупинка',
               31: 'аварійна зупинка моторів (Motor Emergency Stop)', 81: 'DISARM'}
# the aux functions a channel may carry (named in Ukrainian for `robot_aux discover`): an allowlist (review S8.1):
# any other non-zero RCn_OPTION may change the mode, arm or the drive (16 AUTO, 46 RC_OVERRIDE_ENABLE, 64
# REVERSE_THROTTLE, ...) and is refused without --allow-special
RC_OPTION_TEXT = {28: 'реле 1 вмк / вимк (Relay1)', 34: 'реле 2 (Relay2)', 35: 'реле 3 (Relay3)',
                  36: 'реле 4 (Relay4)', 66: 'реле 5 (Relay5)', 67: 'реле 6 (Relay6)', 9: 'спуск камери (CameraTrigger)',
                  19: 'захват (Gripper)', 78: 'RunCam: запис', 79: 'RunCam: меню OSD', 102: 'режим камери',
                  166: 'камера: запис відео', 167: 'камера: зум', 168: 'камера: ручний фокус',
                  **{300 + i: 'скрипт Lua {} (Scripting{})'.format(i + 1, i + 1)
                                                 for i in range(8)}}
DEFAULT_RCMAP = {'RCMAP_ROLL': 1, 'RCMAP_THROTTLE': 3}   # MANUAL_CONTROL robots: the rover's own stick channels
MAV_CMD_DO_SET_RELAY, MAV_CMD_DO_SET_SERVO = 181, 183


def check_name(name):
    """A function name: 1..24 letters (Ukrainian or Latin), digits, _ - . ; no spaces."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError('назва функції — 1..{} літер, цифр, _ - . без пробілів (наприклад лампа, сирена_2), а не '
                         '{!r}'.format(NAME_MAX, name))
    if name in RESERVED:
        raise ValueError('назва {} зайнята основною функцією пульта; оберіть іншу'.format(name))
    return name


@dataclasses.dataclass(frozen=True)
class AuxOutput:
    name: str
    type: str                     # rc / servo / relay / command
    number: int                   # RC channel / servo output / relay instance / command id
    values: tuple = ()            # rc / servo: PWM per state (2 or 3), or (min, max) when analog
    analog: bool = False
    params: tuple = ()            # command: per state a tuple of 7 floats
    verified: bool = False
    when_disarmed: bool = True
    on_link_loss: str = ''
    startup: float = None         # share 0..1 sent at connect; None = leave the robot's state
    stop_off: bool = False
    source: str = 'user'          # user / copied
    copied_from: str = ''
    special: bool = False         # S8.5 review: saved with --allow-special (teleop sends it despite check_output)

    def states(self):
        """Discrete states (2 or 3), or None for analog."""
        if self.analog:
            return None
        if self.type == 'relay':
            return 2
        return len(self.params) if self.type == 'command' else len(self.values)

    def validate(self):
        check_name(self.name)
        if self.type not in TYPES:
            raise ValueError('тип виходу має бути одним з {}, а не {!r}'.format(', '.join(TYPES), self.type))
        lo, hi = NUMBER_RANGE[self.type]
        if not isinstance(self.number, int) or not lo <= self.number <= hi:
            what = {'rc': 'канал RC', 'servo': 'вихід', 'relay': 'реле', 'command': 'номер команди'}[self.type]
            raise ValueError('{}: {} має бути {}..{}, а не {}'.format(self.name, what, lo, hi, self.number))
        if self.type in ('rc', 'servo'):
            if len(self.values) not in ((2,) if self.analog else (2, 3)):
                raise ValueError('{}: потрібно {} значення PWM, а задано {}'.format(
                    self.name, '2 (мін і макс)' if self.analog else '2 (вимк / увімк) або 3 (рівні)', len(self.values)))
            for v in self.values:
                if not PWM_LIMITS[0] <= v <= PWM_LIMITS[1]:
                    raise ValueError('{}: PWM {} поза {}..{} мкс'.format(self.name, v, *PWM_LIMITS))
            if self.analog and self.values[0] == self.values[1]:
                raise ValueError('{}: мін і макс PWM однакові'.format(self.name))
        elif self.values:
            raise ValueError('{}: {} не має значень PWM (relay — лише вмк / вимк, command — параметри)'.format(
                self.name, self.type))
        if self.type == 'relay' and self.analog:
            raise ValueError('{}: реле лише вмикається / вимикається, плавно (analog) — ні'.format(self.name))
        if self.type == 'command':
            if self.analog:
                raise ValueError('{}: команда не має плавного значення (analog)'.format(self.name))
            if len(self.params) not in (2, 3) or any(len(p) != 7 for p in self.params):
                raise ValueError('{}: команда потребує 2 або 3 наборів по 7 параметрів'.format(self.name))
        elif self.params:
            raise ValueError('{}: параметри команди лише для type command'.format(self.name))
        if self.on_link_loss not in LINK_LOSS:
            raise ValueError('{}: on_link_loss має бути одним з {}'.format(self.name, ', '.join(x for x in LINK_LOSS
                                                                                                 if x)))
        if self.startup is not None and not (isinstance(self.startup, (int, float)) and 0 <= self.startup <= 1):
            raise ValueError('{}: startup має бути 0..1'.format(self.name))
        return self

    def index(self, share):
        """The discrete state for a share 0..1 (half up), or None for analog."""
        n = self.states()
        if n is None:
            return None
        return int(math.floor(_share(share) * (n - 1) + 0.5))

    def value(self, share):
        """What to send for a share 0..1: PWM (rc / servo), 0 / 1 (relay), 7 params (command)."""
        if self.analog:
            lo, hi = self.values
            return int(math.floor(lo + _share(share) * (hi - lo) + 0.5))
        i = self.index(share)
        if self.type == 'relay':
            return i
        if self.type == 'command':
            return self.params[i]
        return self.values[i]

    def off(self):
        return self.value(0.0)

    def describe(self):
        """«rc 9: 1100 / 1900 мкс», «servo 10: 1000..2000 мкс (плавно)», «relay 0», «команда 31010 (2 стани)»."""
        if self.type == 'relay':
            return 'relay {}'.format(self.number)
        if self.type == 'command':
            return 'команда {} ({} стани)'.format(self.number, len(self.params))
        if self.analog:
            return '{} {}: {}..{} мкс (плавно)'.format(self.type, self.number, *self.values)
        return '{} {}: {} мкс'.format(self.type, self.number, ' / '.join(str(v) for v in self.values))

    def origin(self):
        source = SOURCE_TEXT.get(self.source, self.source)
        if self.copied_from:
            source += ' з ' + self.copied_from
        return '{}, {}'.format(source, 'перевірено на підставці' if self.verified else 'не перевірено')

    def to_json(self):
        data = {'type': self.type, 'number': self.number, 'verified': self.verified,
                'when_disarmed': self.when_disarmed, 'stop_off': self.stop_off, 'source': self.source}
        if self.values:
            data['values'] = list(self.values)
        if self.analog:
            data['analog'] = True
        if self.params:
            data['params'] = [list(p) for p in self.params]
        if self.on_link_loss:
            data['on_link_loss'] = self.on_link_loss
        if self.startup is not None:
            data['startup'] = self.startup
        if self.copied_from:
            data['copied_from'] = self.copied_from
        if self.special:
            data['special'] = True
        return data

    @classmethod
    def from_json(cls, name, data):
        startup = data.get('startup')
        return cls(str(name), str(data['type']), int(data['number']), tuple(int(v) for v in data.get('values', ())),
                   bool(data.get('analog', False)),
                   tuple(tuple(float(x) for x in p) for p in data.get('params', ())),
                   bool(data.get('verified', False)), bool(data.get('when_disarmed', True)),
                   str(data.get('on_link_loss', '') or ''), None if startup is None else float(startup),
                   bool(data.get('stop_off', False)), str(data.get('source', 'user')),
                   str(data.get('copied_from') or ''), bool(data.get('special', False))).validate()


def _share(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, value)) if math.isfinite(value) else 0.0


def _ints(words, what):
    try:
        return [int(w) for w in words]
    except ValueError:
        raise ValueError('{}: потрібні цілі числа, а задано {}'.format(what, ' '.join(words))) from None


def _params(text):
    try:
        values = [float(x) for x in text.split(',') if x.strip() != '']
    except ValueError:
        raise ValueError('параметри команди — до 7 чисел через кому, а не {!r}'.format(text)) from None
    if len(values) > 7:
        raise ValueError('параметри команди — до 7 чисел, а задано {}'.format(len(values)))
    return tuple(values + [0.0] * (7 - len(values)))


def parse_output(name, words, kind=None, **options):
    """An AuxOutput from the CLI words after the name: `rc 9 1100 1900`, `rc 10 1100 1500 1900`, `servo 10 1000
    2000` (kind analog: a range), `relay 0`, `command 31010 0,0 1,0`. kind: toggle / hold / levels / analog (only
    analog changes the output: a range instead of states). options: AuxOutput fields (verified, stop_off, ...).
    ValueError in Ukrainian."""
    check_name(name)
    if not words or words[0] not in TYPES:
        raise ValueError('тип виходу — {}, а не {!r}'.format(' | '.join(TYPES), words[0] if words else ''))
    kind_type, rest = words[0], list(words[1:])
    if not rest:
        raise ValueError('{}: після {} потрібен номер'.format(name, kind_type))
    if kind_type == 'command':
        try:
            number = int(rest[0])
        except ValueError:
            raise ValueError('{}: номер команди має бути числом, а не {!r}'.format(name, rest[0])) from None
    else:
        number = _ints(rest[:1], '{}: номер'.format(name))[0]
    analog = kind == 'analog'
    values, params = (), ()
    if kind_type in ('rc', 'servo'):
        if not rest[1:]:
            raise ValueError('{}: потрібні значення PWM, наприклад {} {} 1100 1900'.format(name, kind_type, number))
        values = tuple(_ints(rest[1:], '{}: PWM'.format(name)))
    elif kind_type == 'relay':
        if rest[1:]:
            raise ValueError('{}: relay {} не має значень PWM (лише вмк / вимк)'.format(name, number))
    else:
        params = tuple(_params(p) for p in rest[1:])
    return AuxOutput(name, kind_type, number, values, analog, params, **options).validate()


def compatible(kind, output):
    """None when a control of `kind` (toggle / hold / levels / analog) can drive `output`, else why not (Ukrainian)."""
    if output.type == 'relay' and kind in ('levels', 'analog'):
        return 'реле лише вмикається / вимикається: потрібна кнопка (toggle) або утримання (hold), а не {}'.format(
            'рівні' if kind == 'levels' else 'повзунок')
    if output.type == 'command' and kind == 'analog':
        return 'команда не має плавного значення: потрібна кнопка, утримання або перемикач'
    return None


def _special(rc, params, method):
    """Why RC channel `rc` must not carry a function, or None (ARM option, MODE_CH, a MANUAL_CONTROL stick)."""
    option = int(params.get('RC{}_OPTION'.format(rc), 0) or 0)
    if option in ARM_OPTIONS:
        return 'RC{}_OPTION {} ({}): канал ARM / DISARM; сигнал на ньому озброїть або роззброїть робота'.format(
            rc, option, ARM_OPTIONS[option])
    if option and option not in RC_OPTION_TEXT:
        return ('RC{}_OPTION {}: функція автопілота не з переліку для пристроїв (реле, камера, захват, скрипт); сигнал '
                'на ньому може змінити режим, ARM або керування робота'.format(rc, option))
    if int(params.get('MODE_CH', 0) or 0) == rc:
        return 'MODE_CH {}: канал перемикання режимів; сигнал на ньому змінить режим робота'.format(rc)
    if method == 'manual_control':
        for name, default in DEFAULT_RCMAP.items():
            if int(params.get(name, default) or default) == rc:
                return '{} {}: канал стіка ровера (MANUAL_CONTROL); канал зайнятий керуванням'.format(name, rc)
    return None


def check_output(output, drive=None, params=None, allow_special=False, method=None):
    """[warnings] when `output` may be used on this robot, ValueError (Ukrainian) otherwise. Refused: an rc channel
    of the drive mapping (RcMapping), an ARM / motor stop channel (RCn_OPTION ARM_OPTIONS), any other RCn_OPTION not in
    RC_OPTION_TEXT (mode, drive), MODE_CH, on a MANUAL_CONTROL
    robot its stick channels (RCMAP_ROLL / RCMAP_THROTTLE); a servo output with any SERVOn_FUNCTION but 0 (a motor
    26 / 70 / 73 / 74, a copy of a drive channel, anything else: MAV_CMD_DO_SET_SERVO takes any output over until a
    reboot, measured on SITL 4.7.3). allow_special (--allow-special): allowed, with a warning."""
    params = params or {}
    drive_rc = {c.rc for c in drive.channels} if drive is not None else set()
    why = None
    if output.type == 'rc':
        if output.number in drive_rc:
            why = 'RC{}: канал зайнятий керуванням (мапінг каналів RC: {})'.format(output.number, drive.describe())
        else:
            why = _special(output.number, params, method)
    elif output.type == 'servo':
        from robot import vehicle_config as vc
        function = params.get('SERVO{}_FUNCTION'.format(output.number))
        function = int(function) if function is not None else None
        rc = None
        if function == vc.FUNC_RC_PASSTHRU:
            rc = output.number
        elif function is not None and vc.FUNC_RCIN1 <= function < vc.FUNC_RCIN1 + vc.N_RC:
            rc = function - vc.FUNC_RCIN1 + 1
        elif function is not None and vc.FUNC_RCIN1_SCALED <= function < vc.FUNC_RCIN1_SCALED + vc.N_RC:
            rc = function - vc.FUNC_RCIN1_SCALED + 1
        if function in vc.ROVER_FUNCTIONS:
            why = 'вихід {}: мотор (SERVO{}_FUNCTION {} {})'.format(output.number, output.number, function,
                                                                    vc.ROVER_FUNCTIONS[function])
        elif rc is not None and rc in drive_rc:
            why = 'вихід {}: копіює RC{}, канал зайнятий керуванням'.format(output.number, rc)
        elif function:
            why = 'вихід {}: зайнятий (SERVO{}_FUNCTION {})'.format(output.number, output.number, function)
        if why:                    # measured on ArduPilot 4.7.3 SITL (S8.6): no refusal, no release but a reboot
            why += ('; DO_SET_SERVO перехоплює будь-який вихід до перезавантаження робота (для servo — лише вільний '
                    'вихід, SERVO{}_FUNCTION 0)'.format(output.number))
    if why is None:
        return []
    if not allow_special:
        raise ValueError('{}. Не використовую; якщо ви певні — --allow-special'.format(why))
    return ['Увага, {}: {} (дозволено --allow-special)'.format(output.name, why)]


DEFAULT_OVERRIDE_TIME_S = 3.0    # ArduPilot RC_OVERRIDE_TIME default
RELAY_OPTIONS = {28: 0, 34: 1, 35: 2, 36: 3, 66: 4, 67: 5}     # RCn_OPTION Relay1..6 -> relay instance


def relay_switch(instance, params):
    """(rc, option) of an RC channel whose RCn_OPTION switches relay `instance` (0-based), or None."""
    for rc in range(1, 17):
        option = int((params or {}).get('RC{}_OPTION'.format(rc), 0) or 0)
        if RELAY_OPTIONS.get(option) == instance:
            return rc, option
    return None


def audit_channels(outputs, drive):
    """S8.5 review: the rc channels of the user functions the link-loss audit may leave out: never a channel of the
    drive mapping, and none at all while the drive mapping is unknown (a wheel would then look safe)."""
    if drive is None:
        return set()
    drive_rc = {c.rc for c in drive.channels}
    return {o.number for o in (outputs or {}).values() if o.type == 'rc' and o.number not in drive_rc}


def usable(outputs, drive, params, method):
    """S8.5 review: ({name: AuxOutput} teleop may send, [(name, why)] refused now). check_output again against the
    robot as it is now (a hand edit, a robot changed since `add`); one saved with --allow-special passes."""
    ok, refused = {}, []
    for name, output in (outputs or {}).items():
        try:
            check_output(output, drive, params, allow_special=output.special, method=method)
        except ValueError as exc:
            refused.append((name, str(exc)))
            continue
        ok[name] = output
    return ok, refused


def link_loss(output, params=None, receiver=None):
    """(code, text): what the robot does with this function when our link goes silent (S8.5), from the output type
    and the parameters; receiver True / False / None = an RC receiver gives pulses / none / not known. Never claims
    that the program turns anything off: after a cut nothing of ours reaches the robot. Codes: hold, receiver,
    unknown. Measured on SITL (docs/robot_params.md «Додаткові функції»)."""
    params = params or {}
    note = ''
    if output.on_link_loss:
        note = '; ваша оцінка: ' + LINK_LOSS_TEXT[output.on_link_loss]
    override = params.get('RC_OVERRIDE_TIME', DEFAULT_OVERRIDE_TIME_S)
    override = DEFAULT_OVERRIDE_TIME_S if override is None else float(override)
    if output.type == 'relay':
        switch = relay_switch(output.number, params)
        if switch is not None:     # review S8.5: measured on SITL, the RC switch takes the relay back
            return 'receiver', ('з приймачем — як перемикач RC{} (RC{}_OPTION {}) через RC_OVERRIDE_TIME, без '
                                'приймача — останній стан{}'.format(switch[0], switch[0], switch[1], note))
    if output.type == 'rc':
        if override == 0:          # review S8.5: overrides disabled: the program never drove it
            return 'unknown', ('RC_OVERRIDE_TIME 0: автопілот ігнорує RC override програми — функцію програма не '
                               'вмикала й не вимикає{}'.format(note))
        if override < 0:
            return 'hold', 'тримає останній стан (RC_OVERRIDE_TIME {:g}: перевизначення не спливає){}'.format(
                override, note)
        after = 'через {:g} с (RC_OVERRIDE_TIME) '.format(override)
        if receiver is True:
            return 'receiver', after + 'канал повертається до приймача: стан його перемикача{}'.format(note)
        if receiver is False:
            return 'hold', after + 'без приймача тримає останній стан{}'.format(note)
        return 'hold', (after + 'з приймачем — стан його перемикача, без приймача — останній стан{}'.format(note))
    if output.type in ('servo', 'relay'):
        return 'hold', 'тримає останній стан, доки робот не отримає іншу команду або не перезавантажиться{}'.format(
            note)
    return 'unknown', 'невідомо: залежить від команди {}{}'.format(output.number, note)


def link_loss_lines(outputs, params=None, receiver=None):
    """S8.5: the audit's block for the user functions ({name: AuxOutput}); [] without functions."""
    if not outputs:
        return []
    lines = ['Додаткові функції при обриві зв’язку (після обриву програма нічого не надсилає, вимкнути їх не може):']
    for name, output in sorted(outputs.items()):
        lines.append('  {} ({}): {}'.format(name, output.describe(), link_loss(output, params, receiver)[1]))
    return lines


class AuxOutputStore:
    """{robot key: {function name: output JSON}} in aux_outputs.json in the robot settings folder; editable by hand."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), AUX_FILE)
        self._errors = _RateLimitedLog('aux outputs: ')

    def _all(self, for_write=False):
        """The file's dict; {} when missing. Unreadable / not a dict: {} for reading (logged), ValueError (Ukrainian)
        for writing: one typo in a hand edit must never wipe the other robots' functions (review S8.1)."""
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError('not a JSON object')
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self._errors('load', 'aux output file %s unreadable: %s', self.path, exc)
            if for_write:
                raise ValueError('файл {} не прочитано ({}): виправте або перейменуйте його; нічого не записано'
                                 .format(self.path, exc)) from None
            return {}

    def _robot(self, data, key):
        entries = data.get(key)
        if not isinstance(entries, dict):
            entries = data[key] = {}
        return entries

    def keys(self):
        return list(self._all())

    def load(self, key):
        """{name: AuxOutput} of the robot; a bad entry is skipped (logged), never half-used."""
        out = {}
        entries = self._all().get(key)
        for name, entry in (entries.items() if isinstance(entries, dict) else ()):
            try:
                out[name] = AuxOutput.from_json(name, entry)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self._errors('entry', 'aux output %s of %s in %s ignored: %s', name, key, self.path, exc)
        return out

    def save(self, key, output):
        output.validate()
        data = self._all(for_write=True)
        self._robot(data, key)[output.name] = output.to_json()
        self._write(data)

    def replace(self, key, outputs):
        """All functions of the robot at once ({name: AuxOutput}; empty = none)."""
        data = self._all(for_write=True)
        data[key] = {name: o.validate().to_json() for name, o in outputs.items()}
        self._write(data)

    def remove(self, key, name):
        data = self._all(for_write=True)
        entries = self._robot(data, key)
        if name not in entries:
            return False
        del entries[name]
        self._write(data)
        return True

    def _write(self, data):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)
        os.replace(tmp, self.path)
