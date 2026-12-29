"""The robot's own configuration, read on connect (S6.7.1): which outputs drive the motors and how.

    watch = VehicleConfigWatch(link, journal, telemetry).start()
    watch.subscribe(lambda config: ...)     # VehicleConfig, from the reader thread
    watch.config()                          # the last VehicleConfig, or None
    classify(params)                        # Outputs: manual_control / rc_override / unknown (pure)

After CONNECTED a reader thread asks the target for a fixed list of parameters by name (PARAM_REQUEST_READ;
at most WINDOW requests in flight, each retried, a lost reply costs one timeout), never on the link's or the
teleop's threads, so a weak link slows only the read. Partial results are used; a name the autopilot does not
have (PARAM_ERROR DOES_NOT_EXIST, or no reply while others reply) is skipped. A target that answers none of
the probe names (PX4 uses other names, the Generic contract has no parameters) is "not readable": the method
is manual_control per docs/robot_contract.md and the link-loss audit says «невідомо».

Classification (ArduPilot 4.7.3 SRV_Channel.h function numbers, checked against the source of the SITL build):
- GroundSteering 26, Throttle 70, ThrottleLeft 73, ThrottleRight 74 on an output -> manual_control (the rover
  code drives the motors; MANUAL_CONTROL works). Pass-through outputs next to them are listed as auxiliary.
- RCPassThru 1 (output n follows RC n), RCIN1..16 51..66 (raw PWM copied), RCIN1..16Scaled 140..155 (the RC
  input rescaled to the output's SERVOx_MIN/TRIM/MAX) and no rover function -> rc_override on those RC channels.
- Neither -> unknown (control blocked until a stand test, S6.7.5).

The values are cached per robot (sysid + board uid from AUTOPILOT_VERSION, else the connection address) in the
robot settings folder; a reconnect uses the cache and re-reads only the KEY_PARAMS, a reboot or a changed key
value re-reads everything.

S6.9.1: the board uid read for (connection address, sysid) is remembered (IdentityStore, robot_identity.json, and in
memory for the session). When AUTOPILOT_VERSION goes unanswered (robot1 after a Wi-Fi outage: no COMMAND_ACK for
512), the remembered uid keeps the key, so the robot keeps its stored RC mapping instead of falling back to the
address and a guess. A different uid read later is another robot: its own key, and it becomes the remembered one.
"""
import dataclasses
import json
import logging
import math
import os
import threading
import time

from robot.journal import INFO, WARNING
from robot.link import LinkState, _RateLimitedLog
from robot.mavlink_v2 import board_uid, mavlink
from robot.settings import default_robot_settings_dir

log = logging.getLogger(__name__)

# --- ArduPilot SRV_Channel functions (libraries/SRV_Channel/SRV_Channel.h, 4.7.3) -----------------------
FUNC_RC_PASSTHRU = 1
FUNC_GROUND_STEERING = 26
FUNC_THROTTLE = 70
FUNC_THROTTLE_LEFT = 73
FUNC_THROTTLE_RIGHT = 74
FUNC_RCIN1 = 51                    # .. 66 = RCIN16
FUNC_RCIN1_SCALED = 140            # .. 155 = RCIN16Scaled
ROVER_FUNCTIONS = {FUNC_GROUND_STEERING: 'GroundSteering', FUNC_THROTTLE: 'Throttle',
                   FUNC_THROTTLE_LEFT: 'ThrottleLeft', FUNC_THROTTLE_RIGHT: 'ThrottleRight'}
N_SERVO = 16
N_RC = 16

MANUAL_CONTROL, RC_OVERRIDE, UNKNOWN = 'manual_control', 'rc_override', 'unknown'
METHOD_TEXT = {MANUAL_CONTROL: 'MANUAL_CONTROL (функції ровера)', RC_OVERRIDE: 'RC override',
               UNKNOWN: 'невідомо (потрібна перевірка на підставці)'}

# what to read, most important first (a slow link reads these first)
VERSION_TIMEOUT_S = 0.5     # S12 B2: the board uid request repeats quickly on a weak link (was 1 s x 2)
VERSION_ATTEMPTS = 4
PROBE_PARAMS = ('SERVO1_FUNCTION', 'RC_OVERRIDE_TIME')
SAFETY_PARAMS = ('RC_OVERRIDE_TIME', 'RC_FS_TIMEOUT', 'FS_THR_ENABLE', 'FS_THR_VALUE', 'FS_ACTION', 'FS_TIMEOUT',
                 'FS_GCS_ENABLE', 'SERVO_RC_FS_MSK', 'RC_OPTIONS', 'RC_PROTOCOLS', 'RCMAP_ROLL', 'RCMAP_THROTTLE',
                 'MAV_GCS_SYSID', 'SYSID_MYGCS', 'ARMING_SKIPCHK', 'ARMING_CHECK', 'ARMING_REQUIRE',
                 'BRD_SAFETY_DEFLT', 'BRD_SAFETYOPTION', 'BRD_SAFETY_MASK', 'PILOT_STEER_TYPE', 'MODE_CH')
FUNCTION_PARAMS = tuple('SERVO{}_FUNCTION'.format(i) for i in range(1, N_SERVO + 1))
KEY_PARAMS = FUNCTION_PARAMS + SAFETY_PARAMS
DETAIL_PARAMS = (tuple('SERVO{}_{}'.format(i, s) for i in range(1, N_SERVO + 1)
                       for s in ('REVERSED', 'MIN', 'TRIM', 'MAX'))
                 + tuple('RC{}_{}'.format(i, s) for i in range(1, N_RC + 1)
                         for s in ('MIN', 'TRIM', 'MAX', 'REVERSED', 'OPTION', 'DZ')))
# S9.3 robot.mapping_from_params: the other stick channels and the frame (no wheel movement needed)
MAPPING_PARAMS = ('RCMAP_YAW', 'FRAME_CLASS', 'MOT_STR_THR_MIX')
# S12 B5: the autopilot's own battery protection (the audit tells it). Optional: a missing one is no partial read and
# is never asked again on a reconnect; a battery's parameters are asked only when its monitor is on (ArduPilot hides
# them otherwise).
BATTERY_MONITORS = ('BATT_MONITOR', 'BATT2_MONITOR')
BATTERY_DETAIL = {m: tuple(m.split('_')[0] + s for s in ('_FS_LOW_ACT', '_FS_CRT_ACT', '_ARM_VOLT', '_ARM_MAH',
                                                          '_LOW_VOLT', '_LOW_MAH', '_CRT_VOLT', '_CRT_MAH'))
                  for m in BATTERY_MONITORS}
BATTERY_PARAMS = BATTERY_MONITORS + sum(BATTERY_DETAIL.values(), ())
PARAM_NAMES = tuple(dict.fromkeys(PROBE_PARAMS + KEY_PARAMS + DETAIL_PARAMS + MAPPING_PARAMS + BATTERY_MONITORS))

WINDOW = 6                         # requests in flight (ArduPilot queues 20, drops the rest)
REPLY_TIMEOUT_S = 1.5
ATTEMPTS = 3
PROBE_TIMEOUT_S = 0.4             # not ArduPilot: a short probe (most have no such parameters)
PROBE_ATTEMPTS = 2
RETRY_S = 5.0                     # ArduPilot that did not answer the probe: ask again after this long
BOARD_AGAIN_S = 2.0                # S17: a known board that did not say its uid is asked again this often
REREAD_AFTER_S = 5.0              # S12 R2 [ПРИПУЩЕННЯ]: the same board after an outage: key parameters this much later
CACHE_FILE = 'vehicle_config_cache.json'
IDENTITY_FILE = 'robot_identity.json'


@dataclasses.dataclass(frozen=True)
class PassThrough:
    output: int                    # SERVOn, 1-based
    rc: int                        # RC channel it follows, 1-based
    scaled: bool                   # RCINnScaled: rescaled to SERVOn_MIN/TRIM/MAX (SERVO_RC_FS_MSK applies)
    function: int


@dataclasses.dataclass(frozen=True)
class Outputs:
    method: str                    # manual_control / rc_override / unknown
    motors: tuple = ()             # ((output, 'ThrottleLeft'), ...) rover functions
    passthrough: tuple = ()        # PassThrough, by output
    readable: bool = True          # False: no parameter could be read (PX4, Generic)
    complete: bool = True          # every SERVOn_FUNCTION was read
    reason: str = ''

    @property
    def rc_channels(self):
        """RC channels of the pass-through outputs, ascending, once each."""
        return tuple(sorted({p.rc for p in self.passthrough}))


def _int(params, name, default=None):
    value = params.get(name)
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return default
    return int(round(value))


def classify(params, readable=True):
    """Outputs from {name: value} (pure). readable=False: nothing could be read -> manual_control."""
    if not readable:
        return Outputs(MANUAL_CONTROL, readable=False, complete=False,
                       reason='параметри не читаються (не ArduPilot): MANUAL_CONTROL за контрактом')
    motors, passthrough, missing = [], [], 0
    for out in range(1, N_SERVO + 1):
        function = _int(params, 'SERVO{}_FUNCTION'.format(out))
        if function is None:
            missing += 1
            continue
        if function in ROVER_FUNCTIONS:
            motors.append((out, ROVER_FUNCTIONS[function]))
        elif function == FUNC_RC_PASSTHRU:
            passthrough.append(PassThrough(out, out, False, function))
        elif FUNC_RCIN1 <= function < FUNC_RCIN1 + N_RC:
            passthrough.append(PassThrough(out, function - FUNC_RCIN1 + 1, False, function))
        elif FUNC_RCIN1_SCALED <= function < FUNC_RCIN1_SCALED + N_RC:
            passthrough.append(PassThrough(out, function - FUNC_RCIN1_SCALED + 1, True, function))
    complete = missing == 0
    if motors:
        method, reason = MANUAL_CONTROL, 'виходи моторів — функції ровера'
    elif passthrough:
        method, reason = RC_OVERRIDE, 'виходи моторів — прохідні канали RC'
    else:
        method, reason = UNKNOWN, 'жоден вихід не призначено мотору чи каналу RC'
    if not complete:
        reason += ' (прочитано {} з {} SERVOx_FUNCTION)'.format(N_SERVO - missing, N_SERVO)
    return Outputs(method, tuple(motors), tuple(passthrough), True, complete, reason)


def _channel_text(p):
    kind = 'масштабований ' if p.scaled else ''
    return '{}RC{} (вихід {})'.format(kind, p.rc, p.output)


def summary_text(firmware, outputs):
    """«Робот: ArduRover 4.7.3; мотори: прохідні канали RC1 (вихід 1), RC3 (вихід 2); спосіб керування: RC
    override» (one journal line)."""
    parts = ['Робот: {}'.format(firmware or 'невідома прошивка')]
    if not outputs.readable:
        parts.append('параметри не читаються')
    elif outputs.motors:
        parts.append('мотори: ' + ', '.join('{} (вихід {})'.format(name, out) for out, name in outputs.motors))
        if outputs.passthrough:
            parts.append('додаткові прохідні канали: ' + ', '.join(_channel_text(p) for p in outputs.passthrough))
    elif outputs.passthrough:
        parts.append('мотори: прохідні канали ' + ', '.join(_channel_text(p) for p in outputs.passthrough))
    else:
        parts.append('мотори: не знайдено')
    parts.append('спосіб керування: ' + METHOD_TEXT[outputs.method])
    text = '; '.join(parts)
    if outputs.readable and not outputs.complete:
        text += ' ({})'.format(outputs.reason.split('(')[-1].rstrip(')'))
    return text


# --- pre-arm problems the autopilot reports, in plain words (information only) ---------------------------
PREARM_HINTS = (
    ('accel calibration needed', 'Акселерометри не відкалібровані (INS_ACCOFFS_* 0). Як виправити: Mission '
     'Planner → Setup → Mandatory Hardware → Accel Calibration (робот рівно, потім на кожен бік).'),
    ('battery 1 unhealthy', 'Датчик батареї «несправний»: зазвичай BATT_MONITOR 4 (напруга і струм), а пін '
     'струму не задано (BATT_CURR_PIN -1). Як виправити: BATT_MONITOR 3 (лише напруга) або правильний '
     'BATT_CURR_PIN.'),
    ('no motor, sail or scripting outputs', 'У автопілота немає виходів моторів (SERVOx_FUNCTION 26/70/73/74): '
     'мотори на прохідних каналах RC. ARM автопілота для них не потрібен; керування — RC override.'),
    ('radio failsafe on', 'Радіо-failsafe: RC-входу немає довше RC_FS_TIMEOUT (приймача немає або наш зв’язок '
     'переривався). Минає з першими нашими командами.'),
    ('hardware safety switch', 'Кнопку safety не натиснуто: виходи заблоковані. Як виправити: натиснути кнопку '
     'safety або BRD_SAFETY_DEFLT 0.'),
)


def prearm_hint(text):
    """Plain-Ukrainian explanation of an ArduPilot «PreArm: …» / «Arm: …» text, or None."""
    low = (text or '').lower()
    if not (low.startswith('prearm') or low.startswith('arm')):
        return None
    for key, hint in PREARM_HINTS:
        if key in low:
            return hint
    return None


def load_param_file(path):
    """{NAME: float} from a Mission Planner .param ('NAME,VALUE') or a SITL .parm ('NAME VALUE') file."""
    params = {}
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.split('#', 1)[0].strip()
            if not line:
                continue
            parts = line.replace(',', ' ').split()
            if len(parts) >= 2:
                try:
                    params[parts[0]] = float(parts[1])
                except ValueError:
                    log.warning('param file %s: bad line %r', path, line)
    return params


def firmware_text(profile_name, mav_type, version):
    """'ArduRover 4.7.3' from the profile, HEARTBEAT type and AUTOPILOT_VERSION.flight_sw_version."""
    name = profile_name or '?'
    if profile_name == 'ArduPilot' and mav_type in (mavlink.MAV_TYPE_GROUND_ROVER, mavlink.MAV_TYPE_SURFACE_BOAT):
        name = 'ArduRover'
    if version:
        name += ' {}.{}.{}'.format((version >> 24) & 0xFF, (version >> 16) & 0xFF, (version >> 8) & 0xFF)
    return name


@dataclasses.dataclass(frozen=True)
class VehicleConfig:
    key: str                       # the robot's cache key
    firmware: str
    params: dict                   # name -> value (what was read)
    missing: tuple                 # names with no value
    outputs: Outputs
    from_cache: bool = False
    read_s: float = None           # how long the read took
    identity: str = 'read'         # S6.9.1: the key's board uid: read now / remembered for the address / address
    identity_doubt: str = None     # S6.9.1: why a remembered uid may be another robot (ARM refused), else None
    partial: bool = False          # S11 A4: some required params still missing after re-read


# --- the reader ----------------------------------------------------------------------------------------
class ParamReader:
    """Reads parameters by name over a MavLink (PARAM_REQUEST_READ; replies via its 'message' event).

    read(names) blocks the CALLER (a worker thread) until every name has a value, an error or ran out of
    attempts, or stop is set; it never sends more than `window` requests in flight."""

    def __init__(self, link, window=WINDOW, timeout_s=REPLY_TIMEOUT_S, attempts=ATTEMPTS):
        self.link = link
        self.window, self.timeout_s, self.attempts = window, timeout_s, attempts
        self._cond = threading.Condition()
        self._values = {}
        self._errors = {}
        self._unsubscribe = link.subscribe('message', self._on_message)

    def close(self):
        self._unsubscribe()

    def _on_message(self, msg, _t):
        mtype = msg.get_type()
        if mtype not in ('PARAM_VALUE', 'PARAM_ERROR'):
            return
        name = msg.param_id if isinstance(msg.param_id, str) else msg.param_id.decode('ascii', 'replace')
        name = name.rstrip('\x00')
        with self._cond:
            if mtype == 'PARAM_VALUE':
                self._values[name] = float(msg.param_value)
            else:
                self._errors[name] = msg.error
            self._cond.notify_all()

    def read(self, names, stop=None, timeout_s=None, attempts=None):
        """({name: value}, {name: reason}) — reason 'не існує' / 'немає відповіді'."""
        timeout_s = self.timeout_s if timeout_s is None else timeout_s
        attempts = self.attempts if attempts is None else attempts
        names = list(dict.fromkeys(names))
        sysid, compid = self.link.target_ids()
        todo = list(names)
        inflight = {}                 # name -> (sent_at, attempt)
        failed = {}
        while todo or inflight:
            if stop is not None and stop.is_set():
                break
            now = time.perf_counter()
            with self._cond:
                for name in list(inflight):
                    if name in self._values or name in self._errors:
                        del inflight[name]
                        if name in self._errors:
                            failed[name] = 'не існує'
                    elif now - inflight[name][0] > timeout_s:
                        attempt = inflight.pop(name)[1]
                        if attempt + 1 < attempts:
                            todo.insert(0, (name, attempt + 1))
                        else:
                            failed[name] = 'немає відповіді'
            while todo and len(inflight) < self.window:
                item = todo.pop(0)
                name, attempt = item if isinstance(item, tuple) else (item, 0)
                with self._cond:
                    if name in self._values:
                        continue
                self.link.send(mavlink.MAVLink_param_request_read_message(sysid, compid, name.encode('ascii'), -1))
                inflight[name] = (time.perf_counter(), attempt)
            with self._cond:
                if inflight and not any(n in self._values or n in self._errors for n in inflight):
                    self._cond.wait(0.05)
        with self._cond:
            values = {n: self._values[n] for n in names if n in self._values}
        for name in names:
            if name not in values and name not in failed:
                failed[name] = 'перервано'
        return values, failed


class ConfigCache:
    """{key: {'params': {...}, 'firmware': str, 'saved': time}} in one JSON file; errors are logged, never raised."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), CACHE_FILE)
        self._errors = _RateLimitedLog('vehicle config: ')

    def load(self, key):
        try:
            with open(self.path, encoding='utf-8') as f:
                entry = json.load(f).get(key)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            self._errors('load', 'vehicle config cache %s unreadable: %s', self.path, exc)
            return None
        return entry if isinstance(entry, dict) and isinstance(entry.get('params'), dict) else None

    def save(self, key, params, firmware):
        try:
            try:
                with open(self.path, encoding='utf-8') as f:
                    data = json.load(f)
            except (FileNotFoundError, ValueError):
                data = {}
            data[key] = {'params': params, 'firmware': firmware, 'saved': time.time()}
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
        except OSError as exc:
            self._errors('save', 'vehicle config cache %s not saved: %s', self.path, exc)


class IdentityStore:
    """S6.9.1: {'sysid1@tcp 100.64.0.10:15760': {'uid': ..., 'saved': time}} in one JSON file plus an in-memory copy
    (a file that cannot be written still keeps the identity for this session); errors are logged, never raised."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), IDENTITY_FILE)
        self._memory = {}
        self._lock = threading.Lock()
        self._errors = _RateLimitedLog('robot identity: ')

    @staticmethod
    def slot(address, sysid):
        return 'sysid{}@{}'.format(sysid, address)

    def _read(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self._errors('load', 'robot identity file %s unreadable: %s', self.path, exc)
            return {}

    def known(self, address, sysid):
        """The board uid last read for this address and sysid, or None."""
        slot = self.slot(address, sysid)
        with self._lock:
            if slot in self._memory:
                return self._memory[slot]
            entry = self._read().get(slot)
        uid = entry.get('uid') if isinstance(entry, dict) else None
        return uid if isinstance(uid, str) and uid else None

    def remember(self, address, sysid, uid):
        """Store uid for this address and sysid; returns the uid known before (None if none)."""
        old = self.known(address, sysid)
        slot = self.slot(address, sysid)
        with self._lock:
            self._memory[slot] = uid
            if old == uid:
                return old
            try:
                data = self._read()
                data[slot] = {'uid': uid, 'saved': time.time()}
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=1, sort_keys=True)
                os.replace(tmp, self.path)
            except OSError as exc:
                self._errors('save', 'robot identity %s not saved: %s', self.path, exc)
        return old


class VehicleConfigWatch:
    """Reads the configuration after CONNECTED (and after a reboot) in its own thread; journals the summary once
    per robot and the pre-arm problems in plain words. subscribe(fn) gets each new VehicleConfig."""

    def __init__(self, link, journal=None, telemetry=None, cache=None, reader_factory=ParamReader, identity=None):
        self.link = link
        self.journal = journal
        self.cache = cache if cache is not None else ConfigCache()
        if identity is None:                 # next to the cache (tests pass a temporary folder for both)
            path = getattr(self.cache, 'path', None)
            identity = IdentityStore(os.path.dirname(path) if path else None)
        self.identity = identity
        self._reader_factory = reader_factory
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._reason = None
        self._config = None
        self._listeners = []
        self._thread = None
        self._journaled = set()
        self._hints_given = set()
        self._board = None
        self._version = None
        self._same_listeners = []        # S6.8.4: fn(key) when a reconnect finds the same board
        self._other_listeners = []       # S12 B2: fn(key, old_key) when a reconnect finds another board
        self._board_listeners = []       # S17: fn(uid) for every answer of the target, link thread
        self.wants_board = lambda: False   # S17: True while the profile's known board has not answered yet
        self._board_at = 0.0
        self._retry_at = None
        self._kept_once = False           # S7 C3: «лишаю попередні» journaled once per outage
        self._outage = False              # S7 C1: LOST seen since the last CONNECTED
        self._errors = _RateLimitedLog('vehicle config: ')
        self._unsubscribe = [link.subscribe('state', self._on_state), link.subscribe('statustext', self._on_text),
                             link.subscribe('message', self._on_message)]
        if telemetry is not None and hasattr(telemetry, 'subscribe'):
            telemetry.subscribe('reboot', lambda old, new: self._request('reboot'))

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='vehicle-config', daemon=True)
            self._thread.start()
        if self.link.state == LinkState.CONNECTED:
            self._request('connected')
        return self

    def close(self, timeout=1.0):
        self._stop.set()
        self._wake.set()
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        if self._thread is not None:
            self._thread.join(timeout)

    def subscribe(self, fn):
        with self._lock:
            self._listeners.append(fn)
            config = self._config
        if config is not None:
            fn(config)

    def config(self):
        with self._lock:
            return self._config

    def refresh(self):
        """Read everything again (after we changed parameters: S6.7.4)."""
        self._request('reboot')

    # -- triggers ------------------------------------------------------------------------------------
    def _on_state(self, old, new, status):
        if new == LinkState.LOST:
            self._outage = True          # S7 C1: LOST may end in DEGRADED (a message before the HEARTBEAT)
        if new == LinkState.CONNECTED and (old != LinkState.DEGRADED or self._outage):
            self._outage = False
            self._request('connected')

    def _request(self, reason):
        with self._lock:
            self._reason = 'reboot' if 'reboot' in (reason, self._reason) else reason
        self._wake.set()

    def _on_message(self, msg, _t):
        if msg.get_type() == 'AUTOPILOT_VERSION':
            uid = board_uid(msg)
            with self._lock:
                self._version = msg.flight_sw_version
                self._board = uid
                listeners = list(self._board_listeners)
            target = self.link.status().target if uid and listeners else None
            if target is not None and (msg.get_srcSystem(), msg.get_srcComponent()) == (target.sysid, target.compid):
                for fn in listeners:
                    try:
                        fn(uid)
                    except Exception as exc:      # a consumer's bug must not stop the link
                        self._errors('listener', 'robot board listener failed: %s', exc)

    def _on_text(self, severity, text, src):
        hint = prearm_hint(text)
        if hint is None or self.journal is None:
            return
        with self._lock:
            if hint in self._hints_given:
                return
            self._hints_given.add(hint)
        self.journal.add(INFO, 'vehicle', 'Автопілот: «{}». {}'.format(text, hint))

    # -- the thread ----------------------------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(0.5)
            if self._stop.is_set():
                return
            with self._lock:
                reason, self._reason = self._reason, None
            self._wake.clear()
            if reason is None and (self._retry_at is not None and time.perf_counter() >= self._retry_at
                                   or self._late_board()):
                reason = 'retry'
            if reason is None:
                if self.link.state == LinkState.CONNECTED and self.wants_board() \
                        and time.perf_counter() >= self._board_at:
                    self._ask_version(attempts=1)
                    self._board_at = time.perf_counter() + BOARD_AGAIN_S
                continue
            self._retry_at = None
            try:
                self._read(reason)
            except Exception as exc:          # never stop the watch; control does not depend on it
                self._errors('read', 'vehicle config read failed: %s', exc)

    def _late_board(self):
        """S17: the board said its uid only after the settings had been read under a remembered one, and it is another."""
        with self._lock:
            last, board = self._config, self._board
        return bool(board) and last is not None and last.identity == 'remembered' and last.key.split('-', 1)[-1] != board

    def _key(self, target):
        """(key, identity): sysid + the board uid read now ('read'), else the one remembered for this address
        ('remembered', S6.9.1), else the address ('address')."""
        with self._lock:
            board = self._board
        replacement = getattr(target, 'replacement_source', '')
        address = replacement or self.link.status().address
        if board:
            old = self.identity.remember(address, target.sysid, board)
            if old and old != board and self.journal is not None:
                self.journal.add(WARNING, 'vehicle', 'За адресою {} (sysid {}) тепер інша плата: uid {}, раніше {}: '
                                                     'це інший робот, його власні налаштування'.format(
                                                         address, target.sysid, board, old))
            return 'sysid{}-{}'.format(target.sysid, board), 'read'
        known = None if replacement else self.identity.known(address, target.sysid)
        if known:
            if self.journal is not None:
                self.journal.add(INFO, 'vehicle', 'uid плати не прочитано, використовую відомий для цієї адреси '
                                                  '({}, sysid {}): {}'.format(address, target.sysid, known))
            return 'sysid{}-{}'.format(target.sysid, known), 'remembered'
        return 'sysid{}-{}'.format(target.sysid, address), 'address'

    def _ask_version(self, attempts=VERSION_ATTEMPTS):
        try:
            self.link.command(mavlink.MAV_CMD_REQUEST_MESSAGE, mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION,
                              timeout=VERSION_TIMEOUT_S, attempts=attempts)
        except Exception as exc:              # CommandTimeout / a robot without it: the key uses the address
            self._errors('version', 'AUTOPILOT_VERSION not available: %s', exc)
        deadline = time.perf_counter() + 1.0
        while time.perf_counter() < deadline and not self._stop.is_set():
            with self._lock:
                if self._version is not None:
                    return
            time.sleep(0.05)

    def _read(self, reason):
        target = self.link.status().target
        if target is None:
            return
        t0 = time.perf_counter()
        ardupilot = target.profile.name == 'ArduPilot'
        if reason in ('connected', 'reboot'):
            with self._lock:                 # maybe another robot now: never its predecessor's uid / version
                self._version = self._board = None
        if ardupilot:
            self._ask_version()          # the board uid for the cache key, the version for the summary
        key, identity = self._key(target)
        if reason == 'connected':        # _board was cleared above: a uid here is this connection's own answer
            self._same_robot(key)
            if self._same_complete_board(key) and self._stop.wait(REREAD_AFTER_S):
                return                   # S12 R2: the same board is back: its key parameters are read later
        with self._lock:
            version = self._version
        firmware = firmware_text(target.profile.name, target.mav_type, version)
        known = self.cache.load(key)
        cached = known if reason != 'reboot' and not getattr(target, 'replacement_source', '') else None
        reader = self._reader_factory(self.link)
        try:
            if ardupilot:
                probe, _ = reader.read(PROBE_PARAMS, self._stop)
            else:                        # PX4 / Generic: a short probe, most have no such parameters
                probe, _ = reader.read(PROBE_PARAMS, self._stop, timeout_s=PROBE_TIMEOUT_S,
                                       attempts=PROBE_ATTEMPTS)
            if self._stop.is_set():
                return
            if not probe and ardupilot and self._keep_same_board(key, reason):
                return                   # S7 C3: the same board keeps its configuration; asked again later
            if not probe and ardupilot:
                # a weak link, not a robot without parameters: no guess, try again
                outputs = Outputs(UNKNOWN, complete=False, reason='немає відповіді на запит параметрів; повторю')
                config = VehicleConfig(key, firmware, {}, PARAM_NAMES, outputs, read_s=time.perf_counter() - t0)
                self._retry_at = time.perf_counter() + RETRY_S
            elif not probe:
                config = VehicleConfig(key, firmware, {}, PARAM_NAMES, classify({}, readable=False),
                                       read_s=time.perf_counter() - t0)
            else:
                names = PARAM_NAMES
                params = dict(probe)
                if cached is not None:
                    fresh, _ = reader.read(KEY_PARAMS, self._stop)
                    with self._lock:
                        first_here = self._config is None or self._config.key != key
                    if first_here and not self._stop.is_set():
                        # S12 B5 (review 2026-12-24): the battery is read once per program start too (never on a
                        # reconnect): a cache from before B5 has none, and its failsafe may have been changed
                        # elsewhere (a change means a full read)
                        batteries, _ = reader.read(list(BATTERY_MONITORS), self._stop)
                        fresh.update(batteries)
                        details = [n for m in BATTERY_MONITORS if int(batteries.get(m) or 0)
                                   for n in BATTERY_DETAIL[m]]
                        if details and not self._stop.is_set():
                            fresh.update(reader.read(details, self._stop)[0])
                    params.update(fresh)
                    changed = [n for n, v in fresh.items() if cached['params'].get(n) != v]
                    if not changed:
                        params = dict(cached['params'], **fresh)
                        names = ()
                failed = {}
                if names:
                    values, failed = reader.read([n for n in names if n not in params], self._stop)
                    params.update(values)
                if names:                                # S12 B5: a battery's details only when it is monitored
                    wanted = [n for m in BATTERY_MONITORS if int(params.get(m) or 0)
                              for n in BATTERY_DETAIL[m] if n not in params]
                    if wanted and not self._stop.is_set():
                        values, _failed = reader.read(wanted, self._stop)
                        params.update(values)
                # S11 A4: re-read missing required params once more before giving up.
                missing = tuple(n for n in PARAM_NAMES if n not in params and n not in BATTERY_PARAMS)
                if missing and not self._stop.is_set():
                    values2, failed2 = reader.read(list(missing), self._stop)
                    params.update(values2)
                    failed = {**failed, **failed2}
                if self._stop.is_set():
                    return
                missing = tuple(n for n in PARAM_NAMES if n not in params and n not in BATTERY_PARAMS)
                # Missing because the param does not exist is normal (firmware differs); no answer = partial read.
                partial = any(failed.get(n) != 'не існує' for n in missing)
                doubt = self._identity_doubt(key, identity, known, params)
                if self.link.status().target is not target:
                    return
                if doubt is None and not partial:        # S11 A4: never cache an incomplete read as the robot's config
                    self.cache.save(key, params, firmware)
                config = VehicleConfig(key, firmware, params, missing, classify(params),
                                       from_cache=not names and not partial, read_s=time.perf_counter() - t0,
                                       identity=identity, identity_doubt=doubt, partial=partial)
        finally:
            reader.close()
        if self.link.status().target is not target:
            return
        self._kept_once = False
        self._publish(config)

    def _same_complete_board(self, key):
        """S12 R2: the board uid read on this connection is the one of the configuration in use, which was read in
        full: the same robot is back after an outage. Its key parameters are still read again (another GCS may have
        changed them), but only after REREAD_AFTER_S: the first seconds after a return carry the control packets,
        not 60 parameter requests (on TCP they share one socket buffer with the commands)."""
        with self._lock:
            last, board = self._config, self._board
        return (last is not None and board is not None and last.key == key and last.outputs.method != UNKNOWN
                and not last.partial and last.identity_doubt is None)

    def _keep_same_board(self, key, reason):
        """S7 C3: after a reconnect (or its retry) the board uid read on this connection matches the published
        configuration's, but the parameters did not come back (a weak link): keep that configuration and the
        link-loss audit made from it, instead of «мотори: не знайдено» (which stopped teleop on 2026-12-15)."""
        if reason not in ('connected', 'retry'):
            return False
        with self._lock:
            last, board = self._config, self._board
        if last is None or board is None or last.key != key or last.outputs.method == UNKNOWN:
            return False
        self._retry_at = time.perf_counter() + RETRY_S
        if self.journal is not None and not self._kept_once:
            self.journal.add(INFO, 'vehicle', 'Параметри після перепідключення ще не прочитано (слабкий зв’язок): '
                                              'той самий робот (uid плати), лишаю попередні налаштування; повторю')
        self._kept_once = True
        return True

    def _identity_doubt(self, key, identity, known, params):
        """S6.9.1: a remembered uid is trusted only when the key parameters match the ones saved for that robot; else
        it may be another robot on the same address (its own wiring): None or the reason, journaled."""
        if identity != 'remembered':
            return None
        if known is None:
            doubt = 'немає збережених параметрів цього робота, щоб перевірити, що це він'
        else:
            differ = [n for n in KEY_PARAMS if n in params and n in known['params'] and known['params'][n] != params[n]]
            if not differ:
                return None
            doubt = 'параметри відрізняються від збережених для цього робота ({}{})'.format(
                ', '.join(differ[:5]), '…' if len(differ) > 5 else '')
        if self.journal is not None:
            self.journal.add(WARNING, 'vehicle', 'uid плати не прочитано, а {}: можливо, інший робот на тій самій '
                                                 'адресі; ARM заборонено, доки uid не прочитано ({})'.format(doubt, key))
        return doubt

    def on_same_robot(self, fn):
        """S6.8.4: fn(key) right after a reconnect that found the same board uid (AUTOPILOT_VERSION) as the
        configuration published last: the same robot is back, before its parameters are read again (seconds on
        a weak link). Never without a uid (an address alone may be another robot)."""
        with self._lock:
            self._same_listeners.append(fn)

    def on_board(self, fn):
        """S17: fn(uid) each time the robot we drive says which board it is, at once (link thread: be quick)."""
        with self._lock:
            self._board_listeners.append(fn)

    def on_other_robot(self, fn):
        """S12 B2: fn(key, old_key) right after a reconnect whose board uid (read now) differs from the one of the
        configuration published last (read or remembered): another robot on the same address."""
        with self._lock:
            self._other_listeners.append(fn)

    def _same_robot(self, key):
        with self._lock:
            last, board = self._config, self._board
            same, other = list(self._same_listeners), list(self._other_listeners)
        if last is None or board is None:
            return
        if last.key == key:
            listeners, args = same, (key,)
        elif last.identity in ('read', 'remembered') and last.key.split('-', 1)[0] == key.split('-', 1)[0]:
            listeners, args = other, (key, last.key)
        else:
            return
        for fn in listeners:
            try:
                fn(*args)
            except Exception as exc:          # a consumer's bug must not stop the watch
                self._errors('listener', 'robot identity listener failed: %s', exc)

    def _publish(self, config):
        with self._lock:
            self._config = config
            listeners = list(self._listeners)
            first = (config.key, config.outputs) not in self._journaled
            self._journaled.add((config.key, config.outputs))
        if first and self.journal is not None:
            level = INFO if config.outputs.method != UNKNOWN else WARNING
            self.journal.add(level, 'vehicle', summary_text(config.firmware, config.outputs))
        for fn in listeners:
            try:
                fn(config)
            except Exception as exc:          # a consumer's bug must not stop the watch
                self._errors('listener', 'vehicle config listener failed: %s', exc)
