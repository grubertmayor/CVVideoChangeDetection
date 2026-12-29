"""Reference robot for the MAVLink teleoperation client (Generic profile, docs/robot_contract.md).

A standalone 4-wheel skid-steer rover simulated at 50 Hz that implements the minimal robot
contract, so the client can be tested without SITL:

    python -m tools.fake_robot                         # UDP server on 0.0.0.0:14560
    python -m tools.fake_robot --listen tcp:5770       # TCP server, one client at a time
    python -m tools.fake_robot --push udp:127.0.0.1:14550
    python -m tools.fake_robot --delay-ms 150 --jitter-ms 50 --loss 0.02
    python -m tools.fake_robot --profile lte_weak        # S6.1 link profiles (tools/link_impairment.py)

Transports (one, chosen by argument): `--listen udp:[HOST:]PORT` replies to the address the last
GCS packet came from; `--listen tcp:[HOST:]PORT` serves one client; `--push udp:HOST:PORT` sends
to a fixed GCS and accepts its replies. The impairment options apply to both directions, per
MAVLink message (over TCP a "lost" message is one the robot did not send or did not handle).

Axis convention (Generic): MANUAL_CONTROL x = throttle (-1000 reverse .. +1000 forward),
y = steering (-1000 left .. +1000 right); z, r and buttons are ignored.
Modes (HEARTBEAT custom_mode): 0 = MANUAL, 1 = HOLD, 2 = GUIDED (straight on at --initial-speed;
`--initial-speed V` starts the robot armed in GUIDED at V m/s, as a rover a GCS sent somewhere). TIMESYNC requests are answered (RTT probe).

Telemetry (S2.2): HEARTBEAT, SYS_STATUS, ATTITUDE, the IMU message (`--imu scaled|highres|raw`) and
LOCAL_POSITION_NED by default; BATTERY_STATUS (3 cells, `--cells`, `--battery-pack-only`), VFR_HUD and
SYSTEM_TIME on request (SET_MESSAGE_INTERVAL, REQUEST_DATA_STREAM) or `--rate NAME=HZ`.
`--no-battery-status` (SYS_STATUS only), `--battery-unknown` (MAVLink "unknown" values),
`--stop-message NAME:S` (stops one message after S s), `--reboot-at S` (the boot clock restarts and the
rates go back to the defaults, like an autopilot reboot). `--deny-disarm-moving` (S4.4): DISARM is DENIED
while moving unless forced (param2 21196, which teleop sends on every DISARM since S4.6.3), as some
autopilots do.

Link loss (S5, docs/robot_contract.md item 5): armed in MANUAL with no MANUAL_CONTROL for --control-timeout
(0.7 s), the motors go to neutral and the robot stays ARMED in MANUAL for as long as the loss lasts, with one
STATUSTEXT "Control timeout: motors neutral" per loss; the next MANUAL_CONTROL is obeyed at once. A lost GCS
HEARTBEAT changes nothing (ArduPilot FS_GCS_ENABLE 0). `--hold-after-arm S` (test option): HOLD by itself S s
after each ARM, as an autopilot with a mode-changing failsafe or another GCS would.

ArduPilot-like robots (S6.7.7, `--outputs passthrough|rover`): HEARTBEAT says ArduPilot Rover (modes MANUAL 0,
HOLD 4, GUIDED 15; MANUAL_CONTROL z = throttle, y = steering), AUTOPILOT_VERSION 4.7.3 on request, and the
parameters robot.vehicle_config reads are answered (PARAM_REQUEST_READ, PARAM_SET with the echo; unknown names
PARAM_ERROR). `--param NAME=VALUE` changes one. No RC receiver. Stock ArduPilot behaviour, as measured on SITL
4.7.3 (docs/robot_sim.md, S6.7.4):
- passthrough: SERVO1_FUNCTION 51 (RCIN1, left side), SERVO3_FUNCTION 53 (RCIN3, right side), RC_OVERRIDE_TIME 3.
  RC_CHANNELS_OVERRIDE drives the outputs also DISARMED; 0 releases a channel 1..8 and UINT16_MAX leaves it
  untouched; with no receiver a released / expired override keeps the last value: on a link loss the robot drives
  on without limit. A scaled function (140..155, RCINnScaled) with its SERVO_RC_FS_MSK bit goes to trim
  RC_FS_TIMEOUT after the last override (FS_THR_ENABLE not 0).
- rover: SERVO1_FUNCTION 73 / SERVO3_FUNCTION 74 (ThrottleLeft / Right), MANUAL_CONTROL needs ARM; on a loss
  after RC_FS_TIMEOUT: FS_ACTION 0 -> neutral (the S5 contract), 5 -> disarm (Terminate, bucefal2), else HOLD
  ("Radio Failsafe"), stock FS_ACTION 2.
`--prearm-fail "text;text"`: ARM is refused (MAV_RESULT_FAILED) with one STATUSTEXT "PreArm: text" each, unless
forced (param2 21196), like ArduPilot.

User functions (S8.6, with --outputs): RC override on any channel 1..18 (an output SERVOn_FUNCTION RCINn follows it);
MAV_CMD_DO_SET_SERVO on any output 1..16 is ACCEPTED and takes the output over until the next one, whatever its
SERVOn_FUNCTION (as measured on ArduPilot 4.7.3 SITL, docs/robot_aux.md: also a pass-through wheel output; PWM 0 = no
pulses, not a release); MAV_CMD_DO_SET_RELAY on relay N (0-based) works when RELAY{N+1}_FUNCTION is 1 and
RELAY{N+1}_PIN >= 0 (stock: 0 / -1, set them with --param), else FAILED (SITL: an unconfigured relay is FAILED);
`relays` holds the states. `--aux-ack-fail N`: the first N of these commands get no ACK (retries).
"""
import argparse
import math
import random
import select
import socket
import struct
import sys
import threading
import time

if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from tools.link_impairment import add_impairment_arguments, impairment_pair, parse_impairment_args
from robot import privacy
from robot.mavlink_v2 import disable_udp_connreset, mavlink
from robot.rc_monitor import scaled_output

MODE_MANUAL = 0
MODE_HOLD = 1
FS_TERMINATE = 5                       # FS_ACTION 5: Terminate (Rover: a disarm), bucefal2
MODE_GUIDED = 2          # drives straight on at --initial-speed (like a GCS "fly to here")
MODE_NAMES = {MODE_MANUAL: 'MANUAL', MODE_HOLD: 'HOLD', MODE_GUIDED: 'GUIDED'}
ARDUPILOT_MODES = {MODE_MANUAL: 0, MODE_HOLD: 4, MODE_GUIDED: 15}     # --outputs: our mode -> custom_mode
FORCE_ARM = 21196
ARDUPILOT_VERSION = (4 << 24) | (7 << 16) | (3 << 8) | 255           # 4.7.3 official
FUNC_RCPASSTHRU, FUNC_THROTTLE_LEFT, FUNC_THROTTLE_RIGHT = 1, 73, 74
RAW_RCIN, SCALED_RCIN = 51, 140                                     # RCIN1 / RCIN1Scaled (+ rc - 1)


def ardupilot_params(outputs):
    """Stock ArduRover 4.7.3 values of the parameters robot.vehicle_config reads, with the outputs of `outputs`."""
    params = {'RC_OVERRIDE_TIME': 3.0, 'RC_FS_TIMEOUT': 1.0, 'FS_THR_ENABLE': 1, 'FS_THR_VALUE': 910, 'FS_ACTION': 2,
              'FS_TIMEOUT': 1.5, 'FS_GCS_ENABLE': 0, 'SERVO_RC_FS_MSK': 0, 'RC_OPTIONS': 32, 'RC_PROTOCOLS': 1,
              'RCMAP_ROLL': 1, 'RCMAP_THROTTLE': 3, 'MAV_GCS_SYSID': 255, 'ARMING_SKIPCHK': 0, 'ARMING_REQUIRE': 1,
              'BRD_SAFETY_DEFLT': 0, 'BRD_SAFETYOPTION': 3, 'BRD_SAFETY_MASK': 0, 'PILOT_STEER_TYPE': 0,
              'MODE_CH': 8}
    for i in range(1, 17):
        params.update({'SERVO{}_FUNCTION'.format(i): 0, 'SERVO{}_MIN'.format(i): 1100,
                       'SERVO{}_TRIM'.format(i): 1500, 'SERVO{}_MAX'.format(i): 1900,
                       'SERVO{}_REVERSED'.format(i): 0, 'RC{}_MIN'.format(i): 1100, 'RC{}_TRIM'.format(i): 1500,
                       'RC{}_MAX'.format(i): 1900, 'RC{}_REVERSED'.format(i): 0, 'RC{}_OPTION'.format(i): 0,
                       'RC{}_DZ'.format(i): 30 if i in (1, 3, 4) else 0})      # Rover: steering / throttle / lateral
    for i in range(1, 7):                          # S8.6: relays, stock off (no pin)
        params.update({'RELAY{}_FUNCTION'.format(i): 0, 'RELAY{}_PIN'.format(i): -1})
    if outputs == 'passthrough':
        params.update(SERVO1_FUNCTION=RAW_RCIN, SERVO3_FUNCTION=RAW_RCIN + 2)
    else:
        params.update(SERVO1_FUNCTION=FUNC_THROTTLE_LEFT, SERVO3_FUNCTION=FUNC_THROTTLE_RIGHT)
    return params

TICK_HZ = 50
ARM_THROTTLE_LIMIT = 50          # |x| above this (of 1000) denies ARM
FORCE_DISARM = 21196             # COMMAND_LONG ARM_DISARM param2: disarm even when refused otherwise
MOVING_SPEED = 0.1               # m/s: --deny-disarm-moving refuses DISARM above it
MOVING_YAW_RATE = 0.1            # rad/s: ... or turning in place faster than this
CONTROL_TIMEOUT_TEXT = 'Control timeout: motors neutral'
BATTERY_FULL_V = 12.6            # 3S
BATTERY_EMPTY_V = 10.5
UINT16_MAX = 65535              # MAVLink "unknown" for uint16 fields

# telemetry messages and their default rates, Hz
DEFAULT_RATES = {
    'HEARTBEAT': 1.0,
    'SYS_STATUS': 1.0,
    'ATTITUDE': 10.0,
    'SCALED_IMU': 5.0,           # the IMU message chosen by --imu
    'LOCAL_POSITION_NED': 5.0,
}
# messages sent on request only (rate 0 until asked for, or --rate NAME=HZ)
ON_REQUEST = ('BATTERY_STATUS', 'VFR_HUD', 'SYSTEM_TIME', 'RC_CHANNELS', 'SERVO_OUTPUT_RAW')
IMU_MESSAGES = {'scaled': 'SCALED_IMU', 'highres': 'HIGHRES_IMU', 'raw': 'RAW_IMU'}
MSG_IDS = {name: getattr(mavlink, 'MAVLINK_MSG_ID_' + name) for name in (
    'HEARTBEAT', 'SYS_STATUS', 'ATTITUDE', 'SCALED_IMU', 'HIGHRES_IMU', 'RAW_IMU', 'LOCAL_POSITION_NED',
    'BATTERY_STATUS', 'VFR_HUD', 'SYSTEM_TIME', 'RC_CHANNELS', 'SERVO_OUTPUT_RAW')}
MSG_NAMES = {v: k for k, v in MSG_IDS.items()}
# REQUEST_DATA_STREAM stream id -> messages it controls (ArduPilot grouping; only the ones the robot has)
DATA_STREAMS = {
    mavlink.MAV_DATA_STREAM_RAW_SENSORS: ('SCALED_IMU', 'HIGHRES_IMU', 'RAW_IMU'),
    mavlink.MAV_DATA_STREAM_EXTENDED_STATUS: ('SYS_STATUS', 'BATTERY_STATUS', 'SYSTEM_TIME'),
    mavlink.MAV_DATA_STREAM_POSITION: ('LOCAL_POSITION_NED',),
    mavlink.MAV_DATA_STREAM_EXTRA1: ('ATTITUDE',),
    mavlink.MAV_DATA_STREAM_EXTRA2: ('VFR_HUD',),
    mavlink.MAV_DATA_STREAM_RC_CHANNELS: ('RC_CHANNELS', 'SERVO_OUTPUT_RAW'),
}
DATA_STREAMS[mavlink.MAV_DATA_STREAM_ALL] = tuple(n for names in DATA_STREAMS.values() for n in names)


def clamp(value, low, high):
    return max(low, min(high, value))


def approach(value, target, max_step):
    return value + clamp(target - value, -max_step, max_step)


def _host_port(spec, default_host):
    parts = spec.split(':')
    if len(parts) == 1:
        return default_host, int(parts[0])
    if len(parts) == 2:
        return parts[0] or default_host, int(parts[1])
    raise ValueError('expected [HOST:]PORT, got {!r}'.format(spec))


# --- transports ------------------------------------------------------------------------------
class UdpListen:
    name = 'udp-listen'

    def __init__(self, host, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.sock.setblocking(False)
        disable_udp_connreset(self.sock)
        self.port = self.sock.getsockname()[1]
        self.peer = None

    def fileno_list(self):
        return [self.sock]

    def receive(self, ready):
        chunks = []
        while True:
            try:
                data, addr = self.sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return chunks
            except ConnectionResetError:
                # Windows reports an ICMP port-unreachable of an earlier send here; harmless
                continue
            self.peer = addr
            chunks.append(data)

    def send(self, data):
        if self.peer is None:
            return False
        try:
            self.sock.sendto(data, self.peer)
            return True
        except OSError:
            return False

    @property
    def connected(self):
        return self.peer is not None

    def new_connection(self):
        return False

    def close(self):
        self.sock.close()


class UdpPush(UdpListen):
    name = 'udp-push'

    def __init__(self, host, port):
        super().__init__('0.0.0.0' if host not in ('127.0.0.1', 'localhost') else '127.0.0.1', 0)
        self.peer = (host, port)

    def receive(self, ready):
        chunks = []
        while True:
            try:
                data, _addr = self.sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return chunks
            except ConnectionResetError:
                continue
            chunks.append(data)


SELECT_ERRORS_MAX = 100          # in a row: no dropped connection, a real fault


class TcpListen:
    name = 'tcp-listen'

    def __init__(self, host, port):
        self.host = host
        self.server = self._listen(host, port)
        self.port = self.server.getsockname()[1]
        self.client = None
        self._new = False
        self._accepted = 0                         # connections accepted so far (S6.9.2: no duplicates)

    @staticmethod
    def _listen(host, port):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((host, port))
        server.listen(1)
        server.setblocking(False)
        return server

    def pause(self, paused):
        """S6.9 outage: no listener (a GCS's connect fails, as with the network down), back on the same port after."""
        if paused and self.server is not None:
            self.server.close()
            self.server = None
        elif not paused and self.server is None:
            self.server = self._listen(self.host, self.port)

    def fileno_list(self):
        return ([self.server] if self.server else []) + ([self.client] if self.client else [])

    def receive(self, ready):
        if self.server is not None and self.server in ready:
            try:
                conn, _addr = self.server.accept()
            except (BlockingIOError, InterruptedError):
                conn = None
            if conn is not None:
                if self.client is not None:        # one client: the newest wins
                    self.client.close()
                conn.setblocking(False)
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.client = conn
                self._new = True
                self._accepted += 1
        client = self.client                      # a test may drop() it from its own thread at any moment
        chunks = []
        while client is not None:
            try:
                data = client.recv(65535)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                data = b''
            if not data:
                self._gone(client)
                break
            chunks.append(data)
        return chunks

    def _gone(self, client):
        client.close()
        if self.client is client:
            self.client = None

    def send(self, data):
        client = self.client
        if client is None:
            return False
        try:
            client.sendall(data)
            return True
        except OSError:
            self._gone(client)
            return False

    @property
    def connected(self):
        return self.client is not None

    def new_connection(self):
        new, self._new = self._new, False
        return new

    def drop(self, reset=True):
        """S6.9 test hook: close the client's connection; reset=True sends a TCP RST (WinError 10054 on the
        GCS side, as the robot's bridge did after the user's Wi-Fi outage)."""
        client = self.client
        if client is None:
            return
        if reset:
            try:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            except OSError:
                pass
        self._gone(client)

    @property
    def clients_accepted(self):
        return self._accepted

    def close(self):
        if self.client is not None:
            self.client.close()
        if self.server is not None:
            self.server.close()


def open_transport(args):
    if args.push:
        proto, _, rest = args.push.partition(':')
        if proto != 'udp':
            raise ValueError('--push supports udp:HOST:PORT only')
        host, port = _host_port(rest, None)
        if host is None:
            raise ValueError('--push needs udp:HOST:PORT')
        return UdpPush(host, port)
    proto, _, rest = args.listen.partition(':')
    host, port = _host_port(rest, '0.0.0.0')
    if proto == 'udp':
        return UdpListen(host, port)
    if proto == 'tcp':
        return TcpListen(host, port)
    raise ValueError('--listen supports udp:[HOST:]PORT or tcp:[HOST:]PORT, got {!r}'.format(args.listen))


# --- the robot -------------------------------------------------------------------------------
class FakeRobot:
    def __init__(self, args, transport=None):
        """transport: an opened one with the interface of UdpListen / TcpListen (tools/sim/robot_net.py: a board with
        its own address); None: opened from the arguments."""
        self.args = args
        self.transport = transport if transport is not None else open_transport(args)
        self.uid = 0xFA4E0000 + self.transport.port if args.uid is None else args.uid
        self.port = self.transport.port
        self._mav = mavlink.MAVLink(None, srcSystem=args.sysid, srcComponent=1)
        self._parser = mavlink.MAVLink(None)
        self._parser.robust_parsing = True
        self.uplink, self.downlink = impairment_pair(args)
        self._rng = random.Random(args.seed)
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

        now = time.perf_counter()
        self.t_boot = now
        self.armed = args.initial_speed > 0
        self.mode = MODE_GUIDED if args.initial_speed > 0 else MODE_MANUAL
        self.failsafe = None                      # CONTROL_TIMEOUT_TEXT while MANUAL_CONTROL is missing, else None
        self.hold_at = None                       # --hold-after-arm: when the test HOLD is due
        self.manual_x = 0
        self.manual_y = 0
        self.last_manual = None                   # monotonic time of the last MANUAL_CONTROL
        self._manual_seq = {}                     # --fresh-only: (sysid, compid) -> (seq, time) last applied
        self.stale_rejected = 0                   # --fresh-only: MANUAL_CONTROL rejected as older
        self.control_ref = now                    # start of the control-timeout window
        self.throttle_out = 0.0
        self.steer_out = 0.0
        # S6.7.7 --outputs: parameters, RC channels (no receiver: 0 until overridden), outputs (PWM)
        self.ardupilot = args.outputs is not None
        self.params = ardupilot_params(args.outputs) if self.ardupilot else {}
        self.params.update(args.param)
        if self.ardupilot:
            self.args.control_timeout = float(self.params['RC_FS_TIMEOUT'])
        self.rc_in = [0] * 19                     # 1..18
        self.last_override = None
        self._prearm_failed = False
        self.servo_out = [0] * 17                 # 1..16
        self.servo_set = {}                       # S8.6: output -> PWM from DO_SET_SERVO (SERVOn_FUNCTION 0)
        self.relays = [0] * 16                    # S8.6: DO_SET_RELAY states
        self.aux_ack_fail = args.aux_ack_fail     # S8.6: this many DO_SET_SERVO / DO_SET_RELAY get no ACK
        # model state (NED, m, rad)
        self.north = 0.0
        self.east = 0.0
        self.yaw = 0.0
        self.speed = args.initial_speed
        self.yaw_rate = 0.0
        self.accel_fwd = 0.0
        # telemetry schedule
        self.t_start = now
        imu = IMU_MESSAGES[args.imu]
        self.messages = set(DEFAULT_RATES) - {'SCALED_IMU'} | {imu} | set(ON_REQUEST)
        if not args.battery_status:
            self.messages.discard('BATTERY_STATUS')
        self.default_rates = {name: 0.0 for name in self.messages}
        self.default_rates.update({n: hz for n, hz in DEFAULT_RATES.items() if n in self.messages})
        self.default_rates[imu] = DEFAULT_RATES['SCALED_IMU']
        for name, hz in args.rate:
            if name not in self.messages:
                raise ValueError('--rate {}: this robot does not send it (has {})'.format(
                    name, ', '.join(sorted(self.messages))))
            self.default_rates[name] = hz
        self.intervals = {}
        self.next_send = {}
        for name, hz in self.default_rates.items():
            self._set_rate(name, hz, now)
        self.rebooted = False
        # S6.9 test hooks (the user's Wi-Fi outage on robot1): set from the test's thread
        self.answer_version = True                # False: AUTOPILOT_VERSION requests go unanswered (no ACK)
        self.mute = False                         # True: keeps the connection and reads, sends nothing (stuck server)
        self._outage_until = 0.0                  # outage(): nothing read or sent until then
        self._drop_request = None                 # drop_client(): the run thread closes the TCP client
        self.override_log = None                  # a list: (perf_counter, chan1..8) of every RC override handled
        # statistics
        self.rx_counts = {}
        self.arm_disarm_counts = {'ARM': 0, 'DISARM': 0}   # S11 A1: commands received (not just attempted)
        self.mode_commands = 0                             # S12 B4: DO_SET_MODE / SET_MODE received
        self.tx_counts = {}
        self._rx_window = 0
        self._tx_window = 0
        self.rx_rate = 0.0
        self.tx_rate = 0.0

    # -- lifecycle ----------------------------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self.run, name='fake_robot', daemon=True)
        self._thread.start()

    def outage(self, seconds):
        """S6.9 test hook: a network outage of `seconds` (the user's Wi-Fi off). Nothing is sent; UDP datagrams that
        arrive are lost; on TCP the socket is not read, so what the GCS sends meanwhile waits in the TCP buffers
        and arrives late, at once, when the outage ends (as TCP retransmits after a real outage)."""
        self._outage_until = time.perf_counter() + float(seconds)

    def in_outage(self, now=None):
        return (now if now is not None else time.perf_counter()) < self._outage_until

    def drop_client(self, reset=True):
        """S6.9 test hook: the robot closes the TCP connection (reset=True: RST, WinError 10054 on Windows)."""
        self._drop_request = bool(reset)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(3)
        self.transport.close()

    def run(self):
        tick = 1.0 / TICK_HZ
        next_tick = time.perf_counter()
        next_status = next_tick + 1.0
        select_errors = 0
        while not self._stop.is_set():
            now = time.perf_counter()
            wake = min(next_tick, next_status)
            for q in (self.uplink, self.downlink):
                due = q.next_due()
                if due is not None:
                    wake = min(wake, due)
            timeout = max(0.0, min(wake - now, tick))
            if self._drop_request is not None and hasattr(self.transport, 'drop'):
                reset, self._drop_request = self._drop_request, None
                self.transport.drop(reset=reset)
            outage = self.in_outage(now)
            stream = hasattr(self.transport, 'pause')          # TCP
            if stream:
                self.transport.pause(outage)
            if outage and stream:
                time.sleep(timeout)                    # not read: the GCS's data waits in the TCP buffers
                ready = []
            else:
                try:
                    ready, _w, _x = select.select(self.transport.fileno_list(), [], [], timeout)
                    select_errors = 0
                except (OSError, ValueError):
                    if self._stop.is_set():
                        return
                    select_errors += 1
                    if select_errors > SELECT_ERRORS_MAX:
                        raise
                    ready = []                         # a test dropped the connection in this very moment
                    time.sleep(0.001)
            if outage and not stream:
                self.transport.receive(ready)          # UDP: lost in the outage
            elif not outage:
                self._receive(ready)
            now = time.perf_counter()
            for msg in self.uplink.pop_due(now):
                self._handle(msg, now)
            if now >= next_tick:
                self._step(tick, now)
                self._send_telemetry(now)
                next_tick += tick
                if next_tick < now - 0.5:            # far behind (debugger, suspend): resync
                    next_tick = now + tick
            for data in self.downlink.pop_due(now):
                if not (self.mute or self.in_outage(now)):
                    self.transport.send(data)
            if now >= next_status:
                self._status(now)
                next_status += 1.0

    # -- receive ------------------------------------------------------------------------------
    def _receive(self, ready):
        chunks = self.transport.receive(ready)
        if self.transport.new_connection():
            self._parser = mavlink.MAVLink(None)
            self._parser.robust_parsing = True
        now = time.perf_counter()
        for data in chunks:
            try:
                msgs = self._parser.parse_buffer(data) or []
            except mavlink.MAVError as exc:
                print(privacy.mask('fake_robot: bad MAVLink data: {}'.format(exc)), file=sys.stderr)
                continue
            for msg in msgs:
                if msg.get_type() != 'BAD_DATA':
                    self.uplink.submit(msg, now, aside=msg.get_type() == 'TIMESYNC')

    def _handle(self, msg, now):
        mtype = msg.get_type()
        with self._lock:
            self.rx_counts[mtype] = self.rx_counts.get(mtype, 0) + 1
            self._rx_window += 1
        if mtype == 'HEARTBEAT':
            return                                     # a lost GCS changes nothing (no GCS failsafe)
        target = getattr(msg, 'target_system', None)
        if target not in (None, 0, self.args.sysid):
            return
        if mtype == 'TIMESYNC':
            # a GCS measures the round trip with it: answer a request (tc1 == 0) with our clock,
            # its ts1 echoed; the impairment applies both ways, so the RTT is 2 x the delay
            if msg.tc1 == 0 and self.args.timesync:
                self._send(mavlink.MAVLink_timesync_message(int((now - self.t_boot) * 1e9) + 1, msg.ts1))
        elif mtype == 'PARAM_REQUEST_READ' and self.ardupilot:
            self._param_reply(_param_name(msg.param_id))
        elif mtype == 'PARAM_SET' and self.ardupilot:
            name = _param_name(msg.param_id)
            if name in self.params:
                self.params[name] = msg.param_value
                if name == 'RC_FS_TIMEOUT':
                    self.args.control_timeout = float(msg.param_value)
            self._param_reply(name)
        elif mtype == 'RC_CHANNELS_OVERRIDE' and self.ardupilot:
            self._override(msg, now)
        elif mtype == 'MANUAL_CONTROL':
            if self.args.fresh_only and self._stale(msg, now):
                return
            if self.ardupilot and self.args.outputs == 'passthrough':
                return                                 # pass-through outputs: MANUAL_CONTROL moves no motor here
            self.manual_x = clamp(msg.z if self.ardupilot else msg.x, -1000, 1000)
            self.manual_y = clamp(msg.y, -1000, 1000)
            self.last_manual = now
            self.failsafe = None                       # control is back: obeyed at once (rule 2)
            if self.mode == MODE_MANUAL:
                self.control_ref = now
        elif mtype == 'COMMAND_LONG':
            self._command(msg, now)
        elif mtype == 'SET_MODE':
            with self._lock:
                self.mode_commands += 1
            self._set_mode(self._mode_from_wire(msg.custom_mode), now)
        elif mtype == 'REQUEST_DATA_STREAM':
            hz = msg.req_message_rate if msg.start_stop else 0
            for name in DATA_STREAMS.get(msg.req_stream_id, ()):
                self._set_rate(name, hz, now)          # only the messages this robot has

    def _param_reply(self, name):
        if name in self.params:
            names = sorted(self.params)
            self._send(mavlink.MAVLink_param_value_message(
                name.encode(), float(self.params[name]), mavlink.MAV_PARAM_TYPE_REAL32, len(names),
                names.index(name)))
        elif hasattr(mavlink, 'MAVLink_param_error_message'):
            self._send(mavlink.MAVLink_param_error_message(0, 0, name.encode(), -1,
                                                           mavlink.MAV_PARAM_ERROR_DOES_NOT_EXIST))

    def _override(self, msg, now):
        """ArduPilot handle_rc_channels_override: 1..8 UINT16_MAX untouched, 0 releases; 9..18 0 / UINT16_MAX
        untouched, UINT16_MAX - 1 releases. No receiver: a released channel keeps its last value."""
        if self.override_log is not None:
            self.override_log.append((now, tuple(getattr(msg, 'chan{}_raw'.format(ch)) for ch in range(1, 9))))
        if self.params.get('RC_OVERRIDE_TIME', 3.0) == 0:
            return                                     # overrides disabled
        for ch in range(1, 19):
            value = getattr(msg, 'chan{}_raw'.format(ch), 0)
            if ch <= 8 and value in (0, 65535) or ch > 8 and value in (0, 65535, 65534):
                continue
            self.rc_in[ch] = value
        self.last_override = now
        if self.mode == MODE_MANUAL:
            self.control_ref = now                     # an override is RC input: no radio failsafe while it comes

    def _update_outputs(self, now):
        """Pass-through outputs from the RC channels (stock: raw holds forever; scaled + mask bit -> trim)."""
        lost = self.last_override is None or now - self.last_override > float(self.params['RC_FS_TIMEOUT'])
        fs = lost and int(self.params.get('FS_THR_ENABLE', 1)) != 0
        mask = int(self.params.get('SERVO_RC_FS_MSK', 0))
        for out in range(1, 17):
            func = int(self.params.get('SERVO{}_FUNCTION'.format(out), 0))
            if RAW_RCIN <= func < RAW_RCIN + 16:
                self.servo_out[out] = self.rc_in[func - RAW_RCIN + 1]
            elif func == FUNC_RCPASSTHRU:
                self.servo_out[out] = self.rc_in[out]
            elif SCALED_RCIN <= func < SCALED_RCIN + 16:
                rc = func - SCALED_RCIN + 1
                if fs and mask & (1 << (rc - 1)):
                    self.servo_out[out] = int(self.params.get('SERVO{}_TRIM'.format(out), 1500))
                elif self.rc_in[rc]:                   # ArduPilot: RCn range and RCn_DZ onto SERVOn range
                    scaled = scaled_output(self.params, rc, out, self.rc_in[rc])
                    self.servo_out[out] = self.rc_in[rc] if scaled is None else scaled   # no RCn_DZ: as raw
            else:
                self.servo_out[out] = 0
            if out in self.servo_set:                     # S8.6: DO_SET_SERVO takes the output over (SITL 4.7.3)
                self.servo_out[out] = self.servo_set[out]

    def _side(self, out):
        """The wheel speed of an ESC on output `out`: none within --esc-deadband of 1500, then a jump."""
        pwm = self.servo_out[out]
        if not pwm or abs(pwm - 1500) < self.args.esc_deadband:
            return 0.0
        return clamp((pwm - 1500) / 400.0, -1.0, 1.0)

    def _mode_from_wire(self, custom_mode):
        if not self.ardupilot:
            return custom_mode
        back = {v: k for k, v in ARDUPILOT_MODES.items()}
        return back.get(int(custom_mode), -1)

    def _stale(self, msg, now):
        """S6.2 (c) --fresh-only: a MANUAL_CONTROL older than the last applied one from the same sender (its
        MAVLink seq is behind: a reordered packet) is rejected; after a silence longer than the control timeout
        any seq is taken (the sender restarted)."""
        key = (msg.get_srcSystem(), msg.get_srcComponent())
        seq = msg.get_seq()
        last = self._manual_seq.get(key)
        if last is not None and now - last[1] <= self.args.control_timeout:
            ahead = (seq - last[0]) % 256
            if ahead == 0 or ahead >= 128:
                self.stale_rejected += 1
                return True
        self._manual_seq[key] = (seq, now)
        return False

    def _command(self, msg, now):
        cmd = msg.command
        result = mavlink.MAV_RESULT_UNSUPPORTED
        if cmd == mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
            with self._lock:
                key = 'ARM' if msg.param1 >= 0.5 else 'DISARM'
                self.arm_disarm_counts[key] += 1
            result = self._arm(msg.param1 >= 0.5, now, force=msg.param2 == FORCE_DISARM)    # NaN: not forced
            if result == mavlink.MAV_RESULT_DENIED and self.ardupilot and self._prearm_failed:
                result = mavlink.MAV_RESULT_FAILED              # ArduPilot: pre-arm checks failed
        elif cmd == mavlink.MAV_CMD_DO_SET_MODE:
            with self._lock:
                self.mode_commands += 1
            result = self._set_mode(self._mode_from_wire(int(msg.param2)), now)
        elif cmd in (mavlink.MAV_CMD_DO_SET_SERVO, mavlink.MAV_CMD_DO_SET_RELAY) and self.ardupilot:
            if self.aux_ack_fail > 0:
                self.aux_ack_fail -= 1
                return                                  # S8.6 --aux-ack-fail: no ACK (the sender retries)
            result = self._aux_command(cmd, msg)
        elif cmd == mavlink.MAV_CMD_SET_MESSAGE_INTERVAL and not self.args.message_interval:
            result = mavlink.MAV_RESULT_UNSUPPORTED     # --reject-message-interval: REQUEST_DATA_STREAM only
        elif cmd == mavlink.MAV_CMD_SET_MESSAGE_INTERVAL:
            name = MSG_NAMES.get(int(msg.param1))
            result = mavlink.MAV_RESULT_DENIED
            if name is not None and name in self.messages:
                interval_us = msg.param2
                if interval_us == 0:
                    hz = self.default_rates[name]
                elif interval_us < 0:
                    hz = 0
                else:
                    hz = 1e6 / interval_us
                self._set_rate(name, hz, now)
                result = mavlink.MAV_RESULT_ACCEPTED
        elif cmd == mavlink.MAV_CMD_REQUEST_MESSAGE and self.ardupilot and not self.answer_version and \
                int(msg.param1) == mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION:
            return                                      # S6.9 test hook: no reply, no ACK (the user's reconnect)
        elif cmd == mavlink.MAV_CMD_REQUEST_MESSAGE and self.ardupilot and \
                int(msg.param1) == mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION:
            self._send(mavlink.MAVLink_autopilot_version_message(
                capabilities=0, flight_sw_version=ARDUPILOT_VERSION, middleware_sw_version=0, os_sw_version=0,
                board_version=0, flight_custom_version=b'\0' * 8, middleware_custom_version=b'\0' * 8,
                os_custom_version=b'\0' * 8, vendor_id=0, product_id=0, uid=self.uid))
            result = mavlink.MAV_RESULT_ACCEPTED
        elif cmd == mavlink.MAV_CMD_REQUEST_MESSAGE:
            name = MSG_NAMES.get(int(msg.param1))
            if name is not None and name in self.messages:
                self._send(self._telemetry(name, now))
                result = mavlink.MAV_RESULT_ACCEPTED
        self._send(mavlink.MAVLink_command_ack_message(
            cmd, result, 0, 0, msg.get_srcSystem(), msg.get_srcComponent()))

    def _aux_command(self, cmd, msg):
        """S8.6: DO_SET_SERVO / DO_SET_RELAY like ArduPilot's AP_ServoRelayEvents (see the module docstring)."""
        if cmd == mavlink.MAV_CMD_DO_SET_SERVO:
            out, pwm = int(msg.param1), int(msg.param2)
            if not 1 <= out <= 16:
                return mavlink.MAV_RESULT_FAILED
            self.servo_set[out] = pwm
            self.servo_out[out] = pwm
            return mavlink.MAV_RESULT_ACCEPTED
        n = int(msg.param1)
        if not 0 <= n < 6 or int(self.params.get('RELAY{}_FUNCTION'.format(n + 1), 0)) != 1 \
                or int(self.params.get('RELAY{}_PIN'.format(n + 1), -1)) < 0:
            return mavlink.MAV_RESULT_FAILED
        self.relays[n] = 1 if msg.param2 >= 0.5 else 0
        return mavlink.MAV_RESULT_ACCEPTED

    def _fresh_throttle(self, now):
        fresh = self.last_manual is not None and now - self.last_manual <= self.args.control_timeout
        return self.manual_x if fresh else 0

    def _arm(self, arm, now, force=False):
        if not arm:
            moving = abs(self.speed) > MOVING_SPEED or abs(self.yaw_rate) > MOVING_YAW_RATE
            if self.armed and self.args.deny_disarm_moving and not force and moving:
                self._statustext('Disarm denied: moving', mavlink.MAV_SEVERITY_CRITICAL)
                return mavlink.MAV_RESULT_DENIED
            if self.armed:
                self.armed = False
                self.failsafe = None
                self._statustext('Disarmed', mavlink.MAV_SEVERITY_INFO)
            return mavlink.MAV_RESULT_ACCEPTED
        if self.armed:
            return mavlink.MAV_RESULT_ACCEPTED
        self._prearm_failed = False
        if self.args.prearm_fail and not force:
            for text in self.args.prearm_fail:
                self._statustext('PreArm: ' + text, mavlink.MAV_SEVERITY_CRITICAL)
            self._prearm_failed = True
            return mavlink.MAV_RESULT_DENIED
        prearm_left = self.args.prearm_seconds - (now - self.t_boot)
        if prearm_left > 0:
            self._statustext('PreArm: initialising ({:.0f} s left)'.format(math.ceil(prearm_left)),
                             mavlink.MAV_SEVERITY_CRITICAL)
            return mavlink.MAV_RESULT_DENIED
        if abs(self._fresh_throttle(now)) > ARM_THROTTLE_LIMIT:
            self._statustext('Arm denied: throttle not neutral', mavlink.MAV_SEVERITY_CRITICAL)
            return mavlink.MAV_RESULT_DENIED
        self.armed = True
        self.control_ref = now
        self.failsafe = None
        if self.args.hold_after_arm is not None:
            self.hold_at = now + self.args.hold_after_arm
        self._statustext('Armed', mavlink.MAV_SEVERITY_INFO)
        return mavlink.MAV_RESULT_ACCEPTED

    def _set_mode(self, mode, now):
        if mode not in MODE_NAMES:
            return mavlink.MAV_RESULT_DENIED
        self.mode = mode
        self.failsafe = None
        self.control_ref = now
        return mavlink.MAV_RESULT_ACCEPTED

    def _set_rate(self, name, hz, now):
        if name not in self.messages:
            return False
        self.intervals[name] = 1.0 / hz if hz > 0 else None
        self.next_send[name] = now
        return True

    def _reboot(self, now):
        """--reboot-at: the boot clock restarts and requested rates are forgotten, like an autopilot."""
        self.rebooted = True
        self.t_boot = now
        self._mav.seq = 0
        for name, hz in self.default_rates.items():
            self._set_rate(name, hz, now)

    # -- model --------------------------------------------------------------------------------
    def _check_failsafe(self, now):
        """Contract item 5 (S5): MANUAL_CONTROL missing -> motors neutral, still armed, mode unchanged."""
        if self.hold_at is not None and now >= self.hold_at:
            self.hold_at = None
            if self.armed:
                self.mode = MODE_HOLD
                self.failsafe = None
                self._statustext('Test: HOLD {:g} s after ARM'.format(self.args.hold_after_arm),
                                 mavlink.MAV_SEVERITY_WARNING)
        if not self.armed or self.mode != MODE_MANUAL or self.failsafe:
            return
        if now - self.control_ref > self.args.control_timeout and self.ardupilot and \
                int(self.params.get('FS_ACTION', 0)) != 0 and int(self.params.get('FS_THR_ENABLE', 1)) != 0:
            if int(self.params.get('FS_ACTION', 0)) == FS_TERMINATE:
                self.armed = False                     # S9.0: bucefal2's FS_ACTION 5 (Terminate) is a disarm
                self.manual_x = self.manual_y = 0
                self._statustext('Radio Failsafe', mavlink.MAV_SEVERITY_WARNING)
                self._statustext('Disarmed', mavlink.MAV_SEVERITY_INFO)
                return
            self.mode = MODE_HOLD                      # stock ArduPilot: radio failsafe -> FS_ACTION (2 = HOLD)
            self.manual_x = self.manual_y = 0
            self._statustext('Radio Failsafe', mavlink.MAV_SEVERITY_WARNING)
            return
        if now - self.control_ref > self.args.control_timeout:
            self.failsafe = CONTROL_TIMEOUT_TEXT
            # the sticks from before the loss are gone: an ARM or a mode change during the loss must not
            # bring them back (only a new MANUAL_CONTROL does)
            self.manual_x = self.manual_y = 0
            self._statustext(CONTROL_TIMEOUT_TEXT, mavlink.MAV_SEVERITY_WARNING)

    def _step(self, dt, now):
        self._check_failsafe(now)
        driving = self.armed and self.mode == MODE_MANUAL and not self.failsafe
        if self.ardupilot and self.args.outputs == 'passthrough':
            self._update_outputs(now)                  # pass-through: armed or not, any mode
            left, right = self._side(1), self._side(3)
            self.throttle_out, self.steer_out = (left + right) / 2.0, (left - right) / 2.0
        elif driving:
            self.throttle_out = self.manual_x / 1000.0
            self.steer_out = self.manual_y / 1000.0
        elif self.armed and self.mode == MODE_GUIDED and self.args.max_speed > 0:
            self.throttle_out = clamp(self.args.initial_speed / self.args.max_speed, -1.0, 1.0)
            self.steer_out = 0.0
        else:
            self.throttle_out = self.steer_out = 0.0
        # skid steer: left/right sides, steering +right speeds up the left side
        left = clamp(self.throttle_out + self.steer_out, -1.0, 1.0)
        right = clamp(self.throttle_out - self.steer_out, -1.0, 1.0)
        target_speed = (left + right) / 2.0 * self.args.max_speed
        target_rate = (left - right) / 2.0 * math.radians(self.args.max_turn_rate)
        old_speed = self.speed
        self.speed = approach(self.speed, target_speed, self.args.max_accel * dt)
        self.yaw_rate = approach(self.yaw_rate, target_rate, math.radians(self.args.max_turn_accel) * dt)
        self.accel_fwd = (self.speed - old_speed) / dt if dt > 0 else 0.0
        self.yaw = math.remainder(self.yaw + self.yaw_rate * dt, 2 * math.pi)
        self.north += self.speed * math.cos(self.yaw) * dt
        self.east += self.speed * math.sin(self.yaw) * dt

    def _battery(self, now):
        """(pack V, current cA, remaining %). The % follows the resting voltage (S5.3: an autopilot counts the
        charge, it does not jump with the sag under throttle)."""
        volts = self.battery_voltage(now)
        remaining = int(clamp((self.battery_rest(now) - BATTERY_EMPTY_V) / (BATTERY_FULL_V - BATTERY_EMPTY_V) * 100,
                              0, 100))
        current_ca = int((0.3 + 8.0 * max(abs(self.throttle_out), abs(self.steer_out))) * 100)
        return volts, current_ca, remaining

    def battery_rest(self, now):
        return max(BATTERY_EMPTY_V, self.args.battery_start_v - self.args.battery_drain * (now - self.t_boot))

    def battery_voltage(self, now):
        rest = self.battery_rest(now)
        sag = 0.8 * max(abs(self.throttle_out), abs(self.steer_out))
        return rest - sag + self._rng.gauss(0, 0.005)

    # -- send ---------------------------------------------------------------------------------
    def _send(self, msg):
        data = msg.pack(self._mav)                  # the sequence number is assigned here
        self._mav.seq = (self._mav.seq + 1) % 256
        mtype = msg.get_type()
        with self._lock:
            self.tx_counts[mtype] = self.tx_counts.get(mtype, 0) + 1
            self._tx_window += 1
        self.downlink.submit(data, aside=mtype == 'TIMESYNC')

    def _statustext(self, text, severity):
        self._send(mavlink.MAVLink_statustext_message(severity, text.encode('ascii')[:50]))

    def _send_telemetry(self, now):
        if self.args.reboot_at is not None and not self.rebooted and now - self.t_start >= self.args.reboot_at:
            self._reboot(now)
        if not self.transport.connected:
            return
        for name, interval in self.intervals.items():
            if interval is None or now < self.next_send[name]:
                continue
            stop_at = self.args.stop_message.get(name)
            if stop_at is not None and now - self.t_start >= stop_at:
                continue
            self._send(self._telemetry(name, now))
            self.next_send[name] += interval
            if self.next_send[name] < now:
                self.next_send[name] = now + interval

    def _telemetry(self, name, now):
        t_ms = int((now - self.t_boot) * 1000) & 0xFFFFFFFF
        noise = self._rng.gauss
        if name == 'HEARTBEAT':
            base = mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | mavlink.MAV_MODE_FLAG_MANUAL_INPUT_ENABLED
            if self.armed:
                base |= mavlink.MAV_MODE_FLAG_SAFETY_ARMED
            state = mavlink.MAV_STATE_ACTIVE if self.armed else mavlink.MAV_STATE_STANDBY
            if self.failsafe:
                state = mavlink.MAV_STATE_CRITICAL
            if self.ardupilot:
                return mavlink.MAVLink_heartbeat_message(
                    mavlink.MAV_TYPE_GROUND_ROVER, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, base,
                    ARDUPILOT_MODES[self.mode], state, 3)
            return mavlink.MAVLink_heartbeat_message(
                mavlink.MAV_TYPE_GROUND_ROVER, mavlink.MAV_AUTOPILOT_GENERIC, base, self.mode, state, 3)
        if name == 'SYS_STATUS':
            sensors = (mavlink.MAV_SYS_STATUS_SENSOR_3D_GYRO | mavlink.MAV_SYS_STATUS_SENSOR_3D_ACCEL
                       | mavlink.MAV_SYS_STATUS_SENSOR_MOTOR_OUTPUTS | mavlink.MAV_SYS_STATUS_SENSOR_BATTERY)
            volts, current_ca, remaining = self._battery(now)
            if self.args.battery_unknown:
                volts_mv, current_ca, remaining = UINT16_MAX, -1, -1
            else:
                volts_mv = int(volts * 1000)
            return mavlink.MAVLink_sys_status_message(
                sensors, sensors, sensors, 100, volts_mv, current_ca, remaining, 0, 0, 0, 0, 0, 0)
        if name == 'BATTERY_STATUS':
            volts, current_ca, remaining = self._battery(now)
            consumed = int((now - self.t_boot) / 3600.0 * current_ca * 10)       # cA * h -> mAh
            cells = [UINT16_MAX] * 10
            if self.args.battery_unknown:
                current_ca, consumed, remaining = -1, -1, -1
            elif self.args.battery_pack_only:
                cells[0] = int(volts * 1000)                 # ArduPilot style: the pack, no cells
            else:
                for i in range(self.args.cells):
                    cells[i] = int(volts / self.args.cells * 1000) - 10 * i
            return mavlink.MAVLink_battery_status_message(
                0, mavlink.MAV_BATTERY_FUNCTION_ALL, mavlink.MAV_BATTERY_TYPE_LIPO, 32767, cells, current_ca,
                consumed, -1, remaining, 0, 0, [0, 0, 0, 0], 0, 0)
        if name == 'VFR_HUD':
            return mavlink.MAVLink_vfr_hud_message(
                0.0, abs(self.speed), int(round(math.degrees(self.yaw))) % 360,
                int(abs(self.throttle_out) * 100), 0.0, 0.0)
        if name == 'SYSTEM_TIME':
            return mavlink.MAVLink_system_time_message(int(time.time() * 1e6), t_ms)
        if name == 'RC_CHANNELS':
            rc = list(self.rc_in[1:19])                 # 0: no input on that channel
            return mavlink.MAVLink_rc_channels_message(t_ms, 16 if self.args.receiver else 0, *rc, 255)
        if name == 'SERVO_OUTPUT_RAW':
            return mavlink.MAVLink_servo_output_raw_message(int((now - self.t_boot) * 1e6) & 0xFFFFFFFF, 0,
                                                            *self.servo_out[1:17])
        if name in ('HIGHRES_IMU', 'RAW_IMU'):
            g = 9.80665
            ax = self.accel_fwd + noise(0, 0.05)
            ay = self.speed * self.yaw_rate + noise(0, 0.05)
            az = -g + noise(0, 0.05)
            if name == 'HIGHRES_IMU':
                return mavlink.MAVLink_highres_imu_message(
                    int((now - self.t_boot) * 1e6), ax, ay, az, noise(0, 0.002), noise(0, 0.002), self.yaw_rate,
                    0.2, -0.0, -0.4, 1013.0, 0.0, 0.0, 25.0, 0x1FF, 0)
            return mavlink.MAVLink_raw_imu_message(                         # mG, mrad/s like ArduPilot
                int((now - self.t_boot) * 1e6), int(ax / g * 1000), int(ay / g * 1000), int(az / g * 1000),
                0, 0, int(self.yaw_rate * 1000), 200, 0, -400, 0, 0)
        if name == 'ATTITUDE':
            return mavlink.MAVLink_attitude_message(
                t_ms, noise(0, 0.005), noise(0, 0.005), self.yaw, noise(0, 0.002), noise(0, 0.002), self.yaw_rate)
        if name == 'SCALED_IMU':
            g = 9.80665
            ax = self.accel_fwd / g * 1000 + noise(0, 5)
            ay = self.speed * self.yaw_rate / g * 1000 + noise(0, 5)
            az = -1000 + noise(0, 5)
            return mavlink.MAVLink_scaled_imu_message(
                t_ms, int(ax), int(ay), int(az), int(noise(0, 2)), int(noise(0, 2)), int(self.yaw_rate * 1000),
                int(200 * math.cos(self.yaw)), int(-200 * math.sin(self.yaw)), -400)
        if name == 'LOCAL_POSITION_NED':
            return mavlink.MAVLink_local_position_ned_message(
                t_ms, self.north, self.east, 0.0,
                self.speed * math.cos(self.yaw), self.speed * math.sin(self.yaw), 0.0)
        raise KeyError(name)

    # -- console ------------------------------------------------------------------------------
    def status_line(self):
        return ('armed={} mode={:<6} thr={:+.2f} steer={:+.2f} speed={:+.2f}m/s V={:.2f} '
                'rx={:.0f}/s tx={:.0f}/s failsafe={}'.format(
                    int(self.armed), MODE_NAMES[self.mode], self.throttle_out, self.steer_out, self.speed,
                    self.battery_voltage(time.perf_counter()), self.rx_rate, self.tx_rate,
                    self.failsafe or 'none'))

    def _status(self, now):
        with self._lock:
            self.rx_rate, self._rx_window = float(self._rx_window), 0
            self.tx_rate, self._tx_window = float(self._tx_window), 0
        if not self.args.quiet:
            print(self.status_line(), flush=True)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tools.fake_robot', description=__doc__.split('\n\n')[0])
    link = parser.add_mutually_exclusive_group()
    link.add_argument('--listen', default=None,
                      help='udp:[HOST:]PORT or tcp:[HOST:]PORT, server (default udp:14560, host 0.0.0.0)')
    link.add_argument('--push', default=None, help='udp:HOST:PORT, send to a fixed GCS')
    parser.add_argument('--max-speed', type=float, default=1.0, help='m/s at full throttle (default 1.0)')
    parser.add_argument('--max-turn-rate', type=float, default=90.0,
                        help='deg/s at full steering, turning in place (default 90)')
    parser.add_argument('--max-accel', type=float, default=8.0, help='m/s^2 (default 8)')
    parser.add_argument('--max-turn-accel', type=float, default=720.0, help='deg/s^2 (default 720)')
    parser.add_argument('--control-timeout', type=float, default=0.7,
                        help='s without MANUAL_CONTROL before the motors go to neutral; the robot stays armed '
                             'in MANUAL (default 0.7)')
    parser.add_argument('--fresh-only', action='store_true',
                        help='S6.2: reject a MANUAL_CONTROL whose MAVLink seq is older than the last applied one from '
                             'the same sender (a reordered packet); recommended for custom firmware (robot_contract.md)')
    parser.add_argument('--hold-after-arm', type=float, default=None, metavar='S',
                        help='test option: switch to HOLD by itself S s after each ARM (an autopilot failsafe '
                             'or another GCS changing the mode)')
    parser.add_argument('--battery-start-v', type=float, default=BATTERY_FULL_V,
                        help='resting battery voltage at the start, V (default {}: a full 3S)'.format(BATTERY_FULL_V))
    parser.add_argument('--battery-drain', type=float, default=0.0005,
                        help='resting battery voltage drop, V/s (default 0.0005)')
    parser.add_argument('--prearm-seconds', type=float, default=0.0,
                        help='ARM is denied ("PreArm: initialising") for this long after start, '
                             'like an autopilot whose pre-arm checks are not ready yet (default 0)')
    parser.add_argument('--deny-disarm-moving', action='store_true',
                        help='DISARM is DENIED ("Disarm denied: moving") above {} m/s or turning, unless forced with '
                             'param2 = {} (teleop sends it on every DISARM, S4.6.3)'.format(MOVING_SPEED, FORCE_DISARM))
    parser.add_argument('--no-timesync', dest='timesync', action='store_false',
                        help='do not answer TIMESYNC requests (a robot without it; RTT then from COMMAND_ACK)')
    parser.add_argument('--initial-speed', type=float, default=0.0,
                        help='start armed in GUIDED, driving straight on at this speed, m/s (default 0: '
                             'disarmed in MANUAL); a mode change ends it, braking at --max-accel')
    parser.add_argument('--imu', choices=sorted(IMU_MESSAGES), default='scaled',
                        help='the IMU message: scaled = SCALED_IMU (mG, mrad/s), highres = HIGHRES_IMU (SI), '
                             'raw = RAW_IMU (mG, mrad/s like ArduPilot) (default scaled)')
    parser.add_argument('--rate', action='append', default=[], type=_rate_arg, metavar='NAME=HZ',
                        help='initial rate of a message (0 = off); repeatable, e.g. --rate BATTERY_STATUS=1')
    parser.add_argument('--no-battery-status', dest='battery_status', action='store_false',
                        help='no BATTERY_STATUS at all (the battery from SYS_STATUS only)')
    parser.add_argument('--cells', type=int, default=3, help='BATTERY_STATUS cell count (default 3)')
    parser.add_argument('--battery-pack-only', action='store_true',
                        help='BATTERY_STATUS voltages[0] = the pack, no cells (as ArduPilot does)')
    parser.add_argument('--battery-unknown', action='store_true',
                        help='battery values "unknown" (UINT16_MAX / -1) in SYS_STATUS and BATTERY_STATUS')
    parser.add_argument('--stop-message', action='append', default=[], type=_stop_arg, metavar='NAME:S',
                        help='stop sending NAME S seconds after the start (others continue); repeatable')
    parser.add_argument('--reboot-at', type=float, default=None, metavar='S',
                        help='S seconds after the start the boot clock restarts and the rates go back to the '
                             'defaults, like an autopilot reboot')
    parser.add_argument('--reject-message-interval', dest='message_interval', action='store_false',
                        help='answer SET_MESSAGE_INTERVAL with UNSUPPORTED (REQUEST_DATA_STREAM still works)')
    parser.add_argument('--quiet', action='store_true', help='no status line')
    parser.add_argument('--sysid', type=int, default=1, help='S9.2: the robot\'s MAVLink sysid (two robots on one '
                        'line in a test)')
    parser.add_argument('--uid', type=lambda text: int(text, 0), default=None,
                        help='S17: the board uid of AUTOPILOT_VERSION (default 0xFA4E0000 + port), e.g. 0x1234')
    parser.add_argument('--no-receiver', dest='receiver', action='store_false',
                        help='RC_CHANNELS chancount 0, as ArduPilot without an RC receiver (robot1)')
    parser.add_argument('--outputs', choices=('passthrough', 'rover'), default=None,
                        help='S6.7.7: an ArduPilot-like robot with readable parameters: pass-through outputs '
                             '(RCIN1 / RCIN3, RC_CHANNELS_OVERRIDE, works disarmed) or rover functions '
                             '(ThrottleLeft / Right, MANUAL_CONTROL); stock link-loss behaviour (default: Generic)')
    parser.add_argument('--param', action='append', default=[], type=_param_arg, metavar='NAME=VALUE',
                        help='with --outputs: one parameter value (repeatable)')
    parser.add_argument('--aux-ack-fail', type=int, default=0, metavar='N',
                        help='S8.6: the first N DO_SET_SERVO / DO_SET_RELAY commands get no COMMAND_ACK (retries)')
    parser.add_argument('--esc-deadband', type=float, default=0.0, metavar='US',
                        help='pass-through outputs: the wheels do not turn within US of 1500 (an ESC dead band)')
    parser.add_argument('--prearm-fail', type=_prearm_arg, default=(), metavar='"TEXT;TEXT"',
                        help='ARM refused with STATUSTEXT "PreArm: TEXT" each, unless forced (21196)')
    add_impairment_arguments(parser)               # with --profile (tools/link_impairment.py PROFILES)
    args = parse_impairment_args(parser, argv)
    if args.listen is None and args.push is None:
        args.listen = 'udp:14560'
    args.stop_message = dict(args.stop_message)
    if args.param and args.outputs is None:
        parser.error('--param needs --outputs')
    if not 1 <= args.cells <= 10:
        parser.error('--cells must be 1..10')
    return args


def _rate_arg(text):
    name, sep, hz = text.partition('=')
    try:
        if not sep or name not in MSG_IDS or float(hz) < 0:
            raise ValueError
        return name, float(hz)
    except ValueError:
        raise argparse.ArgumentTypeError('expected NAME=HZ with NAME one of {}, got {!r}'.format(
            ', '.join(sorted(MSG_IDS)), text)) from None


def _param_arg(text):
    name, sep, value = text.partition('=')
    try:
        if not sep or not name:
            raise ValueError
        return name.strip().upper(), float(value)
    except ValueError:
        raise argparse.ArgumentTypeError('expected NAME=VALUE, got {!r}'.format(text)) from None


def _prearm_arg(text):
    return tuple(t.strip() for t in text.split(';') if t.strip())


def _param_name(param_id):
    return (param_id.decode('ascii', 'replace') if isinstance(param_id, bytes) else str(param_id)).rstrip('\x00')


def _stop_arg(text):
    name, sep, seconds = text.partition(':')
    try:
        if not sep or name not in MSG_IDS:
            raise ValueError
        return name, float(seconds)
    except ValueError:
        raise argparse.ArgumentTypeError('expected NAME:SECONDS, got {!r}'.format(text)) from None


def main(argv=None):
    args = parse_args(argv)
    try:
        robot = FakeRobot(args)
    except (OSError, ValueError) as exc:
        print('fake_robot: {}'.format(exc), file=sys.stderr)
        return 2
    where = args.push or args.listen
    print('fake_robot: {} {} (port {}), {}delay {} ms, jitter {} ms, loss {}'.format(
        robot.transport.name, where, robot.port, 'profile {}, '.format(args.profile) if args.profile else '',
        args.delay_ms, args.jitter_ms, args.loss), flush=True)
    try:
        robot.run()
    except KeyboardInterrupt:
        pass
    finally:
        robot.transport.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
