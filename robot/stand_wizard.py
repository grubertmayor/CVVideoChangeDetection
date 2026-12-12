"""Stand test (S6.7.5, S6.8.2): with the wheels lifted, find which RC channel drives which wheels and in which
direction, or check a mapping the operator set by hand.

    test = StandTest(link, config, ask=input_fn, say=print_fn, monitor=RcMonitor(link))
    mapping = test.run()           # RcMapping (verified) saved by the caller, or None
    test = StandTest(..., mapping=stored)    # --check: four steps with that mapping

S6.8.2: the pulse is AMPLITUDE (30 %) of the channel's half-range (robot1's ESCs start near 1600 us of 1500..1900, so
the S6.7.5 15 % never turned a wheel); when no wheel moved, +STEP_UP_BY (45 %, then 60 %) after the operator agrees.
With a monitor (robot.rc_monitor) each pulse shows what the autopilot reports, «RC1 надіслано 1620 → вхід 1620 →
вихід 1 1594», and where the signal stops (input / output / the ESC dead band). The smallest amplitude that moved
the wheels is kept per channel (ChannelMap.moved_at): the dead-band hint.

The check (mapping given): throttle forward, throttle back, steering right, steering left, each a pulse; the
operator says what the left / right wheels did; check_verdict compares with the expected pattern and says which
channel to reverse or which roles to swap. Only a mapping that passes is returned (verified).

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

STEP_SHARE = 0.30
STEP_UP_BY = 0.15                 # no wheel moved: offer +15 points (30 -> 45 -> 60 %), never above the range
AMPLITUDE_RANGE = (0.05, 0.60)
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
WHEELS_QUESTION = ('{}: що робили колеса? Дві літери — ліві, потім праві: в — вперед, н — назад, с — стоять '
                   '(напр. вн); керовані колеса: кп / кл (повернули вправо / вліво): ')
STEP_UP_QUESTION = '{}: колеса стоять. Спробувати сильніший сигнал {:.0f} %? (так / ні): '
DEADBAND_MARGIN = 0.05            # S6.8.3: compensation = the smallest amplitude that moved the wheels minus this
DEADBAND_QUESTION = ('Колеса рушали лише від {}. Увімкнути компенсацію мертвої зони регулятора ({}): перші '
                     'міліметри стіка одразу дають край зони? (так / ні): ')
CHECK_STEPS = (('forward', 'газ уперед', 1, 0), ('back', 'газ назад', -1, 0), ('right', 'кермо вправо', 0, 1),
               ('left', 'кермо вліво', 0, -1))
EXPECTED = {'forward': ('f', 'f'), 'back': ('b', 'b'), 'right': ('f', 'b'), 'left': ('b', 'f')}
STEER_EXPECTED = {'right': ('steer', 'right'), 'left': ('steer', 'left')}
WHEEL_LETTERS = {'в': 'f', 'f': 'f', 'н': 'b', 'b': 'b', 'с': 's', 's': 's', 'c': 's'}
SIDE_TEXT = {'f': 'вперед', 'b': 'назад', 's': 'стоять'}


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


def parse_wheels(text):
    """('f' | 'b' | 's', same) for the left / right wheels, ('steer', 'right' | 'left'), or None (not understood)."""
    t = ''.join(ch for ch in (text or '').strip().lower() if ch not in ' ,;/')
    if t in ('кп', 'sr'):
        return 'steer', 'right'
    if t in ('кл', 'sl'):
        return 'steer', 'left'
    if len(t) == 2 and all(ch in WHEEL_LETTERS for ch in t):
        return WHEEL_LETTERS[t[0]], WHEEL_LETTERS[t[1]]
    return None


def _chans(mapping, role):
    return [c for c in mapping.channels if c.role == role]


def _names(channels):
    return ', '.join('RC{}'.format(c.rc) for c in channels)


def _reverse_advice(channels):
    on = [c for c in channels if c.reverse]
    off = [c for c in channels if not c.reverse]
    parts = []
    if off:
        parts.append('--reverse ' + ','.join(str(c.rc) for c in off))
    if on:
        parts.append('зняти реверс з ' + _names(on))
    return ' і '.join(parts)


def check_verdict(mapping, observed):
    """(ok, [advice]) for the four check steps (pure). observed {'forward' | 'back' | 'right' | 'left': the
    parse_wheels answer}. Expected: forward both sides forward, back both back, right left side forward and right
    side back (or the steered wheels right), left the opposite. The advice names the channels to reverse or the
    roles to swap, as robot_setup --manual flags."""
    advice = []
    missing = [k for k, _n, _t, _s in CHECK_STEPS if observed.get(k) is None]
    if missing:
        return False, ['не всі кроки пройдено: ' + ', '.join(missing)]
    f, b, r, l = (observed[k] for k in ('forward', 'back', 'right', 'left'))
    if mapping.mixing == rc_override.DIRECT:
        thr, st = _chans(mapping, 'throttle'), _chans(mapping, 'steering')
        swap = 'поміняйте ролі: --throttle {} --steering {}'.format(
            ','.join(str(c.rc) for c in st), ','.join(str(c.rc) for c in thr))
        if f == ('b', 'b'):
            advice.append('газ уперед крутить колеса назад: реверс газу — {}'.format(_reverse_advice(thr)))
        elif f in (('f', 'b'), ('b', 'f')) or f[0] == 'steer':
            advice.append('газ крутить сторони в різні боки (або повертає кермо): це канал керма — ' + swap)
            return False, advice
        elif f == ('s', 's'):
            advice.append('на газ колеса стоять: канал газу {} не той, або сигнал у мертвій зоні регулятора '
                          '(--amplitude 45 / 60)'.format(_names(thr)))
        elif f != ('f', 'f'):
            advice.append('на газ уперед ліві {}, праві {}: одна сторона не працює або має інший канал'.format(
                SIDE_TEXT[f[0]], SIDE_TEXT[f[1]]))
        if r in (('f', 'f'), ('b', 'b')):
            advice.append('кермо крутить обидві сторони в один бік: це канал газу — ' + swap)
        elif r in (('b', 'f'), ('steer', 'left')):
            advice.append('кермо вправо повертає вліво: реверс керма — {}'.format(_reverse_advice(st)))
        elif r == ('s', 's'):
            advice.append('на кермо колеса стоять: канал керма {} не той, або мертва зона регулятора'.format(
                _names(st)))
        elif r not in (('f', 'b'), ('steer', 'right')):
            advice.append('на кермо вправо ліві {}, праві {}: очікувалось ліві вперед, праві назад'.format(
                SIDE_TEXT.get(r[0], r[0]), SIDE_TEXT.get(r[1], r[1])))
    else:
        left, right = _chans(mapping, 'left'), _chans(mapping, 'right')
        if f == ('f', 'f') and r == ('b', 'f'):
            advice.append('сторони переплутані: поміняйте --left {} --right {}'.format(
                ','.join(str(c.rc) for c in right), ','.join(str(c.rc) for c in left)))
            return False, advice
        for i, (side, chans) in enumerate((('ліві', left), ('праві', right))):
            if f[i] == 'b':
                advice.append('на газ уперед {} колеса крутяться назад: {}'.format(side, _reverse_advice(chans)))
            elif f[i] == 's':
                advice.append('на газ уперед {} колеса стоять: канали {} не на цих колесах, або мертва зона '
                              'регулятора (--amplitude 45 / 60)'.format(side, _names(chans)))
            elif f[i] == 'steer':
                advice.append('tank не повертає кермо: для керованих коліс потрібен --manual direct')
        if not advice and r not in (('f', 'b'),):
            advice.append('на кермо вправо ліві {}, праві {}: очікувалось ліві вперед, праві назад'.format(
                SIDE_TEXT.get(r[0], r[0]), SIDE_TEXT.get(r[1], r[1])))
    if not advice:
        if b != EXPECTED['back']:
            advice.append('уперед правильно, але на газ назад ліві {}, праві {}: регулятор без реверсу або мертва '
                          'зона назад більша (--amplitude)'.format(SIDE_TEXT.get(b[0], b[0]),
                                                                  SIDE_TEXT.get(b[1], b[1])))
        if l not in (EXPECTED['left'], STEER_EXPECTED['left']):
            advice.append('вправо правильно, але на кермо вліво ліві {}, праві {}: регулятор без реверсу або '
                          'мертва зона'.format(SIDE_TEXT.get(l[0], l[0]), SIDE_TEXT.get(l[1], l[1])))
    return not advice, advice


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
    def __init__(self, link, config, ask, say, arm=None, pulse_s=PULSE_S, share=STEP_SHARE, channels=None,
                 monitor=None, mapping=None, offer_deadband=False):
        self.link, self.config = link, config
        self.ask, self.say = ask, say
        self.arm = arm or rc_override.arm_rule(config)[0]
        self.pulse_s, self.share = pulse_s, share
        self.channels = channels
        self.monitor = monitor            # robot.rc_monitor.RcMonitor, or None: no diagnostics
        self.mapping = mapping            # given: the check (S6.8.2), else discovery
        self.offer_deadband = offer_deadband   # S6.8.3: after a pass, offer the measured dead band compensation
        self.params = config.params if config is not None else {}
        self._snap = None                 # what the monitor saw at the end of the last pulse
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
        force = self.arm == 'force'               # S6.8.5: --arm force, confirmed by the caller
        try:
            if on:
                profile = self.link.status().target.profile
                if profile.manual_mode is not None:
                    self.link.command(mavlink.MAV_CMD_DO_SET_MODE, *profile.set_mode_params(profile.manual_mode))
                if force:
                    self.say('Примусовий ARM (21196): перевірки автопілота обійдено')
                ack = self.link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, *((1, FORCE_DISARM_MAGIC) if force else (1,)))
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
        self._snap = self.monitor.snapshot() if self.monitor is not None else None
        self._hold(rest)
        time.sleep(0.3)
        self._arm(False)
        return True

    # -- the test -----------------------------------------------------------------------------------
    def _diagnose(self, pwms, moved=None):
        """Say what the autopilot reported for the channels moved from trim in the last pulse."""
        if self.monitor is None:
            return
        from robot import rc_monitor
        for rc, pwm in pwms.items():
            line, verdict = rc_monitor.diagnose(rc, pwm, self._snap, self.params, moved=moved)
            self.say('  {}: {}'.format(line, verdict))

    @staticmethod
    def _next_share(share):
        if share >= AMPLITUDE_RANGE[1] - 1e-9:
            return None
        return min(AMPLITUDE_RANGE[1], round(share + STEP_UP_BY, 2))

    def run(self):
        from robot import vehicle_config as vc
        self.say('Перевірка на підставці: підніміть робота так, щоб колеса не торкались землі. '
                 'Ctrl+C (у teleop — Пробіл) — зупинка. Кожен крок: сигнал {:.0f} % на {:g} с, '
                 'потім стоп.'.format(self.share * 100, self.pulse_s))
        if self.ask('Колеса в повітрі? (так / ні): ').strip().lower() not in YES:
            self.say('Скасовано: колеса мають бути в повітрі')
            return None
        self._start_sender()
        try:
            if self.config is not None and self.config.outputs.method == vc.MANUAL_CONTROL:
                self.manual_ok = self._check_manual()
                return None
            if self.mapping is not None:
                return self._check_mapping(self.mapping)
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
        answers, moved_at, share = {}, {}, self.share
        while True:
            for rc in [c for c in channels if c not in moved_at]:
                lo, mid, hi = ranges[rc]
                pwm = int(round(mid + share * (hi - mid)))
                self.say('RC{}: {} мкс на {:g} с (trim {}, {:.0f} %)'.format(rc, pwm, self.pulse_s, mid, share * 100))
                if not self._pulse(self._rc_msg({**trim, rc: pwm}), self._rc_msg(trim)):
                    return None
                self._diagnose({rc: pwm})
                side = SIDES.get(self.ask(SIDE_QUESTION.format(rc)).strip().lower()[:1], 'none')
                direction = None
                if side in ('left', 'right', 'both'):
                    direction = DIRS.get(self.ask(DIR_QUESTION.format(rc)).strip().lower()[:1])
                elif side == 'steer':
                    direction = DIRS.get(self.ask(STEER_QUESTION.format(rc)).strip().lower()[:1])
                else:
                    self._diagnose({rc: pwm}, moved=False)
                answers[rc] = Answer(rc, side, direction)
                if side != 'none':
                    moved_at[rc] = share
            bigger = self._next_share(share)
            if moved_at or bigger is None:
                break
            if self.ask(STEP_UP_QUESTION.format('Жоден канал', bigger * 100)).strip().lower() not in YES:
                break
            share = bigger
        mapping, why = build_mapping([answers[rc] for rc in channels], ranges)
        if mapping is None:
            self.say('Мапінг не складено: ' + why)
            return None
        mapping = dataclasses.replace(mapping, channels=tuple(
            dataclasses.replace(c, moved_at=moved_at.get(c.rc)) for c in mapping.channels))
        self.say('Мапінг: ' + why)
        trims = rc_override.trim_values(mapping)
        checks = (('газ уперед', rc_override.mix(mapping, share, 0.0), 'Обидві сторони крутились уперед? '),
                  ('кермо вправо', rc_override.mix(mapping, 0.0, share),
                   'Робот повернув би вправо (ліві вперед, праві назад; або кермо вправо)? '))
        for name, pwms, question in checks:
            self.say('Перевірка: {} ({})'.format(name, ', '.join('RC{} {}'.format(k, v) for k, v in pwms.items())))
            if not self._pulse(self._rc_msg(pwms), self._rc_msg(trims)):
                return None
            if self.ask(question + '(так / ні): ').strip().lower() not in YES:
                self.say('Перевірка «{}» не пройдена: мапінг не збережено, повторіть перевірку'.format(name))
                return None
        return self._with_deadband(dataclasses.replace(mapping, verified=True))

    def _check_mapping(self, mapping):
        """S6.8.2 --check: four steps with this mapping; the verified mapping (with moved_at) or None."""
        self.say('Перевірка мапінгу {}: 4 кроки — газ уперед, газ назад, кермо вправо, кермо вліво'.format(
            mapping.describe()))
        trims = rc_override.trim_values(mapping)
        self._rest = self._rc_msg(trims)
        observed, moved_at = {}, {}
        share = self.share                # a step that needed more keeps it for the next steps
        for key, name, t, st in CHECK_STEPS:
            while True:
                pwms = rc_override.mix(mapping, t * share, st * share)
                self.say('{} ({:.0f} %): {}'.format(name, share * 100, ', '.join(
                    'RC{} {}'.format(k, v) for k, v in pwms.items())))
                if not self._pulse(self._rc_msg(pwms), self._rc_msg(trims)):
                    return None
                moving = {rc: v for rc, v in pwms.items() if v != trims[rc]}
                self._diagnose(moving)
                answer = None
                for _ in range(3):
                    answer = parse_wheels(self.ask(WHEELS_QUESTION.format(name)))
                    if answer is not None or self._aborted.is_set():
                        break
                    self.say('Не зрозумів: дві літери з в / н / с (ліві, праві), або кп / кл')
                if answer is None:
                    return None
                bigger = self._next_share(share)
                if answer == ('s', 's'):
                    self._diagnose(moving, moved=False)
                    if bigger is not None and self.ask(STEP_UP_QUESTION.format(name, bigger * 100)).strip().lower() \
                            in YES:
                        share = bigger
                        continue
                else:
                    for rc in moving:
                        moved_at[rc] = min(moved_at.get(rc, 1.0), share)
                break
            observed[key] = answer
        ok, advice = check_verdict(mapping, observed)
        for line in advice:
            self.say('Порада: ' + line)
        if not ok:
            self.say('Перевірка не пройдена: мапінг не позначено перевіреним. Виправте його (robot_setup --manual '
                     '...) і повторіть --check')
            return None
        self.say('Перевірка пройдена: усі 4 кроки правильні')
        return self._with_deadband(dataclasses.replace(mapping, verified=True, channels=tuple(
            dataclasses.replace(c, moved_at=moved_at.get(c.rc, c.moved_at)) for c in mapping.channels)))

    def _with_deadband(self, mapping):
        """S6.8.3: offer deadband = moved_at - DEADBAND_MARGIN for channels without one (operator agrees)."""
        bands = {c.rc: round(min(rc_override.MAX_DEADBAND, c.moved_at - DEADBAND_MARGIN), 2) for c in mapping.channels
                 if self.offer_deadband and c.moved_at and not c.deadband and c.moved_at > DEADBAND_MARGIN}
        if not bands:
            return mapping
        moved = ', '.join('RC{} {:.0f} %'.format(c.rc, c.moved_at * 100) for c in mapping.channels if c.rc in bands)
        new = ', '.join('RC{} {:.0f} %'.format(rc, v * 100) for rc, v in bands.items())
        if self.ask(DEADBAND_QUESTION.format(moved, new)).strip().lower() not in YES:
            self.say('Компенсацію не ввімкнено (можна задати: robot_setup --manual ... --deadband)')
            return mapping
        self.say('Компенсація мертвої зони: ' + new)
        return dataclasses.replace(mapping, channels=tuple(
            dataclasses.replace(c, deadband=bands.get(c.rc, c.deadband)) for c in mapping.channels))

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
