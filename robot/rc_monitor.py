"""What the autopilot does with our RC override (S6.8.2): its RC inputs (RC_CHANNELS) and outputs (SERVO_OUTPUT_RAW).

    monitor = RcMonitor(link)            # subscribes to the link's messages
    monitor.start()                      # SET_MESSAGE_INTERVAL RC_CHANNELS / SERVO_OUTPUT_RAW at 10 Hz
    snap = monitor.snapshot()            # the latest inputs / outputs
    line, verdict = diagnose(rc, sent, snap, params, moved=False)
    monitor.stop()                       # streams off again (-1), unsubscribed

Mission Planner shows the outputs (SERVO_OUTPUT_RAW). An RCINnScaled output is not the input copied: ArduPilot 4.7.3
(SRV_Channel::output_ch) takes norm_input_dz() of the RC channel (its RCn_MIN / TRIM / MAX and the dead zone RCn_DZ)
and maps it onto the output's SERVOn_MIN / TRIM / MAX (pwm_from_angle, truncated). With robot1's RC1 1100 / 1500 /
1900, RC1_DZ 30 and SERVO1 1000 / 1500 / 2000 an input of 1560 becomes 1500 + (1560 - 1530) / (1900 - 1530) * 500 =
1540.5 -> 1540: scaled_output() computes it. A raw RCINn output is the input unchanged.
"""
import dataclasses
import threading
import time

from robot.link import CommandTimeout, _RateLimitedLog
from robot.mavlink_v2 import mavlink

RATE_HZ = 10.0
RESTORE_INTERVAL_US = -1          # after: off on our channel (robot.streams trims unused streams the same way)
SAME_US = 3                        # |a - b| <= this: the same PWM
FUNC_RC_PASSTHRU, FUNC_RCIN1, FUNC_RCIN1_SCALED = 1, 51, 140
MESSAGES = ('RC_CHANNELS', 'SERVO_OUTPUT_RAW')


@dataclasses.dataclass(frozen=True)
class Snapshot:
    rc_in: dict = None            # {rc: pwm} from RC_CHANNELS, None = not received
    rc_t: float = None
    servo: dict = None            # {output: pwm} from SERVO_OUTPUT_RAW
    servo_t: float = None
    rc_count: int = None          # RC_CHANNELS.chancount: > 0 = the autopilot has a receiver's channels (S6.10.3)


def outputs_of(params, rc):
    """[(output, 'raw' | 'scaled')] the autopilot drives from RC channel rc (SERVOn_FUNCTION RCINn / RCINnScaled /
    RCPassThru on output rc). Pure."""
    found = []
    for out in range(1, 17):
        func = int(params.get('SERVO{}_FUNCTION'.format(out), 0) or 0)
        if func == FUNC_RCIN1 + rc - 1 or (func == FUNC_RC_PASSTHRU and out == rc):
            found.append((out, 'raw'))
        elif func == FUNC_RCIN1_SCALED + rc - 1:
            found.append((out, 'scaled'))
    return found


def _p(params, name, default):
    value = params.get(name)
    return default if value is None else int(round(value))


def scaled_output(params, rc, out, pwm_in):
    """The PWM ArduPilot 4.7.3 puts on an RCINnScaled output for input pwm_in (pure; see the module docstring).
    None if the parameters needed (RCn_MIN / TRIM / MAX / DZ) are missing."""
    lo, mid, hi, dz = (params.get('RC{}_{}'.format(rc, s)) for s in ('MIN', 'TRIM', 'MAX', 'DZ'))
    if None in (lo, mid, hi, dz):
        return None
    rev = -1 if _p(params, 'RC{}_REVERSED'.format(rc), 0) else 1
    dz_min, dz_max = mid - dz, mid + dz
    if pwm_in < dz_min and dz_min > lo:
        norm = rev * (pwm_in - dz_min) / (dz_min - lo)
    elif pwm_in > dz_max and hi > dz_max:
        norm = rev * (pwm_in - dz_max) / (hi - dz_max)
    else:
        norm = 0.0
    norm = max(-1.0, min(1.0, norm))
    s_lo, s_mid, s_hi = (_p(params, 'SERVO{}_{}'.format(out, s), d)
                         for s, d in (('MIN', 1100), ('TRIM', 1500), ('MAX', 1900)))
    if _p(params, 'SERVO{}_REVERSED'.format(out), 0):
        norm = -norm
    if norm > 0:
        return s_mid + int(norm * (s_hi - s_mid))
    return s_mid - int(-norm * (s_mid - s_lo))


def diagnose(rc, sent, snap, params, moved=None):
    """(line, verdict) for one channel during a pulse of `sent` us (pure).

    line: «RC1 вхід 1560 → вихід 1 1540» (what the autopilot reports); verdict: where the signal stops —
    the input, the output, or the wheels (moved False: the operator saw nothing turn)."""
    outs = outputs_of(params or {}, rc)
    rc_in = (snap.rc_in or {}).get(rc) if snap is not None else None
    servo = (snap.servo or {}) if snap is not None else {}
    out_text = ', '.join('{} {}'.format(o, servo.get(o, '?')) for o, _kind in outs) or 'немає'
    line = 'RC{} надіслано {} → вхід {} → вихід {}'.format(rc, sent, '?' if rc_in is None else rc_in, out_text)
    if rc_in is None:
        return line, 'RC_CHANNELS не надходить: не видно, чи дійшов override'
    if abs(rc_in - sent) > SAME_US:
        return line, 'вхід не змінився (override не дійшов або його перекриває приймач / інша програма)'
    if not outs:
        return line, 'вхід є, але жоден вихід SERVOn_FUNCTION не бере канал RC{}'.format(rc)
    if not servo:
        return line, 'вхід є; SERVO_OUTPUT_RAW не надходить: виходи не видно'
    changed, expected = [], []
    for out, kind in outs:
        value = servo.get(out)
        trim = _p(params, 'SERVO{}_TRIM'.format(out), 1500)
        if value is not None and abs(value - trim) > SAME_US:
            changed.append(out)
        if kind == 'scaled':
            want = scaled_output(params, rc, out, sent)
            if want is not None and value is not None and abs(value - want) > SAME_US:
                expected.append('вихід {} {} замість очікуваних {}'.format(out, value, want))
    if not changed:
        dz = _p(params, 'RC{}_DZ'.format(rc), 0)
        why = 'мертва зона RC{}_DZ {} мкс'.format(rc, dz) if dz and abs(sent - _p(params, 'RC{}_TRIM'.format(rc),
                                                                                   1500)) <= dz else \
            'failsafe (SERVO_RC_FS_MSK), safety або виходи вимкнено'
        return line, 'вхід є, вихід не змінився (причина: {})'.format(why)
    if expected:
        return line, 'вихід змінився, але не так, як очікувалось: ' + '; '.join(expected)
    if moved is False:
        return line, ('вихід змінився, колеса стоять: мабуть, мертва зона регулятора — спробувати більший '
                      'сигнал')
    return line, 'вихід змінився'


def rc_channels_values(msg):
    """{rc: pwm} of RC_CHANNELS. Without a receiver ArduPilot sends chancount 0 but the override values in the
    channels (S6.8.7, SITL robot1 replica): then every channel with a value (not 0 / UINT16_MAX)."""
    count = msg.chancount if msg.chancount else 18
    values = {ch: getattr(msg, 'chan{}_raw'.format(ch)) for ch in range(1, min(count, 18) + 1)}
    if msg.chancount:
        return values
    return {ch: v for ch, v in values.items() if v not in (0, 65535)}


def receiver_text(snapshot):
    """«є (16 каналів)» / «немає (RC_CHANNELS: 0 каналів)» / None when RC_CHANNELS never came (S6.10.3, S6.10.6).
    ArduPilot reports chancount 0 with no receiver, also while our override drives the channels (S6.8.7)."""
    if snapshot.rc_t is None or snapshot.rc_count is None:
        return None
    if snapshot.rc_count:
        return 'є ({} каналів у RC_CHANNELS): після обриву робот слухатиме його стіки'.format(snapshot.rc_count)
    return 'немає (RC_CHANNELS: 0 каналів)'


class RcMonitor:
    """The target's RC_CHANNELS / SERVO_OUTPUT_RAW while a stand test or a recording needs them."""

    def __init__(self, link, hz=RATE_HZ, restore_hz=None):
        self.link = link
        self.hz = hz
        # S7 C4: {name: Hz} to set on stop instead of off (teleop keeps SERVO_OUTPUT_RAW for the motor delay)
        self.restore_hz = dict(restore_hz or {})
        self._lock = threading.Lock()
        self._snap = Snapshot()
        self._unsubscribe = link.subscribe('message', self._on_message)
        self._errors = _RateLimitedLog('rc monitor: ')
        self.results = {}            # name -> MAV_RESULT / 'timeout' of the last request

    def _interval(self, name, interval_us, wait=True):
        msg_id = getattr(mavlink, 'MAVLINK_MSG_ID_' + name)
        if not wait:                       # teleop: never hold the caller on an ACK
            sysid, compid = self.link.target_ids()
            self.link.send(mavlink.MAVLink_command_long_message(
                sysid, compid, mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, msg_id, interval_us, 0, 0, 0, 0, 0))
            return 'sent'
        try:
            ack = self.link.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, interval_us, timeout=1.0,
                                    attempts=2)
            return ack.result
        except CommandTimeout:
            self._errors('timeout', '%s interval request unanswered', name)
            return 'timeout'

    def start(self, wait=True):
        """Request both messages at hz; wait=True: {name: MAV_RESULT or 'timeout'}, else sent without waiting."""
        for name in MESSAGES:
            self.results[name] = self._interval(name, int(1e6 / self.hz), wait)
        return dict(self.results)

    def stop(self, wait=True):
        try:
            for name in MESSAGES:
                hz = self.restore_hz.get(name, 0)
                self._interval(name, int(1e6 / hz) if hz > 0 else RESTORE_INTERVAL_US, wait)
        finally:
            self._unsubscribe()

    def snapshot(self):
        with self._lock:
            return self._snap

    def _on_message(self, msg, now):
        mtype = msg.get_type()
        if mtype not in MESSAGES:
            return
        try:
            target = self.link.target_ids()
        except (AttributeError, RuntimeError):
            target = None
        if target is not None and target[0] and msg.get_srcSystem() != target[0]:
            return
        with self._lock:
            if mtype == 'RC_CHANNELS':
                values = rc_channels_values(msg)
                self._snap = dataclasses.replace(self._snap, rc_in=values, rc_t=now, rc_count=msg.chancount)
            elif getattr(msg, 'port', 0) == 0:
                values = {o: getattr(msg, 'servo{}_raw'.format(o), 0) for o in range(1, 17)}
                self._snap = dataclasses.replace(self._snap, servo={o: v for o, v in values.items() if v},
                                                 servo_t=now)

    def wait_fresh(self, after, timeout=0.5):
        """The snapshot once both messages arrived after `after` (perf_counter), or the latest at the timeout."""
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            snap = self.snapshot()
            if (snap.rc_t or 0) > after and (snap.servo_t or 0) > after:
                return snap
            time.sleep(0.02)
        return self.snapshot()
