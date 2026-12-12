"""Stand test (S6.7.5): with the wheels lifted, find which RC channel drives which wheels and in which direction.

    test = StandTest(link, config, ask=input_fn, say=print_fn)
    mapping = test.run()           # RcMapping (verified) saved by the caller, or None

For each candidate channel: a small value (STEP_SHARE of the range above trim) for PULSE_S, then trim; the operator
answers which wheels turned and how. From the answers (pure: build_mapping):
- only left / right sides       -> tank, each channel its side, reverse when its wheels went backwards;
- 'both' (throttle) / 'steer'   -> direct (a car-like robot), reverse when backwards / turned left;
- a mix of sides and 'both', or a missing role -> no mapping (repeat the test).
Then a check with the new mapping: throttle forward -> both sides forward; steering right -> the robot would turn
right. Only a mapping that passes is returned (verified=True, source 'stand_test').

manual_control robots: only the check (MANUAL_CONTROL throttle forward, steering right), nothing is mapped.
ARM per S6.7.3: rc_override with a software gate needs no autopilot ARM; otherwise the autopilot is armed for each
pulse and disarmed after it (the stop between steps). Trim / neutral is sent between the steps and at the end.
"""
import dataclasses
import threading
import time

from robot import profiles, rc_override
from robot.link import CommandTimeout
from robot.mavlink_v2 import mavlink
from robot.teleop import FORCE_DISARM_MAGIC

STEP_SHARE = 0.15
PULSE_S = 1.0
RATE_HZ = 25.0
SIDES = {'л': 'left', 'l': 'left', 'п': 'right', 'p': 'right', 'r': 'right', 'о': 'both', 'b': 'both',
         'к': 'steer', 's': 'steer', 'н': 'none', 'n': 'none', '': 'none'}
DIRS = {'в': 'forward', 'f': 'forward', 'н': 'back', 'b': 'back', 'п': 'right', 'r': 'right', 'л': 'left',
        'l': 'left'}
YES = ('т', 'так', 'y', 'yes', 'д')

SIDE_QUESTION = ('RC{}: які колеса крутились? л — ліві, п — праві, о — обидві сторони, к — повернуло кермо, '
                 'н — жодні: ')
DIR_QUESTION = 'RC{}: у який бік? в — вперед, н — назад: '
STEER_QUESTION = 'RC{}: кермо повернуло куди? п — вправо, л — вліво: '


@dataclasses.dataclass(frozen=True)
class Answer:
    rc: int
    side: str                 # left / right / both / steer / none
    direction: str = None     # forward / back (sides, both) or right / left (steer)


def build_mapping(answers, ranges):
    """(RcMapping or None, why) from the answers; ranges {rc: (min, trim, max)} (pure)."""
    used = [a for a in answers if a.side != 'none']
    if not used:
        return None, 'жоден канал не крутив колеса'
    sides = {a.side for a in used}
    if sides <= {'left', 'right'}:
        mixing, role_of = rc_override.TANK, {'left': 'left', 'right': 'right'}
        reverse_of = lambda a: a.direction == 'back'               # noqa: E731
    elif sides <= {'both', 'steer'}:
        mixing, role_of = rc_override.DIRECT, {'both': 'throttle', 'steer': 'steering'}
        reverse_of = lambda a: a.direction in ('back', 'left')      # noqa: E731
    else:
        return None, ('змішані відповіді (одні канали — одна сторона, інші — обидві): повторіть перевірку '
                      'уважніше')
    if any(a.direction is None for a in used):
        return None, 'не для всіх каналів відомий напрям'
    channels = tuple(rc_override.ChannelMap(a.rc, role_of[a.side], *ranges.get(a.rc, rc_override.DEFAULT_PWM),
                                            reverse=reverse_of(a)) for a in used)
    mapping = rc_override.RcMapping(mixing, channels, verified=False, source='stand_test')
    try:
        mapping.validate()
    except ValueError as exc:
        missing = 'немає каналу для {}'.format('лівої або правої сторони' if mixing == rc_override.TANK
                                                else 'газу або керма')
        return None, '{} ({})'.format(missing, exc)
    return mapping, mapping.describe()


def candidate_channels(config, limit=8):
    """RC channels to try: the pass-through ones; else (unknown robot) 1..limit except the mode switch channel and
    channels with an RCn_OPTION (an arm switch, ...), which must never be driven."""
    if config is not None and config.outputs.rc_channels:
        return list(config.outputs.rc_channels)
    params = config.params if config is not None else {}
    mode_ch = int(params.get('MODE_CH', 0) or 0)
    return [rc for rc in range(1, limit + 1)
            if rc != mode_ch and not int(params.get('RC{}_OPTION'.format(rc), 0) or 0)]


def channel_ranges(config, channels):
    params = config.params if config is not None else {}
    return {rc: rc_override._param_pwm(params, rc) for rc in channels}


class StandTest:
    def __init__(self, link, config, ask, say, arm=None, pulse_s=PULSE_S, share=STEP_SHARE, channels=None):
        self.link, self.config = link, config
        self.ask, self.say = ask, say
        self.arm = arm or rc_override.arm_rule(config)[0]
        self.pulse_s, self.share = pulse_s, share
        self.channels = channels
        self._sending = None
        self._rest = None                 # trim / neutral: sent at the end whatever happened
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._aborted = threading.Event()
        self._thread = None
        self.manual_ok = None             # manual_control robots: the directions check passed (True / False)

    # -- output -------------------------------------------------------------------------------------
    def _start_sender(self):
        self._thread = threading.Thread(target=self._send_loop, name='stand-test', daemon=True)
        self._thread.start()

    def _send_loop(self):
        while not self._stop.wait(1.0 / RATE_HZ):
            with self._lock:
                msg = self._sending
            if msg is not None:
                self.link.send(msg)

    def _hold(self, msg):
        """Send msg now and then at RATE_HZ until the next _hold (a short pulse is never missed)."""
        with self._lock:
            self._sending = msg
            if msg is not None and self._rest is None:
                self._rest = msg
        if msg is not None and not self._stop.is_set():
            self.link.send(msg)

    def _stop_outputs(self):
        """The end (also after an error or Ctrl+C): the rest value a few times, then silence."""
        with self._lock:
            rest, self._sending = self._rest, None
        for _ in range(3):
            if rest is not None:
                self.link.send(rest)
            time.sleep(1.0 / RATE_HZ)

    def _target(self):
        return self.link.target_ids()

    def _rc_msg(self, pwms):
        sysid, compid = self._target()
        return rc_override.override_message(sysid, compid, pwms)

    def _manual_msg(self, throttle, steering):
        profile = self.link.status().target.profile
        sysid, _ = self._target()
        f = profiles.manual_control_fields(profile, throttle, steering)
        return mavlink.MAVLink_manual_control_message(sysid, f['x'], f['y'], f['z'], f['r'], 0)

    def _arm(self, on):
        if self.arm == 'software':
            return True
        try:
            if on:
                profile = self.link.status().target.profile
                if profile.manual_mode is not None:
                    self.link.command(mavlink.MAV_CMD_DO_SET_MODE, *profile.set_mode_params(profile.manual_mode))
                ack = self.link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
            else:
                ack = self.link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, FORCE_DISARM_MAGIC)
        except CommandTimeout:
            self.say('{}: немає відповіді робота'.format('ARM' if on else 'DISARM'))
            return False
        ok = ack.result == mavlink.MAV_RESULT_ACCEPTED
        if not ok:
            self.say('{} відхилено ({})'.format('ARM' if on else 'DISARM', ack.result))
        return ok

    def abort(self):
        """Stop now (teleop's Space): rest a few times, no more pulses; questions still asked return at once."""
        self._aborted.set()
        self._stop.set()
        self._stop_outputs()

    def _pulse(self, msg, rest):
        """ARM (if needed), msg for pulse_s, then rest (trim / neutral) and DISARM."""
        if self._aborted.is_set() or not self._arm(True):
            self._hold(rest)
            return False
        self._hold(msg)
        self._aborted.wait(self.pulse_s)
        self._hold(rest)
        time.sleep(0.3)
        self._arm(False)
        return True

    # -- the test -----------------------------------------------------------------------------------
    def run(self):
        from robot import vehicle_config as vc
        self.say('Перевірка на підставці: підніміть робота так, щоб колеса не торкались землі. '
                 'Ctrl+C (у teleop — Пробіл) — зупинка. Кожен крок: невеликий сигнал {:.0f} % на {:g} с, '
                 'потім стоп.'.format(self.share * 100, self.pulse_s))
        if self.ask('Колеса в повітрі? (так / ні): ').strip().lower() not in YES:
            self.say('Скасовано: колеса мають бути в повітрі')
            return None
        self._start_sender()
        try:
            if self.config is not None and self.config.outputs.method == vc.MANUAL_CONTROL:
                self.manual_ok = self._check_manual()
                return None
            return self._map_channels()
        finally:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(1.0)
            self._stop_outputs()

    def _map_channels(self):
        channels = self.channels or candidate_channels(self.config)
        if not channels:
            self.say('Немає каналів для перевірки')
            return None
        ranges = channel_ranges(self.config, channels)
        trim = {rc: ranges[rc][1] for rc in channels}
        self._rest = self._rc_msg(trim)
        answers = []
        for rc in channels:
            lo, mid, hi = ranges[rc]
            pwm = int(round(mid + self.share * (hi - mid)))
            self.say('RC{}: {} мкс на {:g} с (trim {})'.format(rc, pwm, self.pulse_s, mid))
            if not self._pulse(self._rc_msg({**trim, rc: pwm}), self._rc_msg(trim)):
                return None
            side = SIDES.get(self.ask(SIDE_QUESTION.format(rc)).strip().lower()[:1], 'none')
            direction = None
            if side in ('left', 'right', 'both'):
                direction = DIRS.get(self.ask(DIR_QUESTION.format(rc)).strip().lower()[:1])
            elif side == 'steer':
                direction = DIRS.get(self.ask(STEER_QUESTION.format(rc)).strip().lower()[:1])
            answers.append(Answer(rc, side, direction))
        mapping, why = build_mapping(answers, ranges)
        if mapping is None:
            self.say('Мапінг не складено: ' + why)
            return None
        self.say('Мапінг: ' + why)
        trims = rc_override.trim_values(mapping)
        checks = (('газ уперед', rc_override.mix(mapping, self.share, 0.0), 'Обидві сторони крутились уперед? '),
                  ('кермо вправо', rc_override.mix(mapping, 0.0, self.share),
                   'Робот повернув би вправо (ліві вперед, праві назад; або кермо вправо)? '))
        for name, pwms, question in checks:
            self.say('Перевірка: {} ({})'.format(name, ', '.join('RC{} {}'.format(k, v) for k, v in pwms.items())))
            if not self._pulse(self._rc_msg(pwms), self._rc_msg(trims)):
                return None
            if self.ask(question + '(так / ні): ').strip().lower() not in YES:
                self.say('Перевірка «{}» не пройдена: мапінг не збережено, повторіть перевірку'.format(name))
                return None
        return dataclasses.replace(mapping, verified=True)

    def _check_manual(self):
        neutral = self._rest = self._manual_msg(0.0, 0.0)
        for name, msg, question in (('газ уперед', self._manual_msg(self.share, 0.0), 'Обидві сторони вперед? '),
                                    ('кермо вправо', self._manual_msg(0.0, self.share),
                                     'Робот повернув би вправо? ')):
            self.say('Перевірка MANUAL_CONTROL: ' + name)
            if not self._pulse(msg, neutral):
                return False
            if self.ask(question + '(так / ні): ').strip().lower() not in YES:
                self.say('Перевірка «{}» не пройдена: напрям не той (перевірте SERVOx_REVERSED / MOT_* робота)'.format(
                    name))
                return False
        self.say('MANUAL_CONTROL: напрями правильні')
        return True
