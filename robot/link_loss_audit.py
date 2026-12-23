"""Link-loss safety audit (S6.7.4): what the robot does when our commands stop, from its own parameters.

    audit = audit_config(config)        # robot.vehicle_config.VehicleConfig -> Audit (pure)
    audit.level                         # 'safe' / 'rearm' / 'critical' / 'unknown'
    audit.text                          # «При обриві зв'язку робот триматиме останню команду ≈ 1.0 с, потім ...»
    audit.fix                           # (ParamChange, ...) the smallest change that makes it safe; () if none
    apply_fix(link, audit.fix, confirm, journal)   # PARAM_SET + read-back after the operator typed «так»

ArduPilot Rover 4.7.3 (source of the SITL build; measured on SITL, docs/robot_sim.md "RC override"):
- Our override lives RC_OVERRIDE_TIME. Then a channel takes the receiver's value if a receiver has sent frames
  (since boot) and still sends them; otherwise nothing updates it and it KEEPS the last override value.
- A raw pass-through output (RCINn 51..66, RCPassThru 1) copies that value: no failsafe at all. Measured: 2- and
  4-channel pass-through, stock parameters, no receiver or receiver lost with us: 1700 µs held for the whole
  8-10 s, the rover kept 1.6 m/s, DISARMED; RC_OVERRIDE_TIME 0.7 and SERVO_RC_FS_MSK change nothing on raw outputs.
- A scaled pass-through output (RCINnScaled 140..155) goes to trim in an RC failsafe (FS_THR_ENABLE 1, no RC frame
  for RC_FS_TIMEOUT) when its RC channel's bit is in SERVO_RC_FS_MSK. Measured: trim 1.06-1.08 s after the last
  override with RC_FS_TIMEOUT 1.0, stopped 1.76-1.78 s; without the bit it holds like a raw one.
- Rover motor functions (manual_control): the RC failsafe zeroes throttle and steering after RC_FS_TIMEOUT when
  FS_THR_ENABLE is on; with it off the motors keep the last command (S5.4, D2).
- FS_ACTION (after RC_FS_TIMEOUT + FS_TIMEOUT) changes the mode (2 = HOLD). For manual_control that stops our
  control until the next ARM (S4.6.2): critical. For pass-through outputs the mode does not matter (measured:
  HOLD at 2.58 s, the rover kept 1.6 m/s): information only.
- S7 C2, ArduRover 4.6.2 source (Rover/radio.cpp, failsafe.cpp): the Rover's own RC failsafe starts 0.5 s (fixed,
  not RC_FS_TIMEOUT) after the last RC frame or new override (MANUAL_CONTROL counts); FS_TIMEOUT later it says
  «Radio Failsafe» and runs FS_ACTION; 5 = Terminate = DISARM («Throttle disarmed»). bucefal2 on 2026-12-15: 2.1 s
  from our last MANUAL_CONTROL to the disarm (0.5 + FS_TIMEOUT 1.5 + the link). The GCS failsafe (FS_GCS_ENABLE,
  FS_GCS_TIMEOUT) runs the same FS_ACTION when nothing «from our GCS» came: HEARTBEAT, MANUAL_CONTROL or
  RC_CHANNELS_OVERRIDE with sysid SYSID_MYGCS (GCS_Common.cpp sysid_myggcs_seen).
Critical: unbounded or longer than CRITICAL_RUN_ON_S. S12 B4: (manual_control) a mode change or a disarm alone is
'rearm': the robot stops, but needs a new ARM to drive on; offered as a fix once per robot, never a block.
"""
import dataclasses
import threading
import time

from robot.journal import CRITICAL, INFO, WARNING
from robot.mavlink_v2 import mavlink

CRITICAL_RUN_ON_S = 1.5
CONFIRM_WORD = 'так'
CONFIRM_WORDS = ('так', 'nfr')    # S6.10.3: «так» typed with the Latin layout on the same keys counts too
PROMPT_LABEL = 'Введіть «так» і Enter (Esc — скасувати): '
WRITE_PROMPT = ('Нічого іншого не змінюється. Введіть «{}» і Enter, щоб записати; будь-що інше — скасувати.'
                .format(CONFIRM_WORD))
HOLD_TEXT = ('Поки питання відкрите, робот стоїть: нейтраль, ARM заблоковано; після відповіді — знову ARM '
             '(SF: DISARM → ARM).')


def confirmed(answer):
    """The operator's «так» (either keyboard layout, any case, spaces around)."""
    return (answer or '').strip().lower() in CONFIRM_WORDS
FS_ACTIONS = {0: 'нічого', 1: 'RTL', 2: 'HOLD', 3: 'SmartRTL або RTL', 4: 'SmartRTL або HOLD', 5: 'Terminate',
              6: 'Loiter або HOLD'}
TERMINATE = 5                     # FS_ACTION 5: Terminate, a disarm in Rover
# S12 B5: Rover BATT_FS_LOW_ACT / BATT_FS_CRT_ACT
BATTERY_ACTIONS = {0: 'нічого', 1: 'RTL', 2: 'HOLD', 3: 'SmartRTL або RTL', 4: 'SmartRTL або HOLD', 5: 'DISARM'}
BATTERY_SUFFIXES = ('_FS_LOW_ACT', '_FS_CRT_ACT', '_ARM_VOLT', '_ARM_MAH', '_LOW_VOLT', '_LOW_MAH', '_CRT_VOLT',
                    '_CRT_MAH')
BATTERY_PREFIXES = ('BATT_', 'BATT2_')
ROVER_FIXED_RC_LOSS_S = 0.5       # S7 C2: Rover before 4.7 starts its RC failsafe 0.5 s after the last RC input
SET_TIMEOUT_S = 2.0
SET_ATTEMPTS = 3


@dataclasses.dataclass(frozen=True)
class ParamChange:
    name: str
    old: float
    new: float
    why: str


@dataclasses.dataclass(frozen=True)
class Audit:
    level: str                    # safe / rearm / critical / unknown
    method: str
    run_on_s: float = None        # no receiver (or lost): how long the last command is kept; None = unbounded/unknown
    unbounded: bool = False
    mode_change: str = None       # «HOLD через 2.5 с» or None
    text: str = ''                # the journal line
    receiver_text: str = ''       # with a receiver that keeps sending
    fix: tuple = ()               # ParamChange (link loss first, then S12 B5: the battery's «only warn»)
    fix_note: str = ''

    @property
    def link_fix(self):
        """S12 B5: the link-loss changes only (without the battery's)."""
        return tuple(c for c in self.fix if not c.name.startswith(BATTERY_PREFIXES))

    @property
    def status_text(self):
        """Short, for the teleop status line (shown while not safe)."""
        if self.level == 'safe':
            return None
        if self.level == 'unknown':
            return 'ОБРИВ: поведінка невідома'
        if self.level == 'rearm':
            return 'ОБРИВ: робот зупиниться, але {}: потім потрібен новий ARM; P — виправити'.format(
                self.mode_change.split(' (', 1)[0])
        if self.unbounded:
            return 'КРИТИЧНО: при обриві робот їде далі (без обмеження); P — виправити'
        if self.run_on_s is not None and self.run_on_s > CRITICAL_RUN_ON_S:
            return 'КРИТИЧНО: при обриві робот їде ще ≈ {:.1f} с; P — виправити'.format(self.run_on_s)
        return 'КРИТИЧНО: при обриві {}; P — виправити'.format(self.mode_change)


def _num(params, name, default=None):
    value = params.get(name)
    return default if value is None else float(value)


def _fmt(value):
    return '{:g}'.format(value)


def audit_config(config, aux_rc=()):
    """Audit from a VehicleConfig (S6.7.1; None = not read). aux_rc: RC channels of the user functions (S8.5): not
    wheels, so neither in the verdict nor in the fix (a lamp's output is never rewritten as a motor's). Pure."""
    from robot import vehicle_config as vc
    if config is None:
        return Audit('unknown', vc.UNKNOWN,
                     text='Обрив зв’язку: поведінку ще не перевірено (конфігурацію не прочитано)')
    outputs, params = config.outputs, config.params
    kept = tuple(p for p in outputs.passthrough if p.rc not in set(aux_rc or ()))
    if aux_rc and kept:            # all channels «functions»: something drives the wheels, audit them all
        outputs = dataclasses.replace(outputs, passthrough=kept)
    if not outputs.readable:
        return Audit('unknown', outputs.method, text='Обрив зв’язку: поведінка невідома — параметри робота не '
                                                     'читаються; перевірте на підставці, що робот зупиняється сам '
                                                     '(контракт, docs/robot_contract.md п. 5)')
    if outputs.method == vc.UNKNOWN:
        return Audit('unknown', outputs.method, text='Обрив зв’язку: поведінка невідома — виходи моторів не знайдено')

    # S11 A4: partial read must not be turned into a safe/critical verdict by defaults.
    missing = tuple(getattr(config, 'missing', ()) or ())
    partial = bool(getattr(config, 'partial', False))
    if partial:
        names = ', '.join(missing[:8])
        more = '' if len(missing) <= 8 else ' (+{})'.format(len(missing) - 8)
        detail = ' не дочитано: {}'.format(names + more) if missing else ''
        return Audit('unknown', outputs.method,
                     text='Обрив зв’язку: параметри прочитано частково{}; перевірте на підставці, '
                          'що робот зупиняється сам (аудит без підстановки типових значень)'.format(detail))
    override_time = _num(params, 'RC_OVERRIDE_TIME', 3.0)
    fs_timeout = _num(params, 'RC_FS_TIMEOUT', 1.0)
    rc_loss_s = fs_timeout               # the passthrough trim: the RC library's RC_FS_TIMEOUT in every version
    if outputs.method == vc.MANUAL_CONTROL and _rover_version(config.firmware) < (4, 7):
        rc_loss_s = ROVER_FIXED_RC_LOSS_S
    thr_enable = int(_num(params, 'FS_THR_ENABLE', 1))
    action = int(_num(params, 'FS_ACTION', 2))
    action_delay = _num(params, 'FS_TIMEOUT', 1.5)
    mode_change = None
    if thr_enable and action == TERMINATE:
        mode_change = ('DISARM через ≈ {:.1f} с (FS_ACTION 5 Terminate; у журналі «Radio Failsafe» → «Throttle '
                       'disarmed»)'.format(rc_loss_s + action_delay))
    elif thr_enable and action != 0:
        mode_change = 'режим → {} через ≈ {:.1f} с'.format(FS_ACTIONS.get(action, str(action)),
                                                            rc_loss_s + action_delay)
    gcs_text = _gcs_failsafe_text(params, action)
    if override_time < 0:
        receiver_text = ('з увімкненим радіоприймачем: RC_OVERRIDE_TIME {} — наша команда не закінчується ніколи, '
                         'робот їде далі'.format(_fmt(override_time)))
    elif override_time == 0:
        receiver_text = 'RC_OVERRIDE_TIME 0: автопілот ігнорує керування з програми'
    else:
        receiver_text = ('з увімкненим радіоприймачем: через RC_OVERRIDE_TIME {} с робот виконує стіки приймача '
                         '(тримайте їх у центрі)'.format(_fmt(override_time)))
    if outputs.method == vc.MANUAL_CONTROL:
        audit = _audit_rover(outputs, params, rc_loss_s, thr_enable, mode_change, receiver_text)
    else:
        audit = _audit_passthrough(outputs, params, fs_timeout, thr_enable, mode_change, receiver_text, override_time)
    if gcs_text:
        audit = dataclasses.replace(audit, text=audit.text + '. ' + gcs_text)
    battery_text, battery_fix = battery_audit(params)
    if battery_text:
        fix = audit.fix + battery_fix
        audit = dataclasses.replace(audit, text=audit.text + '. ' + battery_text, fix=fix,
                                    fix_note=audit.fix_note or _fix_note(fix))
    return audit


def battery_audit(params):
    """S12 B5: what the autopilot itself does on a low battery (its own failsafe, ARM refused below a level), as
    (text, fix to «only warn»). Our program only warns, whatever this says. Missing parameters: ('', ())."""
    parts, fix, seen = [], [], False
    for prefix, label in (('BATT', 'батарея'), ('BATT2', 'батарея 2')):
        if prefix == 'BATT2' and not int(_num(params, 'BATT2_MONITOR', 0)):
            continue
        names = [prefix + s for s in BATTERY_SUFFIXES]
        if not any(n in params for n in names):
            continue
        seen = True
        own = []
        for level, word in (('LOW', 'низький'), ('CRT', 'критичний')):
            action = int(_num(params, '{}_FS_{}_ACT'.format(prefix, level), 0))
            armed = (_num(params, '{}_{}_VOLT'.format(prefix, level), 0) > 0
                     or _num(params, '{}_{}_MAH'.format(prefix, level), 0) > 0)
            if action and armed:
                own.append('{} заряд → {}'.format(word, BATTERY_ACTIONS.get(action, str(action))))
                fix.append(ParamChange('{}_FS_{}_ACT'.format(prefix, level), action, 0,
                                       '{} заряд: лише попередження'.format(word)))
        volt, mah = _num(params, prefix + '_ARM_VOLT', 0), _num(params, prefix + '_ARM_MAH', 0)
        if volt > 0:
            own.append('ARM заборонено нижче {} В'.format(_fmt(volt)))
            fix.append(ParamChange(prefix + '_ARM_VOLT', volt, 0, 'ARM за будь-якої напруги (попередження лишається)'))
        if mah > 0:
            own.append('ARM заборонено, якщо лишилось менше {} мА·год'.format(_fmt(mah)))
            fix.append(ParamChange(prefix + '_ARM_MAH', mah, 0, 'ARM за будь-якого заряду (попередження лишається)'))
        if own:
            parts.append('{}: {}'.format(label, ', '.join(own)))
    if not seen:
        return '', ()
    if not parts:
        return 'Батарея (автопілот): лише попереджає', ()
    return 'Батарея (автопілот): {}; програма лише попереджає, P — «лише попередження»'.format(
        '; '.join(parts)), tuple(fix)


def _rover_version(firmware):
    """(major, minor) from «ArduRover 4.6.2»; (99, 0) when unknown (the current rules)."""
    import re
    match = re.search(r'(\d+)\.(\d+)', firmware or '')
    return (int(match.group(1)), int(match.group(2))) if match else (99, 0)


def _gcs_failsafe_text(params, action):
    """S7 C2: the GCS failsafe, when on: what keeps it quiet and what it does."""
    if not int(_num(params, 'FS_GCS_ENABLE', 0)):
        return None
    timeout = _num(params, 'FS_GCS_TIMEOUT', 5.0)
    what = 'DISARM' if action == TERMINATE else 'режим → {}'.format(FS_ACTIONS.get(action, str(action)))
    return ('GCS failsafe увімкнено (FS_GCS_ENABLE): {} с без нашого HEARTBEAT / MANUAL_CONTROL → {}'.format(
        _fmt(timeout), what))


def _audit_rover(outputs, params, fs_timeout, thr_enable, mode_change, receiver_text):
    if not thr_enable:
        text = ('При обриві зв’язку робот триматиме останню команду без обмеження часу (радіоприймача немає або він '
                'теж втрачений): FS_THR_ENABLE 0. КРИТИЧНО')
        fix = (ParamChange('FS_THR_ENABLE', 0, 1, 'RC failsafe: газ і кермо в нуль після RC_FS_TIMEOUT'),)
        return Audit('critical', outputs.method, None, True, mode_change, text, receiver_text, fix,
                     _fix_note(fix))
    level = 'critical' if fs_timeout > CRITICAL_RUN_ON_S else 'rearm' if mode_change else 'safe'
    text = 'При обриві зв’язку робот триматиме останню команду ≈ {:.1f} с, потім газ і кермо в нуль{}'.format(
        fs_timeout, '; ' + mode_change + ' (щоб їхати далі: DISARM → ARM)' if mode_change else ', режим не змінюється')
    fix = []
    if fs_timeout > CRITICAL_RUN_ON_S:
        fix.append(ParamChange('RC_FS_TIMEOUT', fs_timeout, 0.7, 'зупинка за 0.7 с замість {:g}'.format(fs_timeout)))
    if mode_change:
        fix.append(ParamChange('FS_ACTION', int(_num(params, 'FS_ACTION', 2)), 0,
                               'обрив = тільки зупинка, робот лишається в MANUAL (рішення S5)'))
    if level == 'critical':
        text += '. КРИТИЧНО'
    elif level == 'rearm':
        text += '. Після обриву потрібен новий ARM'
    return Audit(level, outputs.method, fs_timeout, False, mode_change, text, receiver_text, tuple(fix),
                 _fix_note(fix))


def _audit_passthrough(outputs, params, fs_timeout, thr_enable, mode_change, receiver_text, override_time):
    mask = int(_num(params, 'SERVO_RC_FS_MSK', 0))
    held = [p for p in outputs.passthrough if not (p.scaled and thr_enable and mask & (1 << (p.rc - 1)))]
    info = ''
    if mode_change:
        info = '; {} (на прохідні канали не впливає)'.format(mode_change)
    if held:
        names = ', '.join('RC{} (вихід {}, {})'.format(p.rc, p.output, 'масштабований без маски' if p.scaled
                                                      else 'сирий') for p in held)
        text = ('При обриві зв’язку робот триматиме останню команду без обмеження часу (радіоприймача немає або він '
                'теж втрачений): канали {} не мають failsafe{}. КРИТИЧНО'.format(names, info))
        fix = list(_passthrough_fix(outputs, params, mask, thr_enable))
        return Audit('critical', outputs.method, None, True, mode_change, text, receiver_text, tuple(fix),
                     _fix_note(fix, passthrough=True))
    level = 'critical' if fs_timeout > CRITICAL_RUN_ON_S else 'safe'
    text = ('При обриві зв’язку робот триматиме останню команду ≈ {:.1f} с, потім прохідні канали в trim (RC '
            'failsafe, SERVO_RC_FS_MSK){}'.format(fs_timeout, info))
    fix = ()
    if level == 'critical':
        text += '. КРИТИЧНО'
        fix = (ParamChange('RC_FS_TIMEOUT', fs_timeout, 1.0, 'trim за 1 с'),)
    return Audit(level, outputs.method, fs_timeout, False, mode_change, text, receiver_text, fix, _fix_note(fix))


def _passthrough_fix(outputs, params, mask, thr_enable):
    """Raw pass-through -> RCINnScaled with the mask bit; SERVOn_REVERSED = RCn_REVERSED so the direction stays
    (a raw output ignores both reverses, a scaled one applies both)."""
    from robot import vehicle_config as vc
    new_mask = mask
    for p in outputs.passthrough:
        if not p.scaled:
            yield ParamChange('SERVO{}_FUNCTION'.format(p.output), p.function, vc.FUNC_RCIN1_SCALED + p.rc - 1,
                              'RCIN{}Scaled: з failsafe (сирий RCIN{} його не має)'.format(p.rc, p.rc))
            servo_rev = int(_num(params, 'SERVO{}_REVERSED'.format(p.output), 0))
            rc_rev = int(_num(params, 'RC{}_REVERSED'.format(p.rc), 0))
            if servo_rev != rc_rev:
                yield ParamChange('SERVO{}_REVERSED'.format(p.output), servo_rev, rc_rev,
                                  'напрям як зараз: масштабований вихід враховує реверс, сирий — ні')
        new_mask |= 1 << (p.rc - 1)
    if new_mask != mask:
        yield ParamChange('SERVO_RC_FS_MSK', mask, new_mask, 'ці канали в trim при RC failsafe')
    if not thr_enable:
        yield ParamChange('FS_THR_ENABLE', 0, 1, 'увімкнути RC failsafe')


def _fix_note(fix, passthrough=False):
    if not fix:
        return ''
    note = 'Значення запишуться в пам’ять робота (PARAM_SET, зберігаються після перезапуску).'
    if passthrough:
        note += (' Після зміни вихід масштабується до SERVOx_MIN..MAX з мертвою зоною RCx_DZ (на SITL 1700 → 1680): '
                 'швидкість може відрізнятися; пройдіть перевірку на підставці (robot_setup).')
    return note


def fix_text(audit):
    """Lines for the operator before the confirmation."""
    lines = ['Зміни параметрів, щоб обрив зв’язку зупиняв робота:']
    for change in audit.fix:
        lines.append('  {} {} → {}  ({})'.format(change.name, _fmt(change.old), _fmt(change.new), change.why))
    if audit.fix_note:
        lines.append(audit.fix_note)
    lines.append(WRITE_PROMPT)
    return lines


def report_lines(audit, receiver=None):
    """S6.10.3, robot_audit and the P key: what happens on link loss now, the risk, the receiver."""
    risk = {'safe': 'безпечно', 'rearm': 'зупиниться, але потрібен новий ARM', 'critical': 'КРИТИЧНО',
            'unknown': 'невідомо'}[audit.level]
    lines = ['Аудит обриву зв’язку: {}'.format(risk), '  ' + audit.text]
    if receiver:
        lines.append('  Радіоприймач: ' + receiver)
    if audit.receiver_text and audit.level != 'unknown':
        lines.append('  Обрив зв’язку ' + audit.receiver_text)
    return lines


def result_lines(results):
    """apply_fix results in words: each change written and read back, or not confirmed."""
    lines = []
    for change, back in results:
        ok = back is not None and abs(back - change.new) < 1e-3
        lines.append('  {} {} → {}: {}'.format(change.name, _fmt(change.old), _fmt(change.new),
                                               'записано й прочитано назад' if ok else 'НЕ підтверджено (прочитано {})'
                                               .format('нічого' if back is None else _fmt(back))))
    return lines


class ParamWriter:
    """PARAM_SET with read-back over a MavLink (the reply PARAM_VALUE, else PARAM_REQUEST_READ)."""

    def __init__(self, link, timeout_s=SET_TIMEOUT_S, attempts=SET_ATTEMPTS):
        self.link = link
        self.timeout_s, self.attempts = timeout_s, attempts
        self._cond = threading.Condition()
        self._values = {}

    def _on_message(self, msg, _t):
        if msg.get_type() == 'PARAM_VALUE':
            name = msg.param_id if isinstance(msg.param_id, str) else msg.param_id.decode('ascii', 'replace')
            with self._cond:
                self._values[name.rstrip('\x00')] = (time.perf_counter(), float(msg.param_value))
                self._cond.notify_all()

    def set(self, name, value):
        """The value read back after the set (None: no answer)."""
        unsubscribe = self.link.subscribe('message', self._on_message)
        try:
            sysid, compid = self.link.target_ids()
            for attempt in range(self.attempts):
                t0 = time.perf_counter()
                if attempt == 0:
                    self.link.send(mavlink.MAVLink_param_set_message(sysid, compid, name.encode('ascii'), float(value),
                                                                     mavlink.MAV_PARAM_TYPE_REAL32))
                else:                         # the set may have worked and its echo got lost: read it back
                    self.link.send(mavlink.MAVLink_param_set_message(sysid, compid, name.encode('ascii'), float(value),
                                                                     mavlink.MAV_PARAM_TYPE_REAL32))
                    self.link.send(mavlink.MAVLink_param_request_read_message(sysid, compid, name.encode('ascii'), -1))
                deadline = t0 + self.timeout_s
                with self._cond:
                    while time.perf_counter() < deadline:
                        got = self._values.get(name)
                        if got is not None and got[0] >= t0:
                            return got[1]
                        self._cond.wait(0.05)
            return None
        finally:
            unsubscribe()


def apply_fix(link, fix, confirm, journal=None, writer=None):
    """Writes `fix` after confirm() returned CONFIRM_WORD (any other answer: nothing is sent). Journals each
    change before / after. Returns [(ParamChange, read_back)] or None when not confirmed."""
    if not confirmed(confirm()):
        if journal is not None:
            journal.add(INFO, 'vehicle', 'Зміни параметрів скасовано оператором (нічого не записано)')
        return None
    writer = writer or ParamWriter(link)
    results = []
    for change in fix:
        back = writer.set(change.name, change.new)
        results.append((change, back))
        if journal is not None:
            ok = back is not None and abs(back - change.new) < 1e-3
            journal.add(INFO if ok else WARNING, 'vehicle', '{}: {} → {} ({})'.format(
                change.name, _fmt(change.old), _fmt(change.new) if ok else 'не підтверджено',
                'записано й прочитано назад' if ok else 'прочитано {}'.format(
                    'нічого' if back is None else _fmt(back))))
    return results


def journal_level(audit):
    return {'safe': INFO, 'rearm': WARNING, 'critical': CRITICAL, 'unknown': WARNING}[audit.level]


ACK_FILE = 'link_loss_ack.json'
ACK_NEEDED = 'підтвердіть ризик обриву: введіть «так» і Enter у консолі'
ACK_PROMPT = ('КРИТИЧНО: при обриві зв’язку цей робот може їхати далі. Керування можливе, але спершу підтвердіть, що '
              'розумієте: «при обриві робот може їхати далі». Введіть «так» і Enter (запам’ятовується для цього '
              'робота; P — показати зміни параметрів, що це виправляють).')


REARM_SUFFIX = '#rearm'          # S12 B4: AckStore key suffix: the re-ARM offer was answered for this robot
REARM_PROMPT = ('Після обриву зв’язку цей робот зупиниться, але {}: щоб їхати далі, потрібен новий ARM. Записати '
                'зміни вище, щоб обрив був тільки зупинкою (робот лишається озброєним у MANUAL і їде з першими '
                'командами)? Введіть «так» і Enter; будь-що інше — їхати як є (питаю один раз для цього робота).')
REARM_REFUSED = ('Параметри обриву не змінено: після обриву зв’язку робот {}; щоб їхати далі — {}: DISARM → ARM '
                 '(програма сама не озброює)')


def rearm_prompt(audit):
    return REARM_PROMPT.format(audit.mode_change.split(' (', 1)[0])


class AckStore:
    """Per-robot «так» to the link-loss risk {key: unix time} in the robot settings folder; cleared when the audit
    becomes safe. Errors are logged, never raised (an unreadable file = not confirmed)."""

    def __init__(self, directory=None):
        import os
        from robot.settings import default_robot_settings_dir
        from robot.link import _RateLimitedLog
        self.path = os.path.join(directory or default_robot_settings_dir(), ACK_FILE)
        self._errors = _RateLimitedLog('link-loss ack: ')

    def _all(self):
        import json
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self._errors('load', '%s unreadable: %s', self.path, exc)
            return {}

    def acked(self, key):
        return key in self._all()

    def _save(self, data):
        import json
        import os
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
        except OSError as exc:
            self._errors('save', '%s not saved: %s', self.path, exc)

    def ack(self, key):
        data = self._all()
        data[key] = time.time()
        self._save(data)

    def clear(self, key):
        data = self._all()
        if data.pop(key, None) is not None:
            self._save(data)
