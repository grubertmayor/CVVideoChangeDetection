"""Teleop: the TX12 (a ControlInput source) drives the robot over MAVLink. Qt-free, own threads.

    teleop = Teleop(link, telemetry, journal, mapper, TeleopSettings()).start()
    teleop.status()             # TeleopStatus snapshot, thread-safe
    teleop.close()              # neutral x3, stop; never disarms

Send loop (thread 'teleop-send'): at control_rate_hz on a monotonic schedule (time.perf_counter; a late
tick skips the missed slots, never bursts). Each tick reads the latest ControlInput snapshot (never waits
for the joystick thread) and sends one MANUAL_CONTROL to the link's target, fields from the target's
profile (robot.profiles.manual_control_fields; throttle_scale / steering_scale are already applied by
ControlMapper, so they are not applied twice here). It measures its own rate and interval p50 / p95 / max.

When it sends:
- only while the link has a target whose profile has a MANUAL_CONTROL mapping and the joystick is
  connected; joystick lost -> neutral for neutral_on_loss_s, then silence, so the robot's own timeout
  (ArduPilot RC_OVERRIDE_TIME, docs/robot_contract.md item 5) stops it;
- link LOST -> it keeps sending what the joystick says (UDP: packets may arrive when it recovers);
  journaled once per loss;
- estop ON -> neutral, always.

Commands (thread 'teleop-cmd', so a COMMAND_LONG waiting for its ACK never delays MANUAL_CONTROL):
- ARM request (an edge from ControlInput.take_requests()): executed only with the link CONNECTED or
  DEGRADED, the joystick connected, estop OFF and throttle and steering output 0 with the sticks centred
  (a stick held at 0 until it passes through zero, e.g. after estop OFF, counts as off centre); otherwise rejected
  locally («Арм відхилено: ...» in the journal) and the switch needs a fresh OFF -> ON edge. The checks
  run again when the ARM leaves the command queue (it may wait behind a slow command on a bad link), and
  an ARM that waited longer than ARM_REQUEST_MAX_AGE_S is dropped.
- DISARM request: sent at once, never blocked locally; it drops a pending ARM.
- Estop ON edge: neutral at once (send loop), then DISARM and mode HOLD (each with ACK; DISARM first so a
  HOLD without an ACK cannot delay it); a DENIED / FAILED DISARM is retried once with the force magic
  21196 when estop_force_disarm (journaled). Estop already ON at the first tick is not an edge (neutral
  only, journaled). While estop is ON the mode switch sends nothing. Estop
  OFF does nothing on the robot (re-arm needs a fresh arm switch edge, ControlMapper).
- Mode switch: a position change sends MAV_CMD_DO_SET_MODE for the mapped mode name (profile numbers);
  a spare position (no name) does nothing; a name the profile lacks is journaled. Start / reconnect
  never apply the switch: status().mode_mismatch says «режим на пульті X, у робота Y» while they differ
  (not while our mode command is within our_command_window_s).
- Every arm / mode command is announced to the journal first (expect_armed / expect_mode with
  our_command_window_s), so the robot's change is journaled «нашою командою»; its result goes to
  journal.command() (DENIED / FAILED paired with the robot's STATUSTEXT).

close() sends neutral 3 times and stops within 0.5 s. It does NOT disarm by itself (a DISARM / estop the
operator requested but not yet executed is sent once, without waiting for its ACK): closing the program must not
change the robot's state; the robot's own timeout stops it. A command still waiting for its ACK is
abandoned (its thread is a daemon).

Unverified profiles (PX4): the first MANUAL_CONTROL to such a target journals the profile's note
(COM_RC_IN_MODE); armed in its manual mode with |throttle| >= UNVERIFIED_THROTTLE for UNVERIFIED_S
while the ground speed stays below UNVERIFIED_SPEED journals once that it seems to ignore MANUAL_CONTROL.
"""
import collections
import dataclasses
import logging
import math
import statistics
import threading
import time

from robot import profiles
from robot.control_input import (CAMERA_SWAP_REQUEST, HOLD_CONNECT, HOLD_DEADMAN, HOLD_ESTOP, HOLD_STEER_CONNECT,
                                 HOLD_STEER_ESTOP, JOYSTICK)
from robot.journal import ERROR, INFO, OPERATOR, WARNING
from robot.link import CommandTimeout, LinkState, _RateLimitedLog, enum_name
from robot.mavlink_v2 import mavlink
from robot.settings import TeleopSettings

log = logging.getLogger(__name__)

FORCE_DISARM_MAGIC = 21196
CLOSE_NEUTRAL_COUNT = 3
CLOSE_BUDGET_S = 0.5
STATS_WINDOW_S = 10.0
MIN_GAP = 0.25                        # of a period: a slot closer than this to the previous send is skipped
SLEEP_CHUNK_S = 0.1                   # the send thread checks for close() at least this often
LIVE = (LinkState.CONNECTED, LinkState.DEGRADED)
UNVERIFIED_THROTTLE = 0.3
UNVERIFIED_S = 3.0
UNVERIFIED_SPEED = 0.05               # m/s
CHECK_EVERY = 5                       # the unverified-profile check runs every this many ticks

ARM_REJECTED = 'Арм відхилено: {}'
ARM_REQUEST_MAX_AGE_S = 1.0           # an ARM that waited longer in the command queue is not sent
# a held output is 0 but the stick is still off centre (it has not passed through zero yet): no ARM
THROTTLE_HOLDS = (HOLD_CONNECT, HOLD_ESTOP, HOLD_DEADMAN)
STEERING_HOLDS = (HOLD_STEER_CONNECT, HOLD_STEER_ESTOP)
NO_LINK = 'немає зв’язку з роботом'
JOYSTICK_OFF = 'пульт відключено'
ESTOP = 'аварійна зупинка'
THROTTLE_NOT_ZERO = 'газ не в нулі'
STEERING_NOT_ZERO = 'кермо не в нулі'
NEEDS_EDGE = ' (потрібне нове перемикання ARM)'
NOT_SENDING_NO_TARGET = 'робот не знайдений (немає цілі)'
NOT_SENDING_NO_MAPPING = 'профіль {} не має MANUAL_CONTROL'
NOT_SENDING_JOYSTICK = 'пульт не підключено'
NOT_SENDING_LOST = 'пульт відключено: тиша, робот зупиниться за своїм таймаутом'
NOT_SENDING_CLOSED = 'зупинено'


@dataclasses.dataclass(frozen=True)
class TeleopStatus:
    sending: bool = False
    not_sending: str = None            # why not (None while sending)
    output_note: str = None            # why the sent values are neutral ('аварійна зупинка', 'пульт відключено')
    throttle_in: float = 0.0           # ControlInput
    steering_in: float = 0.0
    last_fields: dict = None           # the last MANUAL_CONTROL {'x', 'y', 'z', 'r'}
    last_sent_age_s: float = None
    sent: int = 0
    send_failures: int = 0             # link.send() returned False (no socket)
    rate_hz: float = None              # measured over the last STATS_WINDOW_S
    interval_p50_s: float = None
    interval_p95_s: float = None
    interval_max_s: float = None
    skipped_slots: int = 0             # slots skipped because a tick was late
    link_state: LinkState = None
    profile: str = None
    armed: bool = None                 # from telemetry (HEARTBEAT), with staleness
    armed_stale: bool = True
    mode: str = None
    mode_stale: bool = True
    mode_mismatch: str = None          # «режим на пульті MANUAL, у робота HOLD»
    estop: bool = False
    last_command: str = None
    last_result: str = None
    command_pending: str = None
    throttle_blocked: str = None
    steering_blocked: str = None
    arm_blocked: str = None            # the last local ARM rejection (until the next accepted ARM)


class Teleop:
    def __init__(self, link, telemetry, journal, control_source, settings=None):
        self.link = link
        self.telemetry = telemetry
        self.journal = journal
        self.control = control_source
        self.settings = (settings or TeleopSettings()).validate()
        self._period = 1.0 / self.settings.control_rate_hz
        self._lock = threading.Lock()
        self._cmd_cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._send_thread = None
        self._cmd_thread = None
        self._errors = _RateLimitedLog()
        self._pending = []                 # ('arm',) / ('disarm',) / ('estop',) / ('mode', number, name)
        self._running_cmd = None
        status = link.status()
        self._target = status.target
        self._unsubscribe = [link.subscribe('target', self._on_target)]
        # send-loop state (send thread only, copied out under the lock)
        self._sent_times = collections.deque()
        self._sent = 0
        self._send_failures = 0
        self._skipped = 0
        self._last_fields = None
        self._last_sent_t = None
        self._sending, self._not_sending, self._output_note = False, NOT_SENDING_JOYSTICK, None
        self._input = None                 # the last ControlInput
        self._joystick_lost_at = None      # perf_counter when the joystick went away (after being connected)
        self._ever_connected = False
        self._estop_prev = None            # None until the first tick
        self._mode_prev = None             # mode switch position at the previous connected tick
        self._mode_cmd_at = None           # perf_counter of our last mode command
        self._link_lost_noted = False
        self._warned_targets = set()
        self._unverified_since = None
        self._unverified_reported = set()
        self._tick_n = 0
        self._last_command = self._last_result = None
        self._arm_blocked = None

    # -- lifecycle ------------------------------------------------------------------------------
    def start(self):
        if self._send_thread is not None:
            raise RuntimeError('Teleop already started')
        self._cmd_thread = threading.Thread(target=self._run_commands, name='teleop-cmd', daemon=True)
        self._send_thread = threading.Thread(target=self._run_send, name='teleop-send', daemon=True)
        self._cmd_thread.start()
        self._send_thread.start()
        return self

    def close(self):
        """Stop sending (neutral 3 times first). Does not disarm. Returns within CLOSE_BUDGET_S."""
        if self._stop.is_set():
            return
        t0 = time.perf_counter()
        self._stop.set()
        if self._send_thread is not None and self._send_thread is not threading.current_thread():
            self._send_thread.join(max(0.0, CLOSE_BUDGET_S * 0.6 - (time.perf_counter() - t0)))
        with self._cmd_cond:
            dropped = [p[0] for p in self._pending]
            self._pending = []
            self._cmd_cond.notify_all()
        if any(kind in ('estop', 'disarm') for kind in dropped) and self._target is not None:
            # the operator asked for it before closing: one DISARM without waiting for its ACK
            self.link.send(mavlink.MAVLink_command_long_message(
                self._target.sysid, self._target.compid, mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 0, 0, 0, 0, 0, 0, 0))
            self.journal.add(WARNING, 'teleop', 'Закриття: запитаний DISARM надіслано один раз без очікування ACK')
        elif dropped:
            self.journal.add(WARNING, 'teleop', 'Закриття: не виконано команди {}'.format(', '.join(dropped)))
        profile = self._profile()
        if self._target is not None and profile is not None and profile.manual is not None:
            for _ in range(CLOSE_NEUTRAL_COUNT):
                self._send_fields(profiles.neutral_fields(profile), stats=False)
        if self._cmd_thread is not None and self._cmd_thread is not threading.current_thread():
            self._cmd_thread.join(max(0.0, CLOSE_BUDGET_S - 0.05 - (time.perf_counter() - t0)))
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        with self._lock:
            self._sending, self._not_sending = False, NOT_SENDING_CLOSED

    def _on_target(self, ident):
        self._target = ident
        self._unverified_since = None

    def _profile(self):
        target = self._target
        return target.profile if target is not None else None

    # -- the send loop --------------------------------------------------------------------------
    def _run_send(self):
        """Slots on a fixed grid (no drift). A slot closer than MIN_GAP periods to the end of the previous
        tick (a late wake-up or a slow send) is skipped, so two messages are never closer than that.

        Measured (10 s, Windows, Python 3.12): idle 25.0 Hz p95 40.4 ms; an OpenCV load thread (releases
        the GIL) 25.0 Hz p95 41.8 ms; one pure-Python thread 23.4 Hz p95 62.8 ms; pybgs SuBSENSE in another
        thread holds the GIL per frame: the rate falls to the detector's frame rate (7.1 Hz at 7.1 frames/s).
        Inside Frameguard this loop needs its own process."""
        period = self._period
        next_t = time.perf_counter()
        while not self._stop.is_set():
            now = time.perf_counter()
            if now < next_t:
                time.sleep(min(next_t - now, SLEEP_CHUNK_S))
                continue
            try:
                self._tick(now)
            except Exception as exc:               # a bug must not stop the control loop silently
                self._errors('tick', 'teleop tick failed: %s', exc)
            next_t += period
            earliest = time.perf_counter() + period * MIN_GAP
            if next_t < earliest:
                missed = math.ceil((earliest - next_t) / period)
                next_t += missed * period
                with self._lock:
                    self._skipped += missed

    def _tick(self, now):
        both = getattr(self.control, 'snapshot_and_requests', None)
        if both is not None:                       # one lock: an estop edge never splits across two ticks
            c, requests = both()
        else:
            requests = self.control.take_requests()
            c = self.control.snapshot()
        state = self.link.state
        target = self._target
        profile = target.profile if target is not None else None
        self._tick_n += 1
        self._note_link(state)
        if self._estop_prev is None:               # the first tick: estop already ON is not an edge
            if c.estop:
                self.journal.add(WARNING, 'teleop', 'Аварійна зупинка вже увімкнена на старті: надсилаю нейтраль')
            self._estop_prev = c.estop
        estop_edge = c.estop and not self._estop_prev
        self._estop_prev = c.estop
        if estop_edge:
            self._enqueue(('estop',))
        for request in requests:
            kind = request[0]
            if not (kind == 'disarm' and estop_edge and not getattr(request, 'note', None)):
                self._journal_request(request)        # an SF disarm in the estop's tick is not sent
            if kind == 'arm':
                self._arm_request(c, state)
            elif kind == 'disarm' and not estop_edge:     # the estop sequence disarms by itself
                self._enqueue(('disarm',))
        self._mode_switch(c, profile, now)
        # what to send
        fields, note, why_not = None, None, None
        if target is None:
            why_not = NOT_SENDING_NO_TARGET
        elif profile.manual is None:
            why_not = NOT_SENDING_NO_MAPPING.format(profile.name)
        elif c.connected:
            self._ever_connected, self._joystick_lost_at = True, None
            if c.estop:
                fields, note = profiles.neutral_fields(profile), ESTOP
            else:
                fields = profiles.manual_control_fields(profile, c.throttle, c.steering)
        elif not self._ever_connected:
            why_not = NOT_SENDING_JOYSTICK
        else:
            if self._joystick_lost_at is None:
                self._joystick_lost_at = now
            if now - self._joystick_lost_at < self.settings.neutral_on_loss_s:
                fields, note = profiles.neutral_fields(profile), JOYSTICK_OFF
            else:
                why_not = NOT_SENDING_LOST
        if fields is not None:
            self._send_fields(fields, target)
            self._check_unverified(c, profile, target, now)
        with self._lock:
            self._input = c
            self._sending, self._not_sending, self._output_note = fields is not None, why_not, note

    def _send_fields(self, fields, target=None, stats=True):
        """One MANUAL_CONTROL; stats=False (close()'s neutral burst) keeps it out of `sent` and the rate."""
        target = target or self._target
        msg = mavlink.MAVLink_manual_control_message(target.sysid, fields['x'], fields['y'], fields['z'],
                                                     fields['r'], 0)
        ok = self.link.send(msg)
        t = time.perf_counter()
        with self._lock:
            if not ok:                             # not sent (no socket): not counted as sent
                self._send_failures += 1
                return False
            self._last_fields, self._last_sent_t = dict(fields), t
            if not stats:
                return ok
            self._sent += 1
            self._sent_times.append(t)
            while self._sent_times and self._sent_times[0] < t - STATS_WINDOW_S:
                self._sent_times.popleft()
        return ok

    def _note_link(self, state):
        if state == LinkState.LOST and not self._link_lost_noted:
            self._link_lost_noted = True
            self.journal.add(WARNING, 'teleop', 'Зв’язок втрачено: продовжую надсилати керування з пульта')
        elif state in LIVE:
            self._link_lost_noted = False

    def _check_unverified(self, c, profile, target, now):
        if profile.manual.verified:
            return
        key = (target.sysid, target.compid)
        if key not in self._warned_targets:
            self._warned_targets.add(key)
            self.journal.add(WARNING, 'teleop', 'Профіль {}: {}'.format(profile.name, profile.manual.note))
        if self._tick_n % CHECK_EVERY or key in self._unverified_reported:
            return
        snap = self.telemetry.snapshot()
        speed = snap.ground_speed
        status = self.link.status()
        driving = (abs(c.throttle) >= UNVERIFIED_THROTTLE and not c.estop and status.armed
                   and not status.vehicle_state_stale and status.custom_mode == profile.manual_mode)
        if not driving or speed.value is None or speed.stale or speed.value >= UNVERIFIED_SPEED:
            self._unverified_since = None
            return
        if self._unverified_since is None:
            self._unverified_since = now
        elif now - self._unverified_since >= UNVERIFIED_S:
            self._unverified_reported.add(key)
            self.journal.add(ERROR, 'teleop', 'Профіль {}: робот, схоже, ігнорує MANUAL_CONTROL (газ {:.0f} % '
                             '{:.0f} с, швидкість {:.2f} м/с). {}'.format(profile.name, c.throttle * 100,
                                                                           UNVERIFIED_S, speed.value,
                                                                           profile.manual.note))

    # -- requests -------------------------------------------------------------------------------
    def _operator(self, source, what):
        """An operator action in the journal (S4.6.1): «Пульт: SF → ARM (запит)»."""
        self.journal.add(INFO, OPERATOR, '{} → {}'.format(source or JOYSTICK, what))

    def _journal_request(self, request):
        kind = request[0]
        source, note = getattr(request, 'source', None), getattr(request, 'note', None)
        if note:
            self._operator(source, note)
        elif kind == 'arm':
            self._operator(source, 'ARM (запит)')
        elif kind == 'disarm':
            self._operator(source, 'DISARM')
        elif kind == CAMERA_SWAP_REQUEST:
            self._operator(source, 'камери поміняно')

    def _arm_block_reason(self, c, state):
        reason = None
        if state not in LIVE:
            reason = NO_LINK
        elif not c.connected:
            reason = JOYSTICK_OFF
        elif c.estop:
            reason = ESTOP
        elif c.throttle != 0.0 or c.throttle_blocked in THROTTLE_HOLDS:
            reason = THROTTLE_NOT_ZERO
        elif c.steering != 0.0 or c.steering_blocked in STEERING_HOLDS:
            reason = STEERING_NOT_ZERO
        return reason

    def _reject_arm(self, reason, suffix=''):
        text = ARM_REJECTED.format(reason)
        with self._lock:
            self._arm_blocked = text
        self.journal.add(ERROR, 'teleop', text + suffix + NEEDS_EDGE)

    def _arm_request(self, c, state):
        reason = self._arm_block_reason(c, state)
        if reason is not None:
            self._reject_arm(reason)
            return
        with self._lock:
            self._arm_blocked = None
        self._enqueue(('arm', time.perf_counter()))

    def _mode_switch(self, c, profile, now):
        if not c.connected or c.mode_position is None:
            self._mode_prev = None                 # (re)connect: record the position, never apply it
            return
        prev, self._mode_prev = self._mode_prev, c.mode_position
        if prev is not None and prev != c.mode_position:
            label = (c.labels or {}).get('mode')
            self._operator('{}: {}'.format(JOYSTICK, label) if label else None,
                           'режим {}'.format(c.mode_name.upper() if c.mode_name else
                                             'не призначено (положення {})'.format(c.mode_position)))
        if prev is None or prev == c.mode_position or not c.mode_name or profile is None:
            return
        if c.estop:                                # estop keeps HOLD: the switch is only recorded
            self.journal.add(WARNING, 'teleop', 'Режим {} не надіслано: аварійна зупинка'.format(c.mode_name))
            return
        number = profile.mode_number(c.mode_name)
        if number is None:
            self.journal.add(WARNING, 'teleop', 'Режим {} не підтримується профілем {}: перемикач не діє'.format(
                c.mode_name, profile.name))
            return
        with self._lock:
            self._mode_cmd_at = now
        self._enqueue(('mode', number, c.mode_name.upper()))

    def _enqueue(self, item):
        kind = item[0]
        with self._cmd_cond:
            if kind in ('estop', 'disarm'):
                self._pending = [p for p in self._pending if p[0] not in ('arm', 'disarm')]
            if kind == 'mode':
                self._pending = [p for p in self._pending if p[0] != 'mode']
            if item not in self._pending:
                self._pending.append(item)
            self._cmd_cond.notify_all()

    # -- the command thread ---------------------------------------------------------------------
    def _run_commands(self):
        while True:
            with self._cmd_cond:
                while not self._pending and not self._stop.is_set():
                    self._cmd_cond.wait(0.1)
                if self._stop.is_set():
                    return
                item = self._pending.pop(0)
                self._running_cmd = item[0]
            try:
                self._execute(item)
            except Exception as exc:               # a bug must not stop the command thread silently
                self._errors('command', 'teleop command %s failed: %s', item, exc)
            finally:
                with self._lock:
                    self._running_cmd = None

    def _execute(self, item):
        kind = item[0]
        if kind == 'arm':
            # checked again when it leaves the queue: it may have waited behind a slow command (S4.5)
            age = time.perf_counter() - item[1]
            reason = self._arm_block_reason(self.control.snapshot(), self.link.state)
            if age > ARM_REQUEST_MAX_AGE_S:
                self._reject_arm('запит застарів ({:.1f} с у черзі)'.format(age))
            elif reason is not None:
                self._reject_arm(reason, ' (поки команда чекала в черзі)')
            else:
                self._arm(True)
        elif kind == 'disarm':
            self._arm(False)
        elif kind == 'mode':
            self._set_mode(item[1], item[2])
        elif kind == 'estop':
            # DISARM first: a HOLD without an ACK (up to attempts x timeout) must not delay it
            result = self._arm(False)
            if result in ('DENIED', 'FAILED') and self.settings.estop_force_disarm:
                self.journal.add(WARNING, 'teleop', 'Аварійна зупинка: DISARM {} — примусове роззброєння '
                                 '(21196)'.format(result))
                self._arm(False, force=True)
            profile = self._profile()
            if profile is not None and profile.hold_mode is not None:
                self._set_mode(profile.hold_mode, 'HOLD')

    def _arm(self, arm, force=False):
        name = 'ARM' if arm else ('DISARM (примусово)' if force else 'DISARM')
        self.journal.expect_armed(arm, within_s=self.settings.our_command_window_s)
        params = (1,) if arm else ((0, FORCE_DISARM_MAGIC) if force else (0,))
        return self._command(name, mavlink.MAV_CMD_COMPONENT_ARM_DISARM, *params)

    def _set_mode(self, number, name):
        profile = self._profile()
        if profile is None:
            return None
        self.journal.expect_mode(number, within_s=self.settings.our_command_window_s)
        return self._command('MODE ' + name, mavlink.MAV_CMD_DO_SET_MODE, *profile.set_mode_params(number))

    def _command(self, name, cmd, *params):
        try:
            ack = self.link.command(cmd, *params)
            result = enum_name('MAV_RESULT', ack.result).replace('MAV_RESULT_', '')
        except CommandTimeout:
            result = 'TIMEOUT'
        with self._lock:
            self._last_command, self._last_result = name, result
        self.journal.command(name, result)
        return result

    # -- status ---------------------------------------------------------------------------------
    def status(self):
        now = time.perf_counter()
        with self._lock:
            times = [t for t in self._sent_times if t >= now - STATS_WINDOW_S]
            c = self._input
            out = dict(sending=self._sending, not_sending=self._not_sending, output_note=self._output_note,
                       last_fields=dict(self._last_fields) if self._last_fields else None,
                       last_sent_age_s=now - self._last_sent_t if self._last_sent_t else None, sent=self._sent,
                       send_failures=self._send_failures,
                       skipped_slots=self._skipped, last_command=self._last_command,
                       last_result=self._last_result, command_pending=self._running_cmd or (
                           self._pending[0][0] if self._pending else None), arm_blocked=self._arm_blocked)
            mode_cmd_at = self._mode_cmd_at
        ivals = sorted(b - a for a, b in zip(times, times[1:]))
        if ivals:
            out.update(rate_hz=len(ivals) / (times[-1] - times[0]) if times[-1] > times[0] else None,
                       interval_p50_s=statistics.median(ivals), interval_p95_s=ivals[int(0.95 * (len(ivals) - 1))],
                       interval_max_s=ivals[-1])
        link = self.link.status()
        profile = link.target.profile if link.target is not None else None
        snap = self.telemetry.snapshot()
        out.update(link_state=link.state, profile=profile.name if profile else None,
                   armed=snap.armed.value if snap.armed.known else link.armed,
                   armed_stale=snap.armed.stale if snap.armed.known else link.vehicle_state_stale,
                   mode=snap.mode.value if snap.mode.known else link.mode_name,
                   mode_stale=snap.mode.stale if snap.mode.known else link.vehicle_state_stale)
        if c is not None:
            out.update(throttle_in=c.throttle, steering_in=c.steering, estop=c.estop,
                       throttle_blocked=c.throttle_blocked, steering_blocked=c.steering_blocked)
            in_flight = mode_cmd_at is not None and now - mode_cmd_at < self.settings.our_command_window_s
            if (self.settings.mode_mismatch_warn and c.connected and c.mode_name and profile is not None
                    and link.custom_mode is not None and not link.vehicle_state_stale and not in_flight):
                wanted = profile.mode_number(c.mode_name)
                if wanted is not None and wanted != link.custom_mode:
                    out['mode_mismatch'] = 'режим на пульті {}, у робота {}'.format(
                        c.mode_name.upper(), profile.mode_name(link.custom_mode))
        return TeleopStatus(**out)
