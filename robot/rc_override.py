"""Control method rc_override (S6.7.2): sticks -> PWM on the robot's pass-through RC channels.

    mapping = guess_mapping(outputs, params)            # from robot.vehicle_config (S6.7.1)
    pwms = mix(mapping, throttle, steering)              # {rc: pwm}, only the mapped channels
    msg = override_message(sysid, compid, pwms)          # RC_CHANNELS_OVERRIDE, others untouched
    plan = choose_plan('auto', config, stored_mapping)   # which method teleop uses, or why it is blocked

RC_CHANNELS_OVERRIDE field semantics (ArduPilot 4.7.3 GCS_MAVLINK::handle_rc_channels_override; MAVLink spec):
channels 1-8: UINT16_MAX = ignore the field, 0 = release the channel (its override ends: back to the receiver,
or, with no receiver ever seen, the channel keeps its last value); channels 9-16: 0 or UINT16_MAX = ignore,
UINT16_MAX-1 = release; 17-18 are not used by ArduPilot. So a channel we do not drive is sent as UINT16_MAX (1-8)
or 0 (9-18): never touched. We never send a release value (0 on 1-8, UINT16_MAX-1 on 9-18) for our channels
either: stopping is trim, and a released channel could fall back to a stale value.

Mixing: tank (each channel left or right; left = throttle + steering, right = throttle - steering, clipped to
-1..1) or direct (each channel throttle or steering). A value v in -1..1 becomes trim + v * (max - trim) for
v >= 0 and trim + v * (trim - min) below, after the channel's reverse.

ESC dead band compensation (S6.8.3), per channel after the mix: deadband d (0..0.5 of the half-range, 0 = off);
v = 0 stays trim exactly, any other v becomes sign(v) * (d + (1 - d) * |v|). An ESC that only starts ~25 % off
trim (robot1: ~1600 us of 1500..1900) then turns the wheels from the first millimetres of stick, slowly, and expo
shapes the range above the band instead of pushing small sticks into it. ArduPilot copies a raw RCINn
pass-through's PWM unchanged to the output (SRV_Channel::output_ch), so the range we send is the ESC's range.
"""
import dataclasses
import json
import math
import os

from robot.link import _RateLimitedLog
from robot.mavlink_v2 import mavlink
from robot.settings import CONTROL_METHODS, default_robot_settings_dir

TANK, DIRECT = 'tank', 'direct'
ROLES = {TANK: ('left', 'right'), DIRECT: ('throttle', 'steering')}
IGNORE_1_8 = 65535               # UINT16_MAX: channels 1-8 untouched
IGNORE_9_18 = 0                  # channels 9-18 untouched
N_FIELDS = 18
PWM_LIMITS = (800, 2200)
DEFAULT_PWM = (1000, 1500, 2000)
MAPPING_FILE = 'rc_mapping.json'
MAX_DEADBAND = 0.5
CONTROL_CHOICES = CONTROL_METHODS

GUESS_NOTE = 'потрібна перевірка на підставці'
SOURCE_TEXT = {'guess': 'припущення', 'stand_test': 'перевірка на підставці', 'user': 'задано вручну',
               'copied': 'скопійовано', 'accepted': 'припущення програми, прийняте оператором',
               'params': 'з параметрів'}       # S9.3: from the robot's parameters, chosen by the operator («так»)
GUESS = 'guess'                   # the only source the program made up; every other one the operator chose (S8.0)
ROLE_TEXT = {'left': 'ліві', 'right': 'праві', 'throttle': 'газ', 'steering': 'кермо'}


@dataclasses.dataclass(frozen=True)
class ChannelMap:
    rc: int                       # 1..18
    role: str                     # left / right (tank) or throttle / steering (direct)
    pwm_min: int = DEFAULT_PWM[0]
    pwm_trim: int = DEFAULT_PWM[1]
    pwm_max: int = DEFAULT_PWM[2]
    reverse: bool = False
    moved_at: float = None        # S6.8.2: the smallest stand-test amplitude (share of the half-range) that moved it
    deadband: float = 0.0         # S6.8.3: ESC dead band, share of the half-range 0..0.5, 0 = off

    def pwm(self, value):
        """PWM for value -1..1 (NaN / inf / None -> trim), rounded, within min..max."""
        try:
            v = float(value)
        except (TypeError, ValueError):
            v = 0.0
        if not math.isfinite(v):
            v = 0.0
        v = max(-1.0, min(1.0, v)) * (-1 if self.reverse else 1)
        if v != 0 and self.deadband:
            v = math.copysign(self.deadband + (1.0 - self.deadband) * abs(v), v)
        raw = self.pwm_trim + v * ((self.pwm_max - self.pwm_trim) if v >= 0 else (self.pwm_trim - self.pwm_min))
        return int(max(self.pwm_min, min(self.pwm_max, math.floor(raw + 0.5))))


@dataclasses.dataclass(frozen=True)
class RcMapping:
    mixing: str                   # tank / direct
    channels: tuple               # ChannelMap
    verified: bool = False        # True after the stand test (S6.7.5)
    source: str = 'guess'         # guess / stand_test / user / copied (S6.10.4) / accepted (S8.0: a guess + «так»)
                                  # / params (S9.3: robot.mapping_from_params, chosen with «так»)
    copied_from: str = ''         # S6.10.4: «robot1» / a file name, for source 'copied'
    confidence: str = ''          # S9.3: висока / середня / низька for a mapping from the parameters ('' = none)

    @property
    def yaw_flips_backing(self):
        """For profiles.reverse_output's camera rule: tank mixing turns the same way at any throttle sign; a
        direct steering channel (a car-like servo) turns the other way while backing."""
        return self.mixing == DIRECT

    def validate(self):
        if self.mixing not in ROLES:
            raise ValueError('mixing must be tank or direct, got {!r}'.format(self.mixing))
        if not self.channels:
            raise ValueError('no channels')
        seen = set()
        for ch in self.channels:
            if ch.role not in ROLES[self.mixing]:
                raise ValueError('channel RC{}: role {!r} is not one of {} for {}'.format(
                    ch.rc, ch.role, ', '.join(ROLES[self.mixing]), self.mixing))
            if not 1 <= ch.rc <= N_FIELDS or ch.rc in seen:
                raise ValueError('channel RC{}: must be 1..{} and listed once'.format(ch.rc, N_FIELDS))
            seen.add(ch.rc)
            if not (isinstance(ch.deadband, (int, float)) and 0 <= ch.deadband <= MAX_DEADBAND):
                raise ValueError('channel RC{}: deadband must be 0..{}, got {!r}'.format(ch.rc, MAX_DEADBAND,
                                                                                         ch.deadband))
            if not PWM_LIMITS[0] <= ch.pwm_min < ch.pwm_trim < ch.pwm_max <= PWM_LIMITS[1]:
                raise ValueError('channel RC{}: need {} <= min < trim < max <= {}, got {} / {} / {}'.format(
                    ch.rc, PWM_LIMITS[0], PWM_LIMITS[1], ch.pwm_min, ch.pwm_trim, ch.pwm_max))
        missing = [r for r in ROLES[self.mixing] if r not in {c.role for c in self.channels}]
        if missing:
            raise ValueError('{} mixing needs a channel for {}'.format(self.mixing, ', '.join(missing)))
        return self

    def to_json(self):
        data = {'mixing': self.mixing, 'verified': self.verified, 'source': self.source,
                'channels': [dataclasses.asdict(c) for c in self.channels]}
        if self.copied_from:
            data['copied_from'] = self.copied_from
        if self.confidence:
            data['confidence'] = self.confidence
        return data

    @classmethod
    def from_json(cls, data):
        channels = tuple(ChannelMap(int(c['rc']), str(c['role']), int(c.get('pwm_min', DEFAULT_PWM[0])),
                                    int(c.get('pwm_trim', DEFAULT_PWM[1])), int(c.get('pwm_max', DEFAULT_PWM[2])),
                                    bool(c.get('reverse', False)), _share(c.get('moved_at')),
                                    float(c.get('deadband', 0.0) or 0.0))
                         for c in data['channels'])
        return cls(str(data['mixing']), channels, bool(data.get('verified', False)),
                   str(data.get('source', 'user')), str(data.get('copied_from') or ''),
                   str(data.get('confidence') or '')).validate()

    def describe(self):
        """«tank: ліві RC1, RC3; праві RC5, RC6» for the journal."""
        names = ROLE_TEXT
        parts = []
        for role in ROLES[self.mixing]:
            chans = ['RC{}{}'.format(c.rc, ' (реверс)' if c.reverse else '') for c in self.channels if c.role == role]
            parts.append('{} {}'.format(names[role], ', '.join(chans)))
        return '{}: {}'.format(self.mixing, '; '.join(parts))

    def origin(self):
        """«задано вручну, не перевірено» for the journal / robot_setup --show."""
        source = SOURCE_TEXT.get(self.source, self.source)
        if self.copied_from:
            source += ' з ' + self.copied_from
        if self.confidence:
            source += ' (впевненість {})'.format(self.confidence)
        return '{}, {}'.format(source, 'перевірено на підставці' if self.verified else 'не перевірено')

    def details(self):
        """One line per channel: «RC3 газ: 1100 / 1500 / 1900 мкс, реверс»."""
        return ['RC{} {}: {} / {} / {} мкс{}{}'.format(
            c.rc, ROLE_TEXT[c.role], c.pwm_min, c.pwm_trim, c.pwm_max, ', реверс' if c.reverse else '',
            ', колеса рушили при {:.0f} %'.format(c.moved_at * 100) if c.moved_at else '')
            + (', мертва зона {:.0f} %'.format(c.deadband * 100) if c.deadband else '') for c in self.channels]

    def deadband_text(self):
        """«мертва зона RC3 25 %, RC1 10 %» (the compensation in use) or ''."""
        on = ['RC{} {:.0f} %'.format(c.rc, c.deadband * 100) for c in self.channels if c.deadband]
        return 'мертва зона ' + ', '.join(on) if on else ''

    def hints(self):
        """«колеса рушили при: RC3 30 %, RC1 45 %» (the dead-band hint from the stand test) or ''."""
        known = ['RC{} {:.0f} %'.format(c.rc, c.moved_at * 100) for c in self.channels if c.moved_at]
        return 'колеса рушили при: ' + ', '.join(known) if known else ''


def _share(value):
    """A stored share 0..1, or None for anything else."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and 0 < value <= 1 else None


def _clip(v):
    return max(-1.0, min(1.0, v))


def _unit(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return _clip(value) if math.isfinite(value) else 0.0


def mix(mapping, throttle, steering):
    """{rc: pwm} for throttle / steering in -1..1 (pure). Tank: left = t + s, right = t - s, clipped."""
    t, s = _unit(throttle), _unit(steering)
    if mapping.mixing == TANK:
        values = {'left': _clip(t + s), 'right': _clip(t - s)}
    else:
        values = {'throttle': t, 'steering': s}
    return {c.rc: c.pwm(values[c.role]) for c in mapping.channels}


def trim_values(mapping):
    """{rc: trim} — the stop (DISARM, quit, neutral)."""
    return {c.rc: c.pwm_trim for c in mapping.channels}


def override_fields(pwms):
    """The 18 chanN_raw values: ours from pwms, every other channel untouched (UINT16_MAX on 1-8, 0 on 9-18)."""
    fields = [IGNORE_1_8] * 8 + [IGNORE_9_18] * (N_FIELDS - 8)
    for rc, pwm in pwms.items():
        if not 1 <= rc <= N_FIELDS:
            raise ValueError('RC channel must be 1..{}, got {}'.format(N_FIELDS, rc))
        if not PWM_LIMITS[0] <= pwm <= PWM_LIMITS[1]:
            raise ValueError('RC{} PWM {} outside {}..{}'.format(rc, pwm, *PWM_LIMITS))
        fields[rc - 1] = int(pwm)
    return fields


def override_message(sysid, compid, pwms):
    return mavlink.MAVLink_rc_channels_override_message(sysid, compid, *override_fields(pwms))


def _param_pwm(params, rc):
    lo, mid, hi = (params.get('RC{}_{}'.format(rc, s)) for s in ('MIN', 'TRIM', 'MAX'))
    if None in (lo, mid, hi) or not PWM_LIMITS[0] <= lo < mid < hi <= PWM_LIMITS[1]:
        return DEFAULT_PWM
    return int(lo), int(mid), int(hi)


def special_channels(params):
    """{rc: why} for RC channels that must not be driven: an RCn_OPTION switch (e.g. 153 = ARM/DISARM) or the
    flight mode channel MODE_CH. Pure; only what the parameters say."""
    special = {}
    for rc in range(1, N_FIELDS + 1):
        option = int(params.get('RC{}_OPTION'.format(rc), 0) or 0)
        if option:
            special[rc] = ('RC{0}_OPTION {1}: канал — перемикач функції (153 = ARM/DISARM); сигнал на ньому '
                           'може озброїти робота або змінити його стан'.format(rc, option))
    mode_ch = int(params.get('MODE_CH', 0) or 0)
    if mode_ch:
        special[mode_ch] = 'MODE_CH {}: канал перемикання режимів; сигнал на ньому змінить режим робота'.format(
            mode_ch)
    return special


def manual_mapping(mixing, roles, reverse=(), pwm=None, params=None, allow_special=False, deadband=None):
    """(RcMapping, warnings) the operator set by hand (S6.8.1, robot_setup --manual): roles {role: [rc, ...]},
    reverse [rc], pwm {rc: (min, trim, max)} (else RCn_MIN/TRIM/MAX, else 1000/1500/2000). source 'user', not
    verified until robot_setup --check passes. deadband: one share for every channel or {rc: share} (S6.8.3).
    ValueError (Ukrainian, for the operator) when it cannot be driven
    as asked; a special channel (special_channels) only with allow_special, then with a warning."""
    params = params or {}
    pwm = dict(pwm or {})
    if mixing not in ROLES:
        raise ValueError('змішування має бути tank або direct, а не {!r}'.format(mixing))
    wrong = [r for r in roles if roles[r] and r not in ROLES[mixing]]
    if wrong:
        raise ValueError('для {} ролі {}; {} тут не підходить'.format(
            mixing, ' і '.join('--' + r for r in ROLES[mixing]), ', '.join('--' + r for r in wrong)))
    missing = [r for r in ROLES[mixing] if not roles.get(r)]
    if missing:
        raise ValueError('для {} потрібен канал для {}'.format(mixing, ', '.join('--' + r for r in missing)))
    order = [(rc, role) for role in ROLES[mixing] for rc in roles[role]]
    seen = set()
    for rc, _role in order:
        if not 1 <= rc <= N_FIELDS:
            raise ValueError('канал RC{}: має бути 1..{}'.format(rc, N_FIELDS))
        if rc in seen:
            raise ValueError('канал RC{} вказано двічі'.format(rc))
        seen.add(rc)
    if isinstance(deadband, dict):
        bands = dict(deadband)
    else:
        bands = {rc: deadband for rc in seen} if deadband else {}
    for rc, share in bands.items():
        if not (isinstance(share, (int, float)) and 0 <= share <= MAX_DEADBAND):
            raise ValueError('--deadband: RC{} {!r} — має бути 0..{}'.format(rc, share, MAX_DEADBAND))
    for name, chans in (('--reverse', list(reverse)), ('--pwm', list(pwm)), ('--deadband', list(bands))):
        stray = [rc for rc in chans if rc not in seen]
        if stray:
            raise ValueError('{}: канал {} не є серед каналів керування'.format(
                name, ', '.join('RC{}'.format(rc) for rc in stray)))
    warnings = []
    special = special_channels(params)
    for rc, _role in order:
        if rc in special:
            if not allow_special:
                raise ValueError('RC{}: {}. Не використовую його; якщо це справді канал мотора — --allow-special'
                                 .format(rc, special[rc]))
            warnings.append('Увага, RC{}: {} (дозволено --allow-special)'.format(rc, special[rc]))
    channels = []
    for rc, role in order:
        lo, mid, hi = pwm.get(rc) or _param_pwm(params, rc)
        if not PWM_LIMITS[0] <= lo < mid < hi <= PWM_LIMITS[1]:
            raise ValueError('RC{}: потрібно {} <= min < trim < max <= {}, а задано {} / {} / {}'.format(
                rc, PWM_LIMITS[0], PWM_LIMITS[1], lo, mid, hi))
        channels.append(ChannelMap(rc, role, int(lo), int(mid), int(hi), reverse=rc in set(reverse),
                                   deadband=float(bands.get(rc, 0.0))))
    return RcMapping(mixing, tuple(channels), verified=False, source='user').validate(), warnings


def guess_mapping(outputs, params, exclude=()):
    """A first guess for an rc_override robot (S6.7.1 Outputs): its pass-through RC channels in ascending order,
    the first half left, the rest right (tank), PWM from RCn_MIN/TRIM/MAX (else 1000/1500/2000), no reverse.
    Only a guess: which wheel each channel drives is checked on the stand (S6.7.5). None if no channel.
    exclude: channels of the user functions (S8.4: a lamp on RCIN9 is not a wheel)."""
    rcs = [rc for rc in outputs.rc_channels if rc not in set(exclude)]
    if not rcs:
        return None
    if len(rcs) == 1:
        lo, mid, hi = _param_pwm(params, rcs[0])
        return RcMapping(DIRECT, (ChannelMap(rcs[0], 'throttle', lo, mid, hi),), source='guess')
    half = (len(rcs) + 1) // 2
    channels = tuple(ChannelMap(rc, 'left' if i < half else 'right', *_param_pwm(params, rc))
                     for i, rc in enumerate(rcs))
    return RcMapping(TANK, channels, source='guess').validate()


class RcMappingStore:
    """Per-robot mappings {key: mapping JSON} in the robot settings folder; editable by hand."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), MAPPING_FILE)
        self._errors = _RateLimitedLog('rc mapping: ')

    def _all(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self._errors('load', 'rc mapping file %s unreadable: %s', self.path, exc)
            return {}

    def load(self, key):
        entry = self._all().get(key)
        if entry is None:
            return None
        try:
            return RcMapping.from_json(entry)
        except (KeyError, TypeError, ValueError) as exc:
            self._errors('entry', 'rc mapping for %s in %s ignored: %s', key, self.path, exc)
            return None

    def save(self, key, mapping):
        mapping.validate()
        data = self._all()
        data[key] = mapping.to_json()
        self._write(data)

    def _write(self, data):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)
        os.replace(tmp, self.path)

    def delete(self, key):
        """Forget the robot's mapping; True if there was one."""
        data = self._all()
        if key not in data:
            return False
        del data[key]
        self._write(data)
        return True


def is_guess(mapping):
    """S8.0: the program's own unchecked guess (a checked one is the stand test's)."""
    return mapping.source == GUESS and not mapping.verified


def accept_guess(mapping):
    """S8.0: the program's guess the operator accepted with «так»: saved as the operator's, unverified (S9.3: a guess
    from the parameters keeps its confidence, shown in the readiness block)."""
    return dataclasses.replace(mapping, source='accepted', verified=False, copied_from='')


def guess_prompt(mapping, choice=None):
    """S8.0 / S9.3: the console question for the program's guess; with a parameters candidate its confidence and
    reasons (the prompt still starts as GUESS_ACK_PROMPT: teleop recognises it by that)."""
    text = GUESS_ACK_PROMPT.format(mapping.describe())
    if choice is not None:
        text = text.replace(': {}.'.format(mapping.describe()), ': {} (з параметрів, впевненість {}: {}).'.format(
            mapping.describe(), choice.confidence, '; '.join(choice.reasons)), 1)
    return text


@dataclasses.dataclass(frozen=True)
class ControlPlan:
    """What teleop sends: method manual_control / rc_override / wait / blocked."""
    method: str
    mapping: RcMapping = None
    why: str = None               # wait / blocked: shown to the operator, ARM refused
    note: str = None              # journal once (e.g. the guess)
    arm: str = 'autopilot'        # autopilot / software (S6.7.3) / force (S6.8.5: autopilot ARM with 21196)
    ack_needed: str = None        # S6.7.4: the operator must accept the link-loss risk first (ARM refused till then)
    arm_refused: str = None       # S6.9.1: ARM is refused and the outputs held at trim, with this reason
    unverified: str = None        # S8.0: the operator's mapping is not stand-checked: the warning (ARM allowed)
    guess: bool = False           # S8.0: the program's guess: the operator checks it or accepts it with «так»
    params_choice: object = None  # S9.3: the mapping_from_params Candidate the guess came from (confidence, reasons)


WAIT_CONFIG = ControlPlan('wait', why='читаю конфігурацію робота')
# S6.8.5: --arm force, confirmed once per robot (robot.link_loss_audit.AckStore, key + FORCE_ACK_SUFFIX)
FORCE_ACK_SUFFIX = ':force-arm'
FORCE_ACK_NEEDED = 'підтвердіть примусовий ARM: введіть «так» і Enter у консолі'
FORCE_ACK_PROMPT = ('--arm force: примусовий ARM автопілота (21196) обходить його перевірки перед ARM (калібрування, '
                    'батарея, радіо…); робот можна буде озброїти з несправністю. Введіть «так» і Enter '
                    '(запам’ятовується для цього робота).')
# S8.0 (was S6.9.1's «never drives»): the operator's own mapping drives unchecked, with this warning; the program's
# guess still never drives on its own (robot1: 1900 on all four channels): the stand check or the operator's «так»
UNVERIFIED_WARNING = 'схема не перевірена на підставці: перевірте robot_setup {} --check'
ROBOT_PLACEHOLDER = '<робот>'
GUESS_ARM = ('схему каналів RC вгадано програмою (не перевірено): ARM заборонено, доки її не перевірено (перевірка на '
             'підставці: S у teleop або pixi run robot_setup) або не прийнято: «так» у консолі')
GUESS_ACK_PROMPT = ('Схему каналів RC вгадано програмою: {}. Вона може крутити не ті колеса (robot1: 1900 на всіх '
                    'чотирьох каналах). Дуже рекомендовано перевірку на підставці (S). Введіть «так» і Enter, щоб '
                    'прийняти схему як свою (не перевірену; ARM — новим перемиканням)')
RECONNECT_BLOCK = ('після перепідключення робот не впізнано; керування заблоковано: перевірте `robot_setup --show` '
                   'або перепідключіться')
MAPPING_CHANGED_BLOCK = ('мапінг каналів RC цього робота змінився під час сеансу; керування заблоковано: підтвердіть '
                         'новий мапінг у консолі («так»)')
IDENTITY_DOUBT_ARM = ('uid плати не прочитано, а {}: можливо, інший робот; ARM заборонено: перепідключіться (щоб прочитати '
                      'uid) або перевірте `robot_setup --show`')
MAPPING_ACK_PROMPT = 'Введіть «так» і Enter, щоб прийняти новий мапінг (ARM — новим перемиканням)'
BRD_SAFETY_OFF_ON_DISARM = 8      # BRD_SAFETYOPTION bit 3: the safety switch goes on (outputs off) at DISARM


def arm_rule(config):
    """S6.7.3: ('software' | 'autopilot', why) for an rc_override robot (pure).

    Measured on Rover 4.7.3 SITL (docs/robot_sim.md, "RC override"): RCINn / RCINnScaled / RCPassThru outputs follow
    the override while DISARMED, also with ARMING_REQUIRE 1, so our ARM is a software gate and the autopilot is not
    armed (its pre-arm checks refused the ARM on the real robot). The autopilot is armed as before when the
    outputs may be blocked while disarmed: a safety switch on at boot (BRD_SAFETY_DEFLT 1) or forced on at DISARM
    (BRD_SAFETYOPTION bit 3), parameters not read, or rover motor functions (manual_control)."""
    from robot import vehicle_config as vc
    if config is None or config.outputs.method != vc.RC_OVERRIDE:
        return 'autopilot', 'виходи моторів — функції ровера: потрібен ARM автопілота'
    if not config.outputs.readable or not config.params:
        return 'autopilot', 'параметри не прочитано'
    params = config.params
    if int(params.get('BRD_SAFETY_DEFLT', 0) or 0) == 1:
        return 'autopilot', ('кнопка safety вмикається при старті (BRD_SAFETY_DEFLT 1): виходи заблоковані, доки її '
                             'не натиснуто; ARM автопілота')
    if int(params.get('BRD_SAFETYOPTION', 0) or 0) & BRD_SAFETY_OFF_ON_DISARM:
        return 'autopilot', ('safety вмикається при DISARM (BRD_SAFETYOPTION біт 3): виходи можуть бути заблоковані '
                             'без ARM; ARM автопілота')
    return 'software', 'прохідні канали працюють і без ARM автопілота (виміряно на SITL 4.7.3)'


def choose_plan(control, config, stored=None, rc_arm='auto', robot=None, aux_rc=()):
    """ControlPlan from --control (auto / manual_control / rc_override), the robot's VehicleConfig (S6.7.1, None
    while not read), its stored mapping (S6.7.5 / edited; None = none) and --arm for rc_override (S6.8.5: auto =
    arm_rule; software / autopilot / force as given). robot: its name for the warnings' command (S8.0); aux_rc: RC
    channels of the user functions, left out of the guess (S8.4). Pure.

    S8.0: a stored mapping drives without the stand check (plan.unverified = the warning); the program's guess
    (no stored mapping) refuses ARM (GUESS_ARM, plan.guess) until it is checked or the operator accepts it."""
    from robot import vehicle_config as vc
    from robot.settings import RC_ARM_MODES
    if control not in CONTROL_CHOICES:
        raise ValueError('control must be one of {}, got {!r}'.format(', '.join(CONTROL_CHOICES), control))
    if rc_arm not in RC_ARM_MODES:
        raise ValueError('rc_arm must be one of {}, got {!r}'.format(', '.join(RC_ARM_MODES), rc_arm))
    if control == 'manual_control':
        return ControlPlan('manual_control')
    if config is None:
        return WAIT_CONFIG
    outputs = config.outputs
    method = outputs.method if control == 'auto' else vc.RC_OVERRIDE
    if method == vc.MANUAL_CONTROL:
        return ControlPlan('manual_control')
    # unknown outputs: only a stand-checked mapping is trusted with --control auto (S8.0 keeps this block: the program
    # cannot tell whether these channels reach the motors at all)
    if method == vc.UNKNOWN and control == 'auto' and (stored is None or not stored.verified):
        return ControlPlan('blocked', why='спосіб керування невідомий ({}): пройдіть перевірку на підставці '
                                          '(pixi run robot_setup) або --control'.format(outputs.reason))
    arm = arm_rule(config)[0] if rc_arm == 'auto' else rc_arm
    doubt = getattr(config, 'identity_doubt', None)
    if doubt:                     # S6.9.1: maybe another robot behind the remembered uid: never its mapping
        plan = choose_plan(control, dataclasses.replace(config, identity_doubt=None), stored, rc_arm, robot, aux_rc)
        if plan.method == 'rc_override':
            plan = dataclasses.replace(plan, arm_refused=IDENTITY_DOUBT_ARM.format(doubt))
        return plan
    if stored is not None and not is_guess(stored):
        extra = '; '.join(t for t in (stored.hints(), stored.deadband_text()) if t)
        warning = None if stored.verified else UNVERIFIED_WARNING.format(robot or ROBOT_PLACEHOLDER)
        return ControlPlan('rc_override', stored, note='мапінг каналів RC ({}): {}{}{}'.format(
            stored.origin(), stored.describe(), '; ' + extra if extra else '',
            ' — ' + warning if warning else ''), arm=arm, unverified=warning)
    choice = None
    if stored is None:            # S9.3: the best candidate from the parameters first, the outputs-only guess else
        from robot.mapping_from_params import from_params
        choice = from_params(config.params, aux_rc).best
    if stored is not None:
        mapping = stored
    elif choice is not None:
        mapping = dataclasses.replace(choice.mapping, source=GUESS, confidence=choice.confidence)
    else:
        mapping = guess_mapping(outputs, config.params, aux_rc)
    if mapping is None:
        return ControlPlan('blocked', why='немає прохідних каналів RC для керування: пройдіть перевірку на '
                                          'підставці (pixi run robot_setup)')
    how = 'з параметрів, впевненість {}'.format(choice.confidence) if choice is not None else 'припущення'
    return ControlPlan('rc_override', mapping, note='мапінг каналів RC ({}): {} — {}'.format(
        how, mapping.describe(), GUESS_NOTE), arm=arm, arm_refused=GUESS_ARM, guess=True, params_choice=choice)


def _plan_text(key, plan):
    if plan.method == 'rc_override' and plan.mapping is not None:
        extra = plan.mapping.deadband_text()
        return '{} ({}{}; {})'.format(plan.mapping.describe(), plan.mapping.origin(), '; ' + extra if extra else '', key)
    return '{} ({})'.format(plan.method, key)


def _drive(mapping):
    """What drives the wheels: the mapping without the record of how it was made (verified, source, the stand test's
    «moved at» hint)."""
    if mapping is None:
        return None
    return dataclasses.replace(mapping, verified=False, source='', copied_from='', channels=tuple(
        dataclasses.replace(c, moved_at=None) for c in mapping.channels))


class MappingGuard:
    """S6.9.1: the RC mapping in use never changes silently. The first rc_override plan that may drive (S8.0: the
    operator's mapping, verified or not) becomes the one in use (a guess never does: it cannot drive). A later plan with another key, method or mapping (a reconnect that did
    not recognise the robot, the file edited meanwhile) is replaced by a blocked plan on the mapping in use: trim on
    its channels, ARM refused, until the identity comes back (the plan in use again) or the operator accept()s.
    Not thread-safe: the caller holds its lock."""

    def __init__(self):
        self._active = None               # (key, method, mapping)

    def check(self, key, plan):
        """(plan to use, None or the change in words for the journal)."""
        if plan.method not in ('manual_control', 'rc_override'):
            return plan, None
        now = (key, plan.method, plan.mapping)
        if self._active is None:
            if plan.method == 'rc_override' and plan.mapping is not None and not plan.guess \
                    and not plan.arm_refused:
                self._active = now
            return plan, None
        if now == self._active:
            return plan, None
        active_key, _method, mapping = self._active
        if (key, plan.method) == self._active[:2] and not plan.guess and _drive(plan.mapping) == _drive(mapping):
            self._active = now            # S8.0: only its record changed (robot_setup --check passed): no block
            return plan, None
        why = RECONNECT_BLOCK if key != active_key else MAPPING_CHANGED_BLOCK
        change = 'мапінг каналів RC змінився: у використанні {}, тепер {}'.format(
            _plan_text(active_key, ControlPlan('rc_override', mapping)), _plan_text(key, plan))
        return ControlPlan('rc_override', mapping, why=why, arm=plan.arm, arm_refused=why), change

    def accept(self):
        """The operator accepted the change (or a new stand test result): the next drivable plan is the one in use."""
        self._active = None

    def active(self):
        return self._active
