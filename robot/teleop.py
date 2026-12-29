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
  (ArduPilot RC_OVERRIDE_TIME, docs/robot_contract.md item 5) stops it; S9.0: while the robot is (or may be)
  armed the neutral goes on instead of the silence (an unplugged joystick is not a lost link: stop, not disarm);
- S9.0: plan wait / blocked (the configuration not read or not recognised after a reconnect) while the robot is
  (or may be) armed -> neutral at the normal rate with the last plan that worked for the same robot uid (rc_override:
  trim on its channels; manual_control: zero sticks), journaled once; sticks and ARM stay blocked. bucefal2 was
  disarmed by its RC failsafe (FS_ACTION 5) after 2.7-3.4 s of silence. No working plan for that uid: nothing;
- link LOST -> it keeps sending what the joystick says (UDP: packets may arrive when it recovers);
  journaled once per loss;
- after a DISARM or stop request -> neutral until the next ARM request is accepted (S4.6.3; ControlMapper
  blocks the sticks too, this holds also for a control source that does not).

Commands (thread 'teleop-cmd', so a COMMAND_LONG waiting for its ACK never delays MANUAL_CONTROL):
- ARM request (an edge from ControlInput.take_requests()): MANUAL first (S4.6.2): unless the robot is
  known to be in its profile's manual mode already, MAV_CMD_DO_SET_MODE MANUAL is sent (with ACK) before the
  ARM; a mode the robot did not accept, a DISARM requested meanwhile, or sticks that left the centre
  meanwhile cancel the ARM. Executed only with the link CONNECTED or
  DEGRADED, the joystick connected and throttle and steering output 0 with the sticks centred
  (a stick held at 0 until it passes through zero, e.g. after an ARM edge, counts as off centre); otherwise rejected
  locally («Арм відхилено: ...» in the journal) and the switch needs a fresh OFF -> ON edge. The checks
  run again when the ARM leaves the command queue (it may wait behind a slow command on a bad link), and
  an ARM that waited longer than ARM_REQUEST_MAX_AGE_S is dropped.
- The robot leaving MANUAL by itself while armed (an autopilot failsafe -> HOLD, another GCS) is NOT
  undone: switching back would cancel a failsafe. It is journaled once («Режим HOLD змінено не нами; щоб
  їхати: SF: DISARM → ARM») and status().robot_blocked says why the robot does not move; MANUAL_CONTROL is
  still sent (harmless in HOLD). The next ARM (SF up -> down) sets MANUAL again.
- A 'note' request (an old mapping file's removed functions) is journaled as ПОПЕРЕДЖЕННЯ.
- DISARM is the stop (S4.6.3; there is no estop): a DISARM request (the arm switch ON -> OFF) or a 'stop'
  request (ControlMapper.software_stop(): the console's Space key) gives neutral in the same tick, then
  COMPONENT_ARM_DISARM 0 with param2 = 21196 (the force magic: ArduPilot and PX4 disarm while moving with
  it; the Generic contract accepts it), with ACK; never blocked locally, never retried, no mode change. It
  drops a pending ARM. Re-arm needs a fresh arm switch edge with the sticks through zero (ControlMapper).
- Every arm / mode command is announced to the journal first (expect_armed / expect_mode with
  our_command_window_s), so the robot's change is journaled «нашою командою»; its result goes to
  journal.command() (DENIED / FAILED paired with the robot's STATUSTEXT).

close() sends neutral 3 times and stops within 0.5 s. It does NOT disarm by itself (a DISARM / stop the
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

from robot import win_timer
from robot import profiles, rc_override
from robot.aux_functions import AuxSender
from robot.battery import BatteryWatch
from robot.link_quality import BAD, GOOD, LinkQuality
from robot.control_input import (CAMERA_SWAP_REQUEST, HOLD_ARM, HOLD_CONNECT, HOLD_DEADMAN, HOLD_STEER_ARM,
                                 HOLD_STEER_CONNECT, JOYSTICK, NOTE, STOP)
from robot.journal import ERROR, INFO, OPERATOR, WARNING
from robot.link import REFUSALS, CommandTimeout, LinkState, _RateLimitedLog, enum_name
from robot.mavlink_v2 import mavlink
from robot.settings import LinkQualitySettings, TelemetrySettings, TeleopSettings

log = logging.getLogger(__name__)

FORCE_DISARM_MAGIC = 21196            # COMPONENT_ARM_DISARM param2: disarm also while moving (S4.6.3)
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
ARM_AFTER_MODE_MAX_AGE_S = 2.0        # ... nor one whose MANUAL was accepted later than this after the request
# a held output is 0 but the stick is still off centre (it has not passed through zero yet): no ARM
THROTTLE_HOLDS = (HOLD_CONNECT, HOLD_ARM, HOLD_DEADMAN)
STEERING_HOLDS = (HOLD_STEER_CONNECT, HOLD_STEER_ARM)
REVERSE_PENDING = 'реверс змінюється: стіки в центр'
NO_LINK = 'немає зв’язку з роботом'
JOYSTICK_OFF = 'пульт відключено'
DISARMED_NOTE = 'DISARM: нейтраль до наступного ARM'
THROTTLE_NOT_ZERO = 'газ не в нулі'
STEERING_NOT_ZERO = 'кермо не в нулі'
NEEDS_EDGE = ' (потрібне нове перемикання ARM)'
NOT_SENDING_NO_TARGET = 'робот не знайдений (немає цілі)'
NOT_SENDING_NO_MAPPING = 'профіль {} не має MANUAL_CONTROL'
NOT_SENDING_JOYSTICK = 'пульт не підключено'
NOT_SENDING_LOST = 'пульт відключено: тиша, робот зупиниться за своїм таймаутом'
NOT_SENDING_CLOSED = 'зупинено'
# S6.9.2: TCP and the robot silent (robot.link.MavLink.control_hold): one neutral, then no stick commands
TCP_HOLD_NOTE = 'TCP: тиша від робота: нейтраль (остання команда перед паузою)'
QUESTION_NOTE = 'питання в консолі: нейтраль, доки його не закрито'      # S6.10.3
TCP_HOLD_WHY = 'TCP: тиша від робота: команди не накопичую, керування відновиться з першими даними від робота'
# S9.0: never silent while the robot may be armed
KEEP_NOTE = 'схему не підтверджено, робот може бути озброєний: нейтраль'
KEEP_JOURNAL = ('Схему керування не підтверджено ({}), а робот може бути озброєний: надсилаю нейтраль за останньою '
                'робочою схемою цього робота (остання робоча схема, той самий uid), щоб його failsafe не спрацював; '
                'стіки й ARM заблоковано')
JOYSTICK_OFF_ARMED = 'пульт відключено, робот озброєний: нейтраль (не тиша)'
JOYSTICK_OFF_ARMED_JOURNAL = ('Пульт відключено, а робот озброєний: надсилаю нейтраль, доки пульт не повернеться або '
                              'робота не роззброєно (відключений пульт — не обрив зв’язку: зупинка, не роззброєння)')
WORKING = ('manual_control', 'rc_override')
SELF_DISARM = 'Робот роззброївся{}: перемкніть {}'                                     # S12 B4
REASON_WINDOW_S = 10.0              # S12 B4: the autopilot's texts this recent may explain a disarm / mode change
REASON_WORDS = ('failsafe', 'disarm', 'terminat', 'battery', 'fence', 'crash', 'ekf')
DEFERRED_PLAN_NOTE = 'нові налаштування робота — після DISARM'                         # S12 B3
DEFERRED_PLAN_JOURNAL = ('Налаштування робота змінились ({}), але оператор керує: схема, що працює, лишається до '
                         'DISARM; нові застосую після нього')


def command_magnitude(fields=None, rc=None, neutral=None):
    """S7 C4: how far a command is from neutral, 0..1: MANUAL_CONTROL fields (±1000 around the profile's neutral, e.g.
    PX4 z 500 of 0..1000) or RC override PWM (1500 ± 500; the trim of each channel is not known here, so a trim off
    1500 reads as a small move)."""
    if fields:
        neutral = neutral or {}
        return max(abs((fields.get(k, 0) or 0) - neutral.get(k, 0)) / max(1, 1000 - abs(neutral.get(k, 0)))
                   for k in ('x', 'y', 'z', 'r'))                                     # rover: z gas, y steer
    if rc:
        return max(abs(v - 1500) for v in rc.values()) / 500.0
    return 0.0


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
    robot_blocked: str = None          # armed but not in MANUAL: why the robot does not move, what to do
    last_command: str = None
    last_result: str = None
    command_pending: str = None
    throttle_blocked: str = None
    steering_blocked: str = None
    arm_blocked: str = None            # the last local ARM rejection (until the next accepted ARM)
    neutral_until_arm: bool = False    # S4.6.3: neutral after a DISARM / stop until an ARM is accepted
    software_armed: bool = False       # S10 U10: RC override: the operator's software ARM is in force
    reverse: bool = False              # S4.6.4: REVERSE in effect
    reverse_pending: bool = False      # the reverse switch changed; neutral until both sticks are centred
    smoothing: float = None            # S4.6.5: the S1 slider 0..1 (None = not read: the settings' expo)
    smoothing_level: int = None        # S4.6.7: the SB level 0 off / 1 medium / 2 strong (None = no level)
    expo: float = None                 # the expo it gives
    battery_level: str = None          # S5.3: 'ok' / 'low' / 'critical' after the hold; None = unknown or stale
    battery_warning: str = None        # S5.3: «БАТАРЕЯ НИЗЬКА: 10.35 В (...), 40 %» while low / critical
    link_quality: str = None           # S6.4: good / poor / bad (held, robot/link_quality.py); None = no link
    link_quality_text: str = None      # «Зв'язок поганий: RTT 900 мс, втрати 12 %»
    control_method: str = None         # S6.7.2: manual_control / rc_override / wait / blocked (None = no plan)
    last_rc: dict = None               # S6.7.2: the last RC_CHANNELS_OVERRIDE {rc: pwm} of our channels
    software_arm: bool = False         # S6.7.3: our ARM is a software gate (the autopilot stays as it is)
    arm_refused: str = None            # S6.9.1: the plan refuses ARM (the program's guess, robot not recognised)
    unverified: str = None             # S8.0: the operator's mapping is not stand-checked (ARM allowed): the warning
    aux: str = None                    # S8.4: the user functions «лампа ON · сирена off (не перевірено)»; '' = none
    deferred: str = None               # S12 B3: what waits for DISARM (a question, the robot's new settings)


def slew(prev, new, rate_per_s, dt):
    """S4.6.5: `new` with the rise of |value| limited to rate_per_s (0 = off); towards zero is never
    limited, and a sign change first goes to 0 at once (pure)."""
    if rate_per_s <= 0:
        return new
    if prev * new < 0:
        prev = 0.0
    if abs(new) <= abs(prev):
        return new
    step = rate_per_s * max(0.0, dt)
    return prev + max(-step, min(step, new - prev))


class Teleop:
    def __init__(self, link, telemetry, journal, control_source, settings=None, quality_settings=None):
        self.link = link
        self.telemetry = telemetry
        self.journal = journal
        self.on_camera_swap = None  # optional non-blocking sink for the window process
        self.control = control_source
        self.settings = (settings or TeleopSettings()).validate()
        self._period = 1.0 / self.settings.control_rate_hz
        self._lock = threading.Lock()
        self._cmd_cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._send_thread = None
        self._cmd_thread = None
        self._errors = _RateLimitedLog()
        self._pending = []                 # ('arm', t) / ('disarm',)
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
        self.on_sent = None                # S7 C4: fn(t, magnitude 0..1) after each counted command
        self._sending, self._not_sending, self._output_note = False, NOT_SENDING_JOYSTICK, None
        self._input = None                 # the last ControlInput
        self._joystick_lost_at = None      # perf_counter when the joystick went away (after being connected)
        self._ever_connected = False
        self._neutral = False              # after a DISARM / stop request until an ARM is ACCEPTED (self._lock)
        self._software_armed = False       # S10 U10: a software ARM was accepted and nothing dropped it since
        self._slew_prev, self._slew_t = (0.0, 0.0), None     # S4.6.5: last slewed stick values (tick thread)
        self._disarm_result = None         # the result of the last DISARM (status: a STOP that did not take)
        self._mode_cmd = None              # (custom_mode, perf_counter) of our last mode command
        self._mode_seen = None             # the robot's custom_mode at the previous check (tick thread)
        self._disarm_at = 0.0              # perf_counter of the last DISARM / stop request
        self._arm_label = None             # the arm control's name for the hints («SF»)
        # S11 A1: DISARM is a state (not a one-shot command). While the operator's switch says DISARM and the
        # robot is armed / unknown, keep sending DISARM (<=1/s) until confirmed; send immediately on reconnect.
        # No command queue: only the current switch position matters. ARM cancels the intent (and is never
        # sent later / repeated automatically).
        self._disarm_intent = False
        self._disarm_intent_at = 0.0
        self._disarm_intent_last_t = 0.0
        self._disarm_intent_note_t = 0.0   # rate-limited journal of the pending DISARM
        self._link_was_live = False
        self._link_lost_noted = False
        self._tcp_held = False             # S6.9.2: the neutral before a TCP hold was sent (send thread only)
        self._warned_targets = set()
        self._unverified_since = None
        self._unverified_reported = set()
        self._tick_n = 0
        self._last_command = self._last_result = None
        self._arm_blocked = None
        # S5.3: battery warnings (journal + status only, no action on the robot)
        self.battery = BatteryWatch(getattr(telemetry, 'settings', None) or TelemetrySettings())
        self._battery_shown = (None, None)    # (level, warning) for status(), written together (self._lock)
        # S6.4: link quality, updated every tick (an outage is bad within ~0.7 s), changes journaled
        self.quality = LinkQuality(quality_settings or LinkQualitySettings(), self.settings.control_rate_hz)
        self._quality_shown = (None, None)
        # S6.7.2: the control method (None = MANUAL_CONTROL by the profile, as before S6.7)
        self._plan = None
        self._plan_noted = set()
        self._plan_robot = None          # S9.0: the robot uid the current plan is for (None = not known)
        self._good_plans = {}            # S9.0: uid -> the last plan that worked (manual_control / rc_override)
        self._keep_noted = False         # S9.0: the neutral-instead-of-silence journaled (send thread)
        self._lost_armed_noted = False
        self._reconfirm = False          # a new connection: trim and no ARM until the configuration is read again
        self._question = None            # S6.10.3: a question is open in the console: neutral, ARM refused
        self._last_rc = None
        # S6.7.3: the pre-arm problems the autopilot reported (for a forced ARM's warning)
        self._prearm_texts = []
        self._unsubscribe.append(link.subscribe('statustext', self._on_statustext))
        # S8.4: user functions (robot.aux_functions): rc ones ride in our RC_CHANNELS_OVERRIDE, the rest on their thread
        self.aux = AuxSender(link, journal)
        self._aux_dropped = set()
        self._new_arm_required = False
        # S12 B3: while the operator drives, a question or a re-read configuration never stops the robot
        self._operator_armed = False     # our ARM was accepted and no DISARM / STOP asked since
        self._operator_armed_at = 0.0    # S12 B8: perf_counter of that ACK (an older HEARTBEAT says nothing after it)
        self._deferred_plan = None       # (plan, robot) waiting for DISARM
        self._deferred_question = None   # text of the question(s) the console keeps for DISARM (tool's note)
        self.on_drive_end = None         # fn() after a DISARM / STOP request ended driving (tick thread)
        # S12 B4: the robot disarmed by itself while driven: one line, the autopilot's own reason, what to do
        self._texts = collections.deque(maxlen=20)   # (perf_counter, autopilot STATUSTEXT)
        self._armed_seen = None          # the robot's armed state at the previous check (tick thread)
        self._self_disarm = None         # the line, until the robot is armed again (self._lock)
        if hasattr(link, 'udp_replacement_allowed'):
            link.udp_replacement_allowed = self._can_replace_udp

    def _can_replace_udp(self):
        """The autopilot heartbeat cannot see a software ARM or a command still in flight."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            return not (self._software_armed or self._running_cmd or self._pending or self._disarm_intent)
        finally:
            self._lock.release()

    def driving(self):
        """S12 B3/B8: the operator drives: the operator's ARM (or software ARM) was accepted in this session and not
        withdrawn; stays True during a link loss. A robot armed before the program started is not driven by us, and a
        robot a fresh HEARTBEAT shows disarmed has nothing to wait for."""
        with self._lock:
            if self._software_armed:
                return True
            if not self._operator_armed:
                return False
            since_arm = time.perf_counter() - self._operator_armed_at
        status = self.link.status()
        fresh = (not status.vehicle_state_stale and status.vehicle_state_age_s is not None
                 and status.vehicle_state_age_s < since_arm)
        return not (status.armed is False and fresh)

    def set_plan(self, plan, robot=None):
        """S6.7.2: a robot.rc_override.ControlPlan (manual_control / rc_override / wait / blocked); thread-safe.
        A change of method or mapping drops a granted ARM: the sticks are neutral until the next ARM.
        robot (S9.0): the uid (config key) the plan is for; a working plan is remembered for it, and a later wait /
        blocked plan for the same uid keeps sending its neutral while the robot may be armed.
        S12 B3: while the operator drives, a plan for the same robot that would stop it (another method or mapping,
        ARM refused, no method: a failed re-read) waits for DISARM; the plan in use stays. Another uid applies at once."""
        driving = self.driving()
        with self._lock:
            old = self._plan
            stops = old is not None and ((old.method, old.mapping) != (plan.method, plan.mapping)
                                         or bool(plan.arm_refused) or plan.method not in WORKING)
            if (driving and stops and robot is not None and robot == self._plan_robot
                    and old.method in WORKING and not old.arm_refused):
                fresh = self._deferred_plan is None or self._deferred_plan[0] != plan
                self._deferred_plan = (plan, robot)
                self._reconfirm = False          # the same uid: the robot is confirmed
            else:
                fresh = None
                self._deferred_plan = None
        if fresh is not None:
            if fresh:
                self.journal.add(WARNING, 'teleop', DEFERRED_PLAN_JOURNAL.format(plan.why or plan.arm_refused
                                                                                 or plan.method))
            return
        with self._lock:
            old, self._plan = self._plan, plan
            self._plan_robot = robot
            if robot is not None and plan.method in WORKING and not plan.arm_refused:
                self._good_plans[robot] = plan
            self._reconfirm = False
            if (old is not None and (old.method, old.mapping) != (plan.method, plan.mapping)) or plan.arm_refused:
                self._neutral = self._neutral_dropped()   # S6.9.1: a refused plan also drops a granted ARM
            note_new = plan.note and plan.note not in self._plan_noted
            if note_new:
                self._plan_noted.add(plan.note)
        if note_new:
            self.journal.add(WARNING if plan.mapping is not None and not plan.mapping.verified else INFO,
                             'teleop', plan.note)

    def _on_statustext(self, severity, text, src):
        text = (text or '').strip()
        self._texts.append((time.perf_counter(), text))
        if text.startswith(('PreArm:', 'Arm:')):
            with self._lock:
                if text not in self._prearm_texts:
                    self._prearm_texts = (self._prearm_texts + [text])[-10:]

    def hold(self, reason):
        """S6.10.3: while a console question is open (reason, None = closed): neutral / trim out, ARM refused; the
        start of a hold drops a granted ARM (to drive again after the answer: SF DISARM -> ARM)."""
        with self._lock:
            if reason and not self._question:
                self._neutral = self._neutral_dropped()
            self._question = reason or None

    def reconfirm(self):
        """S6.7.2: a new connection may reach another robot: RC override sends trim and ARM waits until the next
        set_plan() (the configuration read again); the same method and mapping then go on without a new ARM."""
        with self._lock:
            self._reconfirm = True
        self.aux.suspend()                     # S8.4 review: no functions until this robot is named

    def other_robot(self):
        """S12 B2: another board uid on the same address: neutral at once and a new ARM needed; the plan in use stays
        until this robot's configuration is read (trim for RC override meanwhile)."""
        with self._lock:
            self._new_arm_required = self._neutral = self._neutral_dropped()
            self._reconfirm = True
            self._operator_armed = False
            self._deferred_plan = None
        self.aux.suspend()

    def set_deferred_question(self, text):
        """S12 B3: the console keeps a question for DISARM (None: none); shown in status().deferred."""
        with self._lock:
            self._deferred_question = text or None

    def _end_drive(self):
        """S12 B3: a DISARM / STOP request ended driving: the plan that waited applies, the console may ask."""
        with self._lock:
            self._operator_armed = False
            deferred, self._deferred_plan = self._deferred_plan, None
        if deferred is not None:
            self.set_plan(*deferred)
        callback = self.on_drive_end
        if callback is not None:
            try:
                callback()
            except Exception as exc:               # a consumer's bug must not stop the control loop
                self._errors('drive-end', 'drive end callback failed: %s', exc)

    def _plan_now(self):
        with self._lock:
            return self._plan

    def _may_be_armed(self, plan):
        """S9.0: True unless the robot is known (fresh HEARTBEAT) to be disarmed; an RC override plan with the software
        ARM always (raw pass-through outputs hold the last PWM without a receiver: silence would keep them)."""
        if plan is not None and plan.method == 'rc_override' and plan.arm == 'software':
            return True
        status = self.link.status()
        return not (status.armed is False and not status.vehicle_state_stale)

    def _keep_plan(self, profile):
        """S9.0: the last working plan of the current plan's robot uid, if its neutral can be sent and the robot may be
        armed; else None."""
        with self._lock:
            robot = self._plan_robot
            good = self._good_plans.get(robot) if robot is not None else None
        if good is None or (good.method == 'manual_control' and (profile is None or profile.manual is None)):
            return None
        return good if self._may_be_armed(good) else None

    # -- lifecycle ------------------------------------------------------------------------------
    def start(self):
        if self._send_thread is not None:
            raise RuntimeError('Teleop already started')
        self._cmd_thread = threading.Thread(target=self._run_commands, name='teleop-cmd', daemon=True)
        self._send_thread = threading.Thread(target=self._run_send, name='teleop-send', daemon=True)
        self._timer = win_timer.acquire()           # S6.10.8: 1 ms timer on Windows while teleop runs
        self._cmd_thread.start()
        self._send_thread.start()
        self.aux.start()
        return self

    def close(self):
        """Stop sending (neutral 3 times first). Does not disarm. Returns within CLOSE_BUDGET_S."""
        if self._stop.is_set():
            return
        t0 = time.perf_counter()
        self._stop.set()
        try:
            self._close(t0)
        finally:
            if getattr(self, '_timer', False):
                self._timer = False
                win_timer.release()

    def _close(self, t0):
        if self._send_thread is not None and self._send_thread is not threading.current_thread():
            self._send_thread.join(max(0.0, CLOSE_BUDGET_S * 0.6 - (time.perf_counter() - t0)))
        with self._cmd_cond:
            dropped = [p[0] for p in self._pending]
            self._pending = []
            self._cmd_cond.notify_all()
        if 'disarm' in dropped and self._target is not None:
            # the operator asked for it before closing: one DISARM without waiting for its ACK
            self.link.send(mavlink.MAVLink_command_long_message(
                self._target.sysid, self._target.compid, mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 0,
                FORCE_DISARM_MAGIC, 0, 0, 0, 0, 0))
            self.journal.add(WARNING, 'teleop', 'Закриття: запитаний DISARM надіслано один раз без очікування ACK')
        elif dropped:
            self.journal.add(WARNING, 'teleop', 'Закриття: не виконано команди {}'.format(', '.join(dropped)))
        profile = self._profile()
        plan = self._plan_now()
        rc = plan is not None and plan.method == 'rc_override'
        if self._target is not None and rc:
            for _ in range(CLOSE_NEUTRAL_COUNT):             # S6.7.3: trim on our channels, never a release
                self._send_rc(rc_override.trim_values(plan.mapping), stats=False, force=True)
        elif (self._target is not None and profile is not None and profile.manual is not None
                and (plan is None or plan.method == 'manual_control')):
            for _ in range(CLOSE_NEUTRAL_COUNT):
                self._send_fields(profiles.neutral_fields(profile), stats=False, force=True)
        if self._cmd_thread is not None and self._cmd_thread is not threading.current_thread():
            self._cmd_thread.join(max(0.0, CLOSE_BUDGET_S - 0.05 - (time.perf_counter() - t0)))
        self.aux.close(max(0.0, CLOSE_BUDGET_S - (time.perf_counter() - t0)))
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        with self._lock:
            self._sending, self._not_sending = False, NOT_SENDING_CLOSED

    def _on_target(self, ident):
        if getattr(ident, 'replacement_source', ''):
            with self._lock:
                self._new_arm_required = self._neutral = self._neutral_dropped()
            self.set_plan(rc_override.WAIT_CONFIG)
            self.aux.set_robot(None, {})
        self._target = ident
        self._unverified_since = None

    def set_rate(self, rate_hz):
        """S17: another command rate, from the next slot on (Auto found TCP: its default is slower than UDP's)."""
        self.settings = dataclasses.replace(self.settings, control_rate_hz=rate_hz).validate()
        self.quality.control_rate_hz = rate_hz
        self._period = 1.0 / rate_hz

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
        next_t = time.perf_counter()
        while not self._stop.is_set():
            period = self._period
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
        if both is not None:                       # one lock: a DISARM edge is never split from its snapshot
            c, requests = both()
        else:
            requests = self.control.take_requests()
            c = self.control.snapshot()
        state = self.link.state
        target = self._target
        profile = target.profile if target is not None else None
        self._tick_n += 1
        self._note_link(state)
        self._arm_label = (c.labels or {}).get('arm') or self._arm_label
        for request in requests:
            kind = request[0]
            if kind == NOTE and getattr(request, 'source', None) is None:
                self.journal.add(WARNING, 'teleop', request.note)      # e.g. an old mapping file's entries
                continue
            self._journal_request(request)
            if kind == 'arm':
                self._disarm_intent = False            # S11 A1: a later ARM cancels DISARM intent (current position)
                self._drop_pending('disarm')           # even a rejected ARM: a dead link's DISARM must not fire later
                self._arm_request(c, state)
            elif kind in ('disarm', STOP):
                with self._lock:
                    self._neutral = self._neutral_dropped()   # neutral from this tick on, before the DISARM's ACK
                self._disarm_at = time.perf_counter()     # not the tick's start: an ARM stamped later in it
                # S11 A1: maintain DISARM until confirmed; only current position matters (no burst/queue).
                self._disarm_intent = True
                self._disarm_intent_at = now
                self._disarm_intent_note_t = 0.0   # a new intent: log the first retry
                self._disarm_intent_last_t = time.perf_counter()
                self._enqueue(('disarm',))           # DISARM is never blocked; retries are intent-driven
                self.aux.stop()                        # S8.4: only stop_off functions go off
                self._end_drive()
        if self._tick_n % CHECK_EVERY == 0:
            self._watch_mode(profile, now)
            self._watch_armed()
            try:
                self._watch_battery(now)
            except Exception as exc:           # never cost a MANUAL_CONTROL; warnings only
                self._errors('battery', 'battery warning check failed: %s', exc)
        self._drive_disarm_intent(state, now)
        # what to send
        fields, note, why_not = None, None, None
        sent = (0.0, 0.0)                          # stick throttle / steering after the slew (its next start)
        plan = self._plan_now()
        rc = plan is not None and plan.method == 'rc_override'
        with self._lock:
            reconfirm = (self._reconfirm or plan.arm_refused is not None) if rc else False   # S6.9.1: trim only
            question = self._question
        keep = None
        if target is not None and plan is not None and plan.method not in WORKING:
            keep = self._keep_plan(profile)
        if keep is None:
            self._keep_noted = False
        if target is None:
            why_not = NOT_SENDING_NO_TARGET
        elif keep is not None:                     # S9.0: never silent while the robot may be armed
            fields, note = self._neutral_out(profile, keep), KEEP_NOTE
            if not self._keep_noted:
                self._keep_noted = True
                self.journal.add(WARNING, 'teleop', KEEP_JOURNAL.format(plan.why))
        elif plan is not None and plan.method not in WORKING:
            why_not = plan.why                     # S6.7.2: wait for the configuration / blocked
        elif not rc and profile.manual is None:
            why_not = NOT_SENDING_NO_MAPPING.format(profile.name)
        elif c.connected:
            self._ever_connected, self._joystick_lost_at = True, None
            self._lost_armed_noted = False
            with self._lock:
                neutral = self._neutral = self._new_arm_required or (self._neutral and not c.arm_unusable)
            if neutral or reconfirm or question:
                fields, note = self._neutral_out(profile, plan), QUESTION_NOTE if question else DISARMED_NOTE
            elif rc:
                dt = now - self._slew_t if self._slew_t is not None else 0.0
                sent = (slew(self._slew_prev[0], c.throttle, self.settings.throttle_slew_per_s, dt),
                        slew(self._slew_prev[1], c.steering, self.settings.steering_slew_per_s, dt))
                fields = rc_override.mix(plan.mapping, *profiles.reverse_output(
                    plan.mapping, sent[0], sent[1], c.reverse, self.settings.reverse_steering))
            else:
                # the slew runs on the stick values, before the reverse rule: every message sent keeps the
                # rule (S4.6.4: no ArduPilot backing throttle under 0.10, steering flipped only while backing)
                dt = now - self._slew_t if self._slew_t is not None else 0.0
                sent = (slew(self._slew_prev[0], c.throttle, self.settings.throttle_slew_per_s, dt),
                        slew(self._slew_prev[1], c.steering, self.settings.steering_slew_per_s, dt))
                fields = profiles.manual_control_fields(profile, *profiles.reverse_output(
                    profile, sent[0], sent[1], c.reverse, self.settings.reverse_steering))
        elif not self._ever_connected:
            why_not = NOT_SENDING_JOYSTICK
        else:
            if self._joystick_lost_at is None:
                self._joystick_lost_at = now
            if now - self._joystick_lost_at < self.settings.neutral_on_loss_s:
                fields, note = self._neutral_out(profile, plan), JOYSTICK_OFF
            elif self._may_be_armed(plan):         # S9.0: stop, not a disarm by the robot's failsafe
                fields, note = self._neutral_out(profile, plan), JOYSTICK_OFF_ARMED
                if not self._lost_armed_noted:
                    self._lost_armed_noted = True
                    self.journal.add(WARNING, 'teleop', JOYSTICK_OFF_ARMED_JOURNAL)
            else:
                why_not = NOT_SENDING_LOST
        force = False
        if keep is not None:                       # S9.0: the neutral goes out by the last working plan
            plan, rc = keep, keep.method == 'rc_override'
        if fields is not None and self._tcp_hold():
            sent = (0.0, 0.0)
            if not self._tcp_held:                 # S6.9.2: the backlog's newest command is neutral
                self._tcp_held, force = True, True
                fields, note = self._neutral_out(profile, plan), TCP_HOLD_NOTE
                self.journal.add(WARNING, 'teleop', 'TCP: від робота нічого {:.1f} с: надіслано нейтраль, команди '
                                                    'стіків призупинено, щоб вони не накопичувались у з’єднанні; '
                                                    'керування відновиться з першими даними від робота'.format(
                                                        self.link.settings.tcp_hold_silence_s))
            else:
                fields, why_not = None, TCP_HOLD_WHY
        elif self._tcp_held and fields is not None:
            self._tcp_held = False
            self.journal.add(INFO, 'teleop', 'TCP: робот знову на зв’язку: керування відновлено')
        self._slew_prev, self._slew_t = sent, now       # neutral / silence: the next rise starts from 0
        aux = self._aux_pwms(c, plan, rc, fields) if fields is not None and keep is None else {}
        if fields is not None and rc:
            self._send_rc({**fields, **aux}, target, force=force, counted=fields)
        elif fields is not None:
            self._send_fields(fields, target, force=force)
            if aux:                                # S8.4: only the function channels, every other one «ignore»
                self._link_send(rc_override.override_message(target.sysid, target.compid, aux), force, target)
            self._check_unverified(sent[0], profile, target, now)
        with self._lock:
            self._input = c
            self._sending, self._not_sending, self._output_note = fields is not None, why_not, note
        try:                                       # after the send: never delays a MANUAL_CONTROL
            self._watch_quality(now)
        except Exception as exc:               # display only
            self._errors('quality', 'link quality check failed: %s', exc)

    def _aux_pwms(self, c, plan, rc, fields):
        """S8.4: {rc: pwm} of the user functions for this tick; a channel the drive uses is never overwritten."""
        try:
            with self._lock:
                granted = not self._neutral
            armed = granted and (rc and plan.arm == 'software' or bool(self.link.status().armed))
            pwms = self.aux.update(c, armed)
        except Exception as exc:                   # never cost a stick command
            self._errors('aux', 'user functions failed: %s', exc)
            return {}
        taken = set(fields) if rc else set()
        for channel in sorted(set(pwms) & taken):
            pwms.pop(channel)
            if channel not in self._aux_dropped:
                self._aux_dropped.add(channel)
                self.journal.add(WARNING, 'teleop', 'Функція на RC{}: канал зайнятий керуванням колесами; не '
                                                    'надсилаю (pixi run robot_aux ... list)'.format(channel))
        return pwms

    @staticmethod
    def _neutral_out(profile, plan):
        if plan is not None and plan.method == 'rc_override':
            return rc_override.trim_values(plan.mapping)
        return profiles.neutral_fields(profile)

    def _tcp_hold(self):
        """S6.9.2: the link holds stick commands (TCP, the robot silent); False for links without the hold."""
        hold = getattr(self.link, 'control_hold', None)
        return bool(hold()) if hold is not None else False

    def _link_send(self, msg, force, target):
        """S6.9.2: stick commands are held on TCP silence; a neutral (force) is never held or dropped."""
        if getattr(self.link, 'control_hold', None) is None:       # links without the hold (test doubles)
            return self.link.send(msg)
        if getattr(self.link, 'is_udp', False):
            return self.link.send(msg, force=force, expected_target=target)
        return self.link.send(msg, force=True) if force else self.link.send(msg, hold=True)

    def _send_rc(self, pwms, target=None, stats=True, force=False, counted=None):
        """S6.7.2: one RC_CHANNELS_OVERRIDE: our channels from pwms, every other channel untouched. counted: the drive
        channels recorded as last_rc (S8.4 review: a lamp left on is not «driving» for the dropout watch)."""
        target = target or self._target
        ok = self._link_send(rc_override.override_message(target.sysid, target.compid, pwms), force, target)
        return self._count_send(ok, rc=dict(pwms if counted is None else counted), stats=stats)

    def _send_fields(self, fields, target=None, stats=True, force=False):
        """One MANUAL_CONTROL; stats=False (close()'s neutral burst) keeps it out of `sent` and the rate."""
        target = target or self._target
        msg = mavlink.MAVLink_manual_control_message(target.sysid, fields['x'], fields['y'], fields['z'],
                                                     fields['r'], 0)
        ok = self._link_send(msg, force, target)
        return self._count_send(ok, fields=dict(fields), stats=stats)

    def _count_send(self, ok, fields=None, rc=None, stats=True):
        t = time.perf_counter()
        with self._lock:
            if not ok:                             # not sent (no socket): not counted as sent
                self._send_failures += 1
                return False
            self._last_fields, self._last_rc, self._last_sent_t = fields, rc, t
            if not stats:
                return ok
            self._sent += 1
            self._sent_times.append(t)
            while self._sent_times and self._sent_times[0] < t - STATS_WINDOW_S:
                self._sent_times.popleft()
        hook = self.on_sent
        if hook is not None:                       # S7 C4: the stick -> motor delay
            try:
                profile = self._profile()
                neutral = dict(profile.manual.neutral) if profile is not None and profile.manual else None
                hook(t, command_magnitude(fields, rc, neutral))
            except Exception as exc:               # a consumer's bug must not stop sending
                self._errors('on_sent', 'on_sent hook failed: %s', exc)
        return ok

    def _note_link(self, state):
        if state == LinkState.LOST and not self._link_lost_noted:
            self._link_lost_noted = True
            tcp = getattr(self.link, 'is_tcp', False)
            self.journal.add(WARNING, 'teleop', 'Зв’язок втрачено: команди стіків призупинено (TCP), відновляться з '
                                                'першими даними від робота' if tcp else
                             'Зв’язок втрачено: продовжую надсилати керування з пульта')
        elif state in LIVE:
            self._link_lost_noted = False

    def _watch_quality(self, now):
        """S6.4: the link grade (held, with hysteresis); a change goes to the journal, source 'link'."""
        change = self.quality.update(self.link.status(), now)
        if change is not None:
            level = INFO if change.new == GOOD else ERROR if change.new == BAD else WARNING
            self.journal.add(level, 'link', change.text)
        with self._lock:
            self._quality_shown = (self.quality.grade, self.quality.text())

    def _watch_battery(self, now):
        """S5.3: journal a battery level change (held battery_hold_s, with hysteresis); warnings only."""
        event = self.battery.update(self.telemetry.snapshot(), now)
        with self._lock:
            warning = self._battery_shown[1]
        if event is not None:
            self.journal.add(event.journal_level, 'vehicle', event.text)
            warning = None
            if event.level != 'ok':
                warning = '{}: {}'.format(self.battery.status_text(), event.text.split(': ', 1)[1])
        shown = warning
        if warning and not self.battery.fresh:
            shown = warning.split(' (дані застарілі)')[0] + ' (дані застарілі)'
        elif warning:
            shown = warning.split(' (дані застарілі)')[0]
        with self._lock:
            self._battery_shown = (self.battery.current(), shown)

    def _check_unverified(self, throttle, profile, target, now):
        """`throttle`: the one sent (after the slew), not the stick's."""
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
        driving = (abs(throttle) >= UNVERIFIED_THROTTLE and not self._neutral and status.armed
                   and not status.vehicle_state_stale and status.custom_mode == profile.manual_mode)
        if not driving or speed.value is None or speed.stale or speed.value >= UNVERIFIED_SPEED:
            self._unverified_since = None
            return
        if self._unverified_since is None:
            self._unverified_since = now
        elif now - self._unverified_since >= UNVERIFIED_S:
            self._unverified_reported.add(key)
            self.journal.add(ERROR, 'teleop', 'Профіль {}: робот, схоже, ігнорує MANUAL_CONTROL (газ {:.0f} % '
                             '{:.0f} с, швидкість {:.2f} м/с). {}'.format(profile.name, throttle * 100,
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
        elif kind == CAMERA_SWAP_REQUEST and self.on_camera_swap is not None:
            self.on_camera_swap(source or JOYSTICK)

    def _arm_block_reason(self, c, state):
        reason = None
        plan = self._plan_now()
        with self._lock:
            reconfirm, question = self._reconfirm, self._question
        refusal = getattr(self.link.status(), 'refusal', None)
        if refusal:
            reason = REFUSALS[refusal]             # S17: more than one robot behind the address
        elif question:
            reason = question                      # S6.10.3: answer the console question first
        elif plan is not None and plan.method not in ('manual_control', 'rc_override'):
            reason = plan.why                      # S6.7.2: configuration not read yet / method unknown
        elif plan is not None and plan.arm_refused:
            reason = plan.arm_refused              # S6.9.1: an unverified mapping / the robot not recognised
        elif reconfirm and plan.method == 'rc_override':
            reason = rc_override.WAIT_CONFIG.why   # a new connection: the robot is confirmed first
        elif plan is not None and plan.ack_needed:
            reason = plan.ack_needed               # S6.7.4: the link-loss risk is not accepted yet
        elif state not in LIVE:
            reason = NO_LINK
        elif not c.connected:
            reason = JOYSTICK_OFF
        elif c.reverse_pending:                   # a stick is off centre; the outputs are held at 0
            reason = REVERSE_PENDING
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

    def _arm_hint(self):
        return '{}: DISARM → ARM'.format(self._arm_label or 'перемикач ARM')

    def _watch_mode(self, profile, now):
        """The robot left MANUAL by itself while armed: journal it once, never switch back (S4.6.2)."""
        if profile is None or profile.manual_mode is None:
            return
        link = self.link.status()
        if link.vehicle_state_stale or link.custom_mode is None:
            return
        prev, self._mode_seen = self._mode_seen, link.custom_mode
        with self._lock:
            mode_cmd = self._mode_cmd
        # ours only when the robot went to the mode we asked for (a failsafe HOLD right after our MANUAL is not)
        ours = (mode_cmd is not None and mode_cmd[0] == link.custom_mode
                and now - mode_cmd[1] < self.settings.our_command_window_s)
        if (prev == profile.manual_mode and link.custom_mode != profile.manual_mode and link.armed
                and not ours):
            self.journal.add(WARNING, 'teleop', 'Режим {} змінено не нами{}; щоб їхати: {}'.format(
                profile.mode_name(link.custom_mode), self._autopilot_reason(), self._arm_hint()))

    def _autopilot_reason(self):
        """S12 B4: « (автопілот: «Radio Failsafe»)» from its own recent STATUSTEXT, else ''. Never a guess: the link
        is named only when the autopilot said so."""
        recent = [text for t, text in list(self._texts) if time.perf_counter() - t <= REASON_WINDOW_S
                  and any(word in text.lower() for word in REASON_WORDS)]
        return ' (автопілот: «{}»)'.format('», «'.join(recent[-2:])) if recent else ''

    def _watch_armed(self):
        """S12 B4: the robot disarmed while the operator drove and we did not ask for it: one journal line and the
        status, with what to do. The program never arms by itself: the operator's switch DISARM -> ARM does."""
        link = self.link.status()
        if link.vehicle_state_stale or link.armed is None:
            return
        prev, self._armed_seen = self._armed_seen, link.armed
        if link.armed:
            with self._lock:
                self._self_disarm = None
            return
        with self._lock:
            driving = self._operator_armed and not self._software_armed
        if prev is not True or not driving or self._disarm_intent or self._software_arm():
            return
        if time.perf_counter() - self._disarm_at < self.settings.our_command_window_s:
            return                                 # our own DISARM / STOP
        text = SELF_DISARM.format(self._autopilot_reason(), self._arm_hint())
        with self._lock:
            self._self_disarm = text
        self.journal.add(WARNING, 'teleop', text)

    def _drop_pending(self, kind):
        """S11 A1: remove not-yet-executed commands when the operator's position changes."""
        with self._cmd_cond:
            self._pending = [p for p in self._pending if p[0] != kind]

    def _enqueue(self, item):
        kind = item[0]
        with self._cmd_cond:
            # S11 A1: only the current switch position matters. A new DISARM drops a queued ARM; a fresh ARM
            # drops a queued DISARM (a DISARM left over from a dead link must not fire after reconnect).
            if kind == 'disarm':
                self._pending = [p for p in self._pending if p[0] not in ('arm', 'disarm')]
            elif kind == 'arm':
                self._pending = [p for p in self._pending if p[0] != 'disarm']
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

    def _disarm_confirmed(self):
        status = self.link.status()
        return status.armed is False and not status.vehicle_state_stale

    def _drive_disarm_intent(self, state, now):
        """S11 A1: while operator wants DISARM and robot is armed/unknown, keep sending DISARM (<=1/s).
        No queue: only current intent matters. Send immediately on reconnect. ARM never queued from here."""
        if not self._disarm_intent:
            self._link_was_live = state in LIVE
            return
        if self._disarm_confirmed():
            self._disarm_intent = False
            self._disarm_intent_last_t = 0.0
            self._link_was_live = state in LIVE
            return
        if state not in LIVE:
            self._link_was_live = False
            return
        due = (not self._link_was_live) or (now - self._disarm_intent_last_t >= 1.0)
        self._link_was_live = True
        if not due:
            return
        with self._lock:
            busy = self._running_cmd is not None or any(p[0] == 'disarm' for p in self._pending)
        if busy:
            return
        if now - self._disarm_intent_note_t >= 1.0:  # rate-limited: at most one line per second
            self._disarm_intent_note_t = now
            self.journal.add(WARNING, 'teleop', 'DISARM повторюю: робот ще озброєний')
        self._disarm_intent_last_t = now
        self._enqueue(('disarm',))

    def _execute(self, item):
        kind = item[0]
        if kind == 'arm':
            # S11 A1: only current switch position matters; never ARM after a later DISARM.
            if self._disarm_intent:
                self._reject_arm('знято з охорони перемикачем (повторіть ARM після нового перемикання)')
                return
            # checked again when it leaves the queue: it may have waited behind a slow command (S4.5)
            age = time.perf_counter() - item[1]
            reason = self._arm_block_reason(self.control.snapshot(), self.link.state)
            if age > ARM_REQUEST_MAX_AGE_S:
                self._reject_arm('запит застарів ({:.1f} с у черзі)'.format(age))
            elif reason is not None:
                self._reject_arm(reason, ' (поки команда чекала в черзі)')
            elif self._software_arm():
                with self._lock:              # S6.7.3: the autopilot is not armed; sticks go out from now on
                    self._neutral, self._disarm_result = False, None
                    self._new_arm_required = False
                    self._software_armed = True
                    self._operator_armed = True
                    self._last_command, self._last_result = 'ARM (програмний)', 'ACCEPTED'
                self.journal.add(INFO, 'teleop', 'керування дозволено (програмний ARM)')
                self._warn_unverified()
            elif self._ensure_manual(item[1]) and self._arm(True) == 'ACCEPTED':
                with self._lock:
                    self._neutral, self._disarm_result = False, None
                    self._new_arm_required = False
                    self._operator_armed = not self._disarm_intent
                    self._operator_armed_at = time.perf_counter()
                self._armed_seen = True        # S12 B4: the ACK counts as armed even before a HEARTBEAT shows it
                self._warn_unverified()
        elif kind == 'disarm':
            if self._software_arm():
                # trim is already sent since the request's tick; an autopilot armed by someone else is stopped too
                self.journal.add(INFO, 'teleop', 'керування заборонено (програмний DISARM): trim на наших каналах')
                with self._lock:
                    self._last_command, self._last_result = 'DISARM (програмний)', 'ACCEPTED'
                link = self.link.status()
                if not link.armed:
                    self._disarm_intent = False
                    return
            # S11 A1: an attempt sent on a dead link must not be retried after a later ARM cancels the intent.
            # The intent driver retries every second while live (and at once on reconnect) instead.
            result = self._arm(False, attempts=1 if self.link.state not in LIVE else None)
            with self._lock:
                self._disarm_result = result
            if result == 'ACCEPTED' and self._disarm_confirmed():
                self._disarm_intent = False

    def _warn_unverified(self):
        """S8.0: every ARM with a mapping not checked on the stand: one ПОПЕРЕДЖЕННЯ (no block)."""
        plan = self._plan_now()
        if plan is not None and plan.unverified:
            self.journal.add(WARNING, 'teleop', 'ARM: ' + plan.unverified)

    def _ensure_manual(self, requested_at):
        """MANUAL before an ARM (S4.6.2): skipped when the robot is known to be in it; True = go on and arm."""
        profile = self._profile()
        if profile is None or profile.manual_mode is None:
            return True
        link = self.link.status()
        if link.custom_mode == profile.manual_mode and not link.vehicle_state_stale:
            return True
        result = self._set_mode(profile.manual_mode, 'MANUAL')
        if result != 'ACCEPTED':
            self._reject_arm('режим MANUAL не встановлено ({})'.format(result))
            return False
        age = time.perf_counter() - requested_at
        if age > ARM_AFTER_MODE_MAX_AGE_S:         # a slow link: the operator's request is too old by now
            self._reject_arm('режим MANUAL встановлено надто пізно ({:.1f} с після запиту)'.format(age))
            return False
        if self._disarm_at > requested_at:
            self.journal.add(WARNING, 'teleop', 'ARM скасовано: DISARM під час встановлення режиму MANUAL')
            return False
        reason = self._arm_block_reason(self.control.snapshot(), self.link.state)
        if reason is not None:
            self._reject_arm(reason, ' (поки встановлювався режим MANUAL)')
            return False
        return True

    def _neutral_dropped(self):
        """Neutral from now on (a DISARM, a stop, a question, a changed plan): a granted software ARM ends too.
        Called under self._lock; returns True for self._neutral."""
        self._software_armed = False
        return True

    def _software_arm(self):
        plan = self._plan_now()
        return plan is not None and plan.method == 'rc_override' and plan.arm == 'software'

    def _arm(self, arm, attempts=None):
        """ARM, or DISARM with the force magic always (S4.6.3: DISARM is the stop, also while moving). S6.7.3:
        arm_force arms with the magic too, after a journal warning listing the pre-arm problems bypassed; S6.8.5:
        so does an rc_override plan with arm 'force'."""
        self.journal.expect_armed(arm, within_s=self.settings.our_command_window_s)
        params = (1,) if arm else (0, FORCE_DISARM_MAGIC)
        plan = self._plan_now()
        force = ((self.settings.arm_force and (plan is None or plan.method == 'manual_control'))
                 or (plan is not None and plan.method == 'rc_override' and plan.arm == 'force'))
        if arm and force:
            with self._lock:
                problems = list(self._prearm_texts)
            self.journal.add(WARNING, 'teleop', 'Примусовий ARM (21196): обходжу перевірки автопілота{}'.format(
                ': ' + '; '.join(problems) if problems else ' (повідомлень PreArm не було)'))
            params = (1, FORCE_DISARM_MAGIC)
        return self._command('ARM' if arm else 'DISARM', mavlink.MAV_CMD_COMPONENT_ARM_DISARM, *params,
                             attempts=attempts)

    def _set_mode(self, number, name):
        profile = self._profile()
        if profile is None:
            return None
        with self._lock:
            self._mode_cmd = (number, time.perf_counter())
        self.journal.expect_mode(number, within_s=self.settings.our_command_window_s)
        return self._command('MODE ' + name, mavlink.MAV_CMD_DO_SET_MODE, *profile.set_mode_params(number))

    def _command(self, name, cmd, *params, attempts=None):
        try:
            ack = self.link.command(cmd, *params, attempts=attempts)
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
                           self._pending[0][0] if self._pending else None), arm_blocked=self._arm_blocked,
                       neutral_until_arm=self._neutral,
                       software_armed=self._software_armed and not self._neutral,
                       last_rc=dict(self._last_rc) if self._last_rc else None,
                       control_method=self._plan.method if self._plan is not None else None,
                       software_arm=self._plan is not None and self._plan.method == 'rc_override'
                       and self._plan.arm == 'software',
                       arm_refused=self._plan.arm_refused if self._plan is not None else None,
                       unverified=self._plan.unverified if self._plan is not None else None,
                       deferred='; '.join(x for x in (
                           DEFERRED_PLAN_NOTE if self._deferred_plan is not None else None,
                           self._deferred_question) if x) or None)
            disarm_result = self._disarm_result
        out['aux'] = self.aux.status_text()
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
        with self._lock:
            out['battery_level'], out['battery_warning'] = self._battery_shown
            out['link_quality'], out['link_quality_text'] = self._quality_shown
        if c is not None:
            out.update(throttle_in=c.throttle, steering_in=c.steering, reverse=c.reverse,
                       reverse_pending=c.reverse_pending, smoothing=c.smoothing,
                       smoothing_level=c.smoothing_level, expo=c.expo,
                       throttle_blocked=c.throttle_blocked, steering_blocked=c.steering_blocked)
        with self._lock:
            self_disarm = self._self_disarm
        if self_disarm and link.armed is not True:
            out['robot_blocked'] = self_disarm         # S12 B4: what happened and the one movement that helps
        elif disarm_result not in (None, 'ACCEPTED') and link.armed and not link.vehicle_state_stale:
            # S4.6.3: no retry, but the operator must see that the STOP did not take
            out['robot_blocked'] = ('DISARM не виконано ({}): робот ще ARMED, надсилаю нейтраль; повторіть: '
                                    'Пробіл (або {})'.format(disarm_result, self._arm_hint()))
        elif (profile is not None and profile.manual_mode is not None and link.armed and not link.vehicle_state_stale
                and link.custom_mode is not None and link.custom_mode != profile.manual_mode):
            out['robot_blocked'] = 'робот у режимі {}, не MANUAL: щоб їхати, {}'.format(
                profile.mode_name(link.custom_mode), self._arm_hint())
        return TeleopStatus(**out)
