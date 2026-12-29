"""MavLink: one MAVLink connection to a robot, Qt-free (tools and tests use it; the UI adapts it).

    link = MavLink(LinkSettings(transport='udp_client', host='10.0.0.5', port=14550))
    link.subscribe('state', lambda old, new, status: ...)
    link.start()
    status = link.status()             # LinkStatus snapshot, thread-safe
    ack = link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
    link.close()

One link thread owns the socket: it receives and parses, sends the GCS HEARTBEAT (1 Hz from the
start: a robot that listens on UDP answers only after our first packet) and the TIMESYNC RTT probe,
and moves the state:

    DISCONNECTED -> CONNECTING (socket, address, TCP connect) -> WAITING_HEARTBEAT
      -> CONNECTED <-> DEGRADED (HEARTBEAT age > degraded_after_s) <-> LOST (> lost_after_s)

Once the target has been heard the state follows its HEARTBEAT age only, whatever the socket does:
the operator sees LOST, never CONNECTING, when the vehicle is gone. TCP: when the socket closes the
link is DEGRADED at once (the transport is known to be gone; no need to wait degraded_after_s), LOST
after lost_after_s, and reconnects meanwhile with backoff (reconnect_min_s doubling to
reconnect_max_s) on the same transport; LinkStatus.reconnecting / reconnect_attempts / reconnect_in_s
tell that apart. After a reconnect the state stays DEGRADED/LOST until a fresh HEARTBEAT. No
transport is ever switched automatically: a hint says what to check instead.

Rates (rx/tx) are over the last second ending now, RTT over the last stats_window_s and n/a when LOST:
nothing is frozen at its last value. armed / mode keep their last known value with
vehicle_state_age_s and vehicle_state_stale.

Target (S17): the autopilot of the device behind the typed address, as robot.chosen_robot.RobotCheck decides it; a
sysid never decides which robot it is. UDP datagrams of anybody else are dropped before the parser and counted
(LinkStatus.others_heard), and nothing is ever sent to them. Several autopilots behind the address: the link refuses
(LinkStatus.refusal) and closes; found only after the choice: refusal without closing, ARM is blocked. No address:
nobody is picked. On a serial port the first vehicle is the target, as before. Loss counts the target's sequence gaps only: an autopilot forwards packets
of other GCS from its other channels with their own sequence numbers (docs/robot_sim.md).

Events (subscribe(event, fn)) are called from the link thread, without the link's lock held; the
consumer marshals them (Qt later). 'state' (old, new, status), 'target' (Identity), 'statustext'
(severity, text, src), 'choice' (code, info: S17, how the robot was told from the others: CHOICES), 'hint' (code, text), 'message' (msg, t), 'reconnect' (attempt, error: a failed
attempt to reopen a closed TCP socket). Times are time.perf_counter().

S9.1 serial (USB to the autopilot, SiK / RFD radios): `serial DEVICE BAUD` (LinkSettings host = device, port = baud).
A reader thread feeds a socketpair, so the link thread selects on it as on a socket (pyserial has no select() on
Windows). The port vanishing (USB unplugged) closes it like a TCP reset: DEGRADED, LOST after lost_after_s, and it is
reopened with the same backoff until the port returns; the S6.9 identity rules decide whether it is the same robot.
No TCP-only logic (hold, stale reconnect) runs on serial.
"""
import collections
import dataclasses
import enum
import logging
import re
import select
import socket
import statistics
import struct
import threading
import time

from robot import firewall, privacy, profiles, reasons
from robot.chosen_robot import (LISTEN_S, NON_VEHICLE_TYPES, RobotCheck, Verdict, is_vehicle_heartbeat,  # noqa: F401
                                same_autopilot)
from robot.mavlink_v2 import UdpParsers, board_uid, mavlink
from robot.search import (BOTH_LIVE, GIVE_UP_S, NOT_FOUND_S, RobotSearch, accept_probes, is_ip, look_up,
                          serve_probes)
from robot.settings import LinkSettings
from robot.transports import (DSCP_EF_TOS, TICK_S, _Closed, _OpenError, _TcpClient, _TcpSide,  # noqa: F401
                              _TcpStream, _Udp)

log = logging.getLogger(__name__)

EVENTS = ('state', 'target', 'statustext', 'hint', 'message', 'reconnect', 'bad_data', 'foreign_heartbeat',
          'foreign_control', 'udp_conflict', 'choice')
# S17: 'choice' codes. info: {'how': the method, 'auto': the type is Auto, 'others': how many, 'vehicles': (Identity, ...)},
# with the robot's address also 'heartbeat': the HEARTBEAT it was chosen by (its 'message' event came before there was a target)
CHOICES = ('typed_address',            # the typed address answers
           'other_address',            # another address answers, it returned our numbers: the same device
           'others',                   # other robots are heard on this port (once)
           'several', 'several_same')  # several robots behind the address: refused
OTHERS_AFTER_S = 1.5         # their HEARTBEATs come once a second: count them this long before naming a number
# S6.9.3: control messages another program may send to the robot (by msgid, also read from a bad frame's header);
# COMMAND_LONG only as ARM/DISARM (other commands, e.g. stream requests, are not control)
FOREIGN_CONTROL = {mavlink.MAVLINK_MSG_ID_RC_CHANNELS_OVERRIDE: 'RC_CHANNELS_OVERRIDE',
                   mavlink.MAVLINK_MSG_ID_MANUAL_CONTROL: 'MANUAL_CONTROL'}
BAD_DATA_EVENT_S = 30.0       # S6.7.6: 'bad_data' (count, reason, source) at most once per this, the first at once
HOLD_GAP_FACTOR = 2.0        # S6.9.2: control_hold waits at least this many usual gaps between vehicle messages
SIDE_EVERY_S = 1.0           # S12 R2 [ПРИПУЩЕННЯ]: a new side TCP connection this often while the current one is silent
SIDE_LIFE_S = 2.0            # S12 R2 [ПРИПУЩЕННЯ]: a side connection without data is given up after this long (one
                             # still connecting: tcp_connect_timeout_s); a fresh SYN goes out at most SIDE_EVERY_S after
                             # the link is back
TAKE_OVER_S = 1.0            # S17 B: TCP listen: the robot's new connection takes over once the old one is silent this long
SIDE_STAYS_S = 0.04          # S17: the first of several side connections must stay open this long to be taken
DROPPABLE = frozenset({'MANUAL_CONTROL', 'RC_CHANNELS_OVERRIDE'})   # only the newest matters: dropped (S6.2, S6.7.2)
RATE_WINDOW_S = 1.0          # rx/tx rates: the last second, ending now
SERIAL_READ_TIMEOUT_S = 0.05  # S9.1: the reader thread checks for close() at least this often
SERIAL_WRITE_TIMEOUT_S = 0.2
SERIAL_OUTBOX_MAX = 512      # S9.1: bytes waiting in the port's output; more -> a droppable message is dropped (S6.2)

_BAD_MSGID = re.compile(r'msgID (\d+)')


class FrameHeader(collections.namedtuple('FrameHeader', 'version length seq sysid compid msgid')):
    """S6.8.6: the header of a MAVLink frame (also a bad one: BAD_DATA carries the frame's bytes)."""

    def text(self):
        name = mavlink.mavlink_map.get(self.msgid)
        return 'MAVLink{} sysid {} compid {} seq {} len {} msgID {}{}'.format(
            self.version, self.sysid, self.compid, self.seq, self.length, self.msgid,
            ' ({})'.format(name.msgname) if name is not None else '')


def frame_header(data):
    """FrameHeader of a MAVLink 1 (0xFE) or 2 (0xFD) frame from its first bytes, else None (no prefix / too short)."""
    data = bytes(data or b'')
    if len(data) >= 10 and data[0] == mavlink.PROTOCOL_MARKER_V2:
        return FrameHeader(2, data[1], data[4], data[5], data[6], int.from_bytes(data[7:10], 'little'))
    if len(data) >= 6 and data[0] == mavlink.PROTOCOL_MARKER_V1:
        return FrameHeader(1, data[1], data[2], data[3], data[4], data[5])
    return None


def enum_name(enum_type, value):
    entry = mavlink.enums[enum_type].get(value)
    return entry.name if entry else str(value)


class LinkState(str, enum.Enum):
    DISCONNECTED = 'DISCONNECTED'
    CONNECTING = 'CONNECTING'
    WAITING_HEARTBEAT = 'WAITING_HEARTBEAT'
    CONNECTED = 'CONNECTED'
    DEGRADED = 'DEGRADED'
    LOST = 'LOST'


class CommandTimeout(TimeoutError):
    """No COMMAND_ACK for a command after every attempt."""


class _RateLimitedLog:
    """Logs the 1st, 10th, 100th and every 1000th occurrence of each kind of error."""

    def __init__(self, prefix='MAVLink link: '):
        self.counts = collections.Counter()
        self.prefix = prefix

    def __call__(self, kind, text, *args):
        self.counts[kind] += 1
        n = self.counts[kind]
        if n in (1, 10, 100) or n % 1000 == 0:
            log.warning(self.prefix + text + ' (%d so far)', *args, n)


@dataclasses.dataclass
class SourceStats:
    """What one (sysid, compid) sent on this link."""
    received: int = 0
    lost: int = 0                     # sequence gaps (for a forwarded source: packets not forwarded)
    last_seq: int = None
    last_seen: float = None
    mav_type: int = None              # from its HEARTBEAT, None before one
    autopilot: int = None
    msg_types: dict = dataclasses.field(default_factory=dict)    # message type -> count

    def count(self, seq):
        """Count a packet; return the packets newly counted lost (negative for a late one)."""
        gap = (seq - self.last_seq - 1) % 256 if self.last_seq is not None else 0
        self.received += 1
        if gap < 128:
            self.lost += gap
            self.last_seq = seq
            return gap
        if gap != 255 and self.lost > 0:
            # a late (reordered) packet: it was counted lost when its number was skipped
            self.lost -= 1
            return -1
        return 0                       # gap == 255: a duplicate of the last packet, nothing lost

    @property
    def loss(self):
        total = self.lost + self.received
        return self.lost / total if total else 0.0

    def describe(self):
        """Its HEARTBEAT type, else the message types seen (a GCS whose HEARTBEAT is not forwarded)."""
        if self.mav_type is not None:
            return enum_name('MAV_TYPE', self.mav_type)
        return 'no HEARTBEAT: ' + ', '.join('{} {}'.format(k, v) for k, v in sorted(self.msg_types.items()))


@dataclasses.dataclass(frozen=True)
class Identity:
    """A vehicle from its HEARTBEAT."""
    sysid: int
    compid: int
    autopilot: int
    mav_type: int
    mavlink_version: int
    profile: profiles.Profile
    replacement_source: str = ''    # unverified UDP replacement: never use the previous address's mapping

    @property
    def autopilot_name(self):
        return enum_name('MAV_AUTOPILOT', self.autopilot)

    @property
    def type_name(self):
        return enum_name('MAV_TYPE', self.mav_type)


@dataclasses.dataclass(frozen=True)
class OtherSource:
    """A source on the link that is not the target (another GCS, a companion, another vehicle)."""
    sysid: int
    compid: int
    kind: str                         # HEARTBEAT type name, or 'no HEARTBEAT: <message types>'
    mav_type: int
    received: int
    seq_gaps: int
    last_seen_age_s: float
    msg_types: dict

    @property
    def is_gcs(self):
        """A GCS: by its HEARTBEAT, or (no HEARTBEAT forwarded, as ArduPilot does between GCS of one
        sysid) a source with only GCS broadcasts."""
        if self.mav_type is not None:
            return self.mav_type == mavlink.MAV_TYPE_GCS
        return bool(self.msg_types) and set(self.msg_types) <= _GCS_BROADCASTS


_GCS_BROADCASTS = frozenset({'TIMESYNC', 'COMMAND_LONG', 'COMMAND_INT', 'REQUEST_DATA_STREAM', 'SYSTEM_TIME',
                             'STATUSTEXT', 'FILE_TRANSFER_PROTOCOL', 'PARAM_REQUEST_LIST', 'MANUAL_CONTROL',
                             'RC_CHANNELS_OVERRIDE'})


def link_state(silence_s, heartbeat_age_s, settings, transport_up=True, heard_on_socket=True):
    """S7 C1: LOST only when nothing at all came for lost_after_s. A HEARTBEAT that is late while other messages
    still arrive is DEGRADED (the 2026-12-15 rides: six LOSTs with messages 3-1100 ms apart, the HEARTBEATs lost).

    DEGRADED: the socket is gone or not heard on yet, or the HEARTBEAT is older than degraded_after_s."""
    if silence_s > settings.lost_after_s:
        return LinkState.LOST
    if not transport_up or not heard_on_socket or heartbeat_age_s > settings.degraded_after_s:
        return LinkState.DEGRADED
    return LinkState.CONNECTED


def vehicle_state_stale(state, heartbeat_age_s, settings, hb_on_socket=True):
    """Armed / mode come only from the HEARTBEAT: stale unless CONNECTED / DEGRADED with HEARTBEATs on this socket,
    and (S7 C1: DEGRADED may now last with telemetry but no HEARTBEAT) when the HEARTBEAT is older than
    lost_after_s."""
    state = getattr(state, 'name', state)
    return (state not in ('CONNECTED', 'DEGRADED') or not hb_on_socket or heartbeat_age_s is None
            or heartbeat_age_s > settings.lost_after_s)


@dataclasses.dataclass(frozen=True)
class LinkStatus:
    """A snapshot of the link (all times in seconds; None = not known yet)."""
    state: LinkState
    state_age_s: float
    transport: str
    address: str
    target: Identity = None
    vehicles: tuple = ()               # Identity of every vehicle heard (several answer: choose by target_sysid)
    armed: bool = None                         # last known (see vehicle_state_stale)
    custom_mode: int = None
    mode_name: str = None
    vehicle_state_age_s: float = None          # age of the HEARTBEAT armed / mode come from
    vehicle_state_stale: bool = True           # True unless CONNECTED / DEGRADED: armed / mode may be old
    heartbeat_age_s: float = None
    hb_interval_max_window_s: float = None    # longest gap between target HEARTBEATs, last stats_window_s
    hb_interval_max_s: float = None           # the same since the start
    loss_window: float = None                 # target sequence-gap loss 0..1, last stats_window_s
    loss_total: float = None
    received: int = 0                          # target packets
    lost: int = 0
    bad_data: int = 0
    bad_data_ids: dict = dataclasses.field(default_factory=dict)
    bad_data_reason: str = None                # S6.7.6: pymavlink's reason for the last BAD_DATA
    bad_data_source: str = None                # and the address it came from (host:port)
    bad_data_header: str = None                # S6.8.6: FrameHeader.text() of the last bad frame
    rx_msgs_per_s: float = 0.0                 # last RATE_WINDOW_S, ending now
    rx_bytes_per_s: float = 0.0
    tx_bytes_per_s: float = 0.0
    rtt_source: str = None                     # 'TIMESYNC', 'COMMAND_ACK' or None (n/a)
    rtt_last_s: float = None                   # None: no sample in the last stats_window_s, or LOST
    rtt_median_s: float = None                 # last stats_window_s
    rtt_max_s: float = None
    rtt_p95_s: float = None                    # S6.4: last stats_window_s
    rx_silence_s: float = None                 # S6.4: since the last message of the target (an outage: grows)
    rx_gap_max_window_s: float = None          # S6.4: longest gap between target messages, last stats_window_s
    rx_window_packets: int = None              # S6.4: target packets (received + lost) loss_window is from
    other_sources: tuple = ()                  # OtherSource
    hint_code: str = None
    hint: str = None
    send_errors: int = 0
    send_blocked: int = 0                      # MANUAL_CONTROL dropped: the TCP socket was full (S6.2)
    control_held: int = 0                      # S6.9.2: stick commands not sent: TCP silence (control_hold)
    connects: int = 0
    reconnecting: bool = False                 # the socket closed after a connection; reopening it
    reconnect_attempts: int = 0                # attempts to reopen since it closed
    reconnect_in_s: float = None               # seconds to the next attempt (0 while one runs)
    tx_packets: int = 0                        # S11 A2: packets sent since the start (cumulative)
    source: str = None                         # S11 A2: address:port the last vehicle packet came from
    method: str = None                         # S17: how the robot is reached: 'udp_client' | 'udp_listen' | 'tcp_client'
                                               # | 'tcp_listen' | 'serial'; None: transport 'auto' has not found it yet
    others_heard: int = 0                      # S17: other robots heard on this port in the last seconds (dropped)
    refusal: str = None                        # S17: 'several' | 'several_same': no driving, ARM is blocked


# --- hints (Ukrainian, shown to the operator) ----------------------------------------------------
HINTS = {
    # {why}: robot.reasons, the same sentences as the search of type Auto
    'udp_no_heartbeat': 'Робот мовчить {s:.0f} с на {addr} (UDP). {why} Через Tailscale: tailscale ping {host}.',
    'udp_listen_silent': 'Жодного пакета на UDP-порту {addr} за {s:.0f} с: робот має надсилати на IP цього '
                         "комп'ютера і цей порт; перевірте брандмауер Windows. {why}",
    'tcp_no_heartbeat': "TCP {addr} з'єднано, але немає HEARTBEAT {s:.0f} с. {why}",
    'tcp_refused': "TCP {addr}: з'єднання відхилено: порт {port} закритий: перевірте порт і чи запущено робота / SITL. "
                   'Повтор кожні до {backoff:.0f} с.',
    'tcp_timeout': "TCP {addr}: немає відповіді за {timeout:.0f} с: перевірте IP, мережу, брандмауер; через "
                   'Tailscale: tailscale ping {host}.',
    'tcp_reset': "TCP {addr}: з'єднання розірвано віддаленою стороною; перепідключення.",
    'tcp_stale': "TCP {addr}: {error} на відкритому з'єднанні: закриваю його (старі команди в ньому відкидаються) "
                 "і перепідключаюсь. Якщо так повторюється — сервер робота «завис»: див. docs/robot_params.md, "
                 "«Зв'язок не повертається».",
    'tcp_listen_silent': 'Робот ще не під’єднався до TCP-порту {addr} на цьому ПК ({s:.0f} с): він має сам дзвонити на IP '
                         'цього комп’ютера і цей порт; перевірте IP робота, порт і брандмауер Windows. {why}',
    'resolve_failed': "Не вдається знайти адресу '{host}': перевірте ім'я або IP (для імені Tailscale — що "
                      'Tailscale запущено).',
    'socket_error': 'Помилка сокета для {addr}: {error}.',
    'only_other_sources': 'Чути лише {who} ({ids}), але не робота: перевірте, що автопілот увімкнено і '
                          'під\'єднано до цього каналу.',
    'heartbeat_lost': 'Від робота {s:.1f} с не надходить жодного повідомлення. Перевірте живлення робота і мережу.',
    # S17: the robot is the device behind the typed address
    'checking': 'Робота чути, перевіряю, чи він за цією адресою один ({s:.0f} с). На поганому зв’язку це триває довше, '
                'зазвичай до 20 с.',
    'no_address': 'Не вказано IP робота: програма сама нікого не вибирає. На цьому порту чути роботів: {n}. Впишіть IP '
                  'свого робота або виберіть його у «Показати роботів».',
    'several_same': 'За цією адресою кілька роботів з однаковим номером: програма не може їх розрізнити.',
    'several': 'За цією адресою кілька роботів (номери {ids}): виберіть свого у «Показати роботів».',
    'not_found': 'Робота не знайдено. {text}',         # robot.reasons
    # S9.1 serial: the port name is not secret (shown as is)
    # S9.6: udp_listen bind errors in words (robot.autodetect texts); the backoff retries as for any open error
    'listen_not_local': '{proto}: {text}.',
    'listen_busy': '{proto}: {text}; закрийте її або виберіть інший порт.',
    'serial_open': 'Порт {device} не відкривається ({error}): перевірте, що кабель USB / радіомодем під’єднано, порт '
                   'правильний (pixi run mav_probe serial — список портів) і його не тримає інша програма '
                   '(Mission Planner, QGroundControl). Повтор кожні до {backoff:.0f} с.',
    'serial_lost': 'Порт {device} зник ({error}): кабель або радіомодем від’єднано; підключусь, щойно порт '
                   'повернеться.',
    'serial_no_baud': 'Для порту {device} не задано швидкість (бод): pixi run mav_probe serial {device} визначить її, '
                      'або вкажіть явно: serial {device} 57600.',
    'serial_no_pyserial': 'pyserial не встановлено ({error}): pixi run robot_deps.',
    'serial_no_heartbeat': 'Порт {device} відкрито ({baud} бод), але немає HEARTBEAT {s:.0f} с: можливо, не та '
                           'швидкість, на цьому порту не MAVLink або автопілот ще завантажується.',
}


# S17: why ARM is refused while LinkStatus.refusal is set (a second robot showed up behind the address later)
REFUSALS = {'several_same': HINTS['several_same'].rstrip('.'),
            'several': 'За цією адресою кілька роботів: виберіть свого у «Показати роботів»'}
# the link gave up (its thread ended): the user must act. 'not_found' only together with the state DISCONNECTED: the
# search tells it after NOT_FOUND_S and goes on
FATAL_HINTS = ('listen_busy', 'several', 'several_same', 'not_found')


def open_serial_port(device, baud):
    """S9.1: a pyserial port (module level: the tests replace it with a port bridged to fake_robot)."""
    import serial
    return serial.Serial(device, baud, timeout=SERIAL_READ_TIMEOUT_S, write_timeout=SERIAL_WRITE_TIMEOUT_S)


class _Serial:
    """S9.1: a serial port. The link thread selects on `sock`, the read end of a socketpair a reader thread fills
    with what the port gives; the port failing (unplugged) closes the pair: receive() raises _Closed."""
    closed_code = 'serial_lost'

    def __init__(self, settings):
        self.device = settings.device
        if not settings.baud:
            raise _OpenError('serial_no_baud', device=self.device)
        try:
            import serial
        except ImportError as exc:
            raise _OpenError('serial_no_pyserial', error=exc) from None
        try:
            self.port = open_serial_port(self.device, settings.baud)
        except (serial.SerialException, OSError, ValueError) as exc:
            raise _OpenError('serial_open', device=self.device, error=exc) from None
        self.sock, self._feed = socket.socketpair()
        self.sock.setblocking(False)
        self.listen = False
        self.last_from = None
        self.rx_packets = 0
        self.blocked = 0
        self.error = None
        self._stop = threading.Event()
        self._reader = threading.Thread(target=self._read, name='mavlink-serial', daemon=True)
        self._reader.start()

    def _read(self):
        while not self._stop.is_set():
            try:
                data = self.port.read(1)                  # waits up to SERIAL_READ_TIMEOUT_S for a byte
                waiting = getattr(self.port, 'in_waiting', 0) if data else 0
                if waiting:
                    data += self.port.read(waiting)
            except (OSError, ValueError, TypeError, AttributeError) as exc:   # SerialException is an OSError
                if not self._stop.is_set():
                    self.error = str(exc) or type(exc).__name__
                break
            if data:
                try:
                    self._feed.sendall(data)
                except OSError:                           # the link closed the pair
                    break
        try:
            self._feed.close()                            # EOF on sock: the link thread sees the port gone
        except OSError as exc:
            log.debug('serial feed close: %s', exc)

    def receive(self):
        chunks = []
        while True:
            try:
                data = self.sock.recv(65535)
            except (BlockingIOError, InterruptedError):
                return chunks
            except OSError as exc:
                raise _Closed(self.error or exc) from None
            if not data:
                if chunks:
                    return chunks + [None]
                raise _Closed(self.error or 'порт закрито')
            self.rx_packets += 1
            chunks.append(data)

    def send(self, data, droppable=False):
        """A droppable message (sticks: only the newest matters) is dropped while the port's output is backed up."""
        if droppable and getattr(self.port, 'out_waiting', 0) > SERIAL_OUTBOX_MAX:
            self.blocked += 1
            return False
        self.port.write(data)                             # SerialException / SerialTimeoutException are OSError
        return True

    def flush(self):
        return False

    def close(self, abort=False):
        self._stop.set()
        try:
            self.port.close()
        except (OSError, ValueError, AttributeError) as exc:
            log.debug('serial close: %s', exc)
        self._reader.join(1.0)
        self.sock.close()


# --- the link --------------------------------------------------------------------------------------
class MavLink:
    def __init__(self, settings=None):
        self.settings = self.typed = (settings or LinkSettings()).validate()     # typed: as given; settings: Auto
                                                                                 # changes to the method it found
        if self.settings.transport != 'serial':      # S9.1: a COM port and its baud are not secret
            privacy.register_link(self.settings)     # S6.10.2: never shown in full
        self.heartbeat_enabled = True         # tests turn our HEARTBEAT off (a GCS-lost check on the robot)
        self.udp_replacement_allowed = None   # optional nonblocking veto (software ARM / pending commands)
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._ack_cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._thread = None
        self._listeners = {name: [] for name in EVENTS}
        self._errors = _RateLimitedLog()
        self._tx = mavlink.MAVLink(None, srcSystem=self.settings.gcs_sysid, srcComponent=self.settings.gcs_compid)
        self._transport = None
        self._events = []                     # queued under the lock, delivered after it is released
        now = time.perf_counter()
        self._state = LinkState.DISCONNECTED
        self._state_since = now
        self._connected_at = None             # transport up since (perf_counter)
        self._connects = 0
        self._hint = (None, None)
        self._causes_told = set()          # codes of robot.reasons already told with this hint
        self._sources = {}                    # (sysid, compid) -> SourceStats
        self._vehicles = {}                   # (sysid, compid) -> Identity
        self._target = None                   # Identity
        self._last_hb = None                  # (time, msg) of the target
        self._hb_intervals = collections.deque()   # (time, interval) of the target
        self._hb_interval_max = None
        self._loss_events = collections.deque()    # (time, gap) per target packet
        self._bad_data = 0
        self._bad_data_ids = {}
        self._bad_data_last = (None, None)     # (reason, source)
        self._bad_data_header = None           # S6.8.6: FrameHeader.text()
        self.method = self.settings.method     # S17: how the link works (see LinkSettings.method)
        self._auto = self.method == 'auto'
        self._check = None                     # RobotCheck: which sender is the robot (None on a serial port)
        self._chosen = None                    # (sysid, compid) the check (or a verified replacement) allows as target
        self._refusal = None
        self._others_told = False
        self._search = None                    # S17: RobotSearch while the robot is looked for
        self._firewall = None                  # robot.firewall.Look, once the robot has been silent
        self._server = None                    # S17 B: our listening TCP port, as long as the link lives
        self._dials = []                       # connections of the robot's address waiting beside the one in use
        self._foreign_hb = set()               # (sysid, compid) of bad HEARTBEATs journaled once
        self._foreign_control = set()          # S6.9.3: (sysid, compid, kind) of another program's commands, once
        self._foreign_seen = {}                # S6.10.6: (sysid, compid, kind) -> perf_counter it was last seen
        self._bad_data_event = None            # perf_counter of the last 'bad_data' event
        self._last_target_rx = None           # S6.4: time of the last target message
        self._rx_gaps = collections.deque()   # (time, gap) between target messages
        self._acks = collections.deque(maxlen=256)  # (time, COMMAND_ACK)
        self._timesync_pending = {}           # ts1 -> send time
        self._rtt = collections.deque()       # (time, rtt_s, source)
        self._rtt_sources = set()
        self._traffic = {'msgs': collections.deque(), 'rx': collections.deque(), 'tx': collections.deque()}
        self._tx_packets = 0                  # S11 A2: cumulative, unlike the sliding _traffic window
        self._hb_this_connection = False      # a target HEARTBEAT arrived on the current socket
        self._lost_since_hb = False           # S7 C1: LOST came after the last HEARTBEAT (its gap is an outage)
        self._reconnecting = False
        self._reconnect_attempts = 0
        self._next_retry_at = None
        self._send_errors = 0
        self._blocked_closed = 0              # send_blocked of TCP sockets already closed
        self._received_since_connect = False
        self._held = 0                        # S6.9.2: stick commands not sent while control_hold()
        self._target_rx_on_socket = None      # S6.9.2: last vehicle message on the current socket

    # -- lifecycle --------------------------------------------------------------------------------
    def start(self):
        if self._thread is not None:
            raise RuntimeError('MavLink already started')
        self._thread = threading.Thread(target=self._run, name='mavlink-link', daemon=True)
        self._thread.start()
        return self

    def close(self, timeout=1.0):
        """Stop the link thread (within `timeout`) and close the socket; state DISCONNECTED."""
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning('MAVLink link thread did not stop within %.1f s (address lookup?)', timeout)
        with self._lock:
            self._close_transport()
            self._set_state(LinkState.DISCONNECTED, time.perf_counter())
        self._close_dials()
        self._deliver()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.close()

    def subscribe(self, event, fn):
        """Call fn on `event` (see the module docstring) from the link thread; returns an unsubscribe."""
        if event not in self._listeners:
            raise ValueError('unknown event {!r}, expected one of {}'.format(event, EVENTS))
        with self._lock:
            self._listeners[event] = self._listeners[event] + [fn]

        def unsubscribe():
            with self._lock:
                self._listeners[event] = [f for f in self._listeners[event] if f is not fn]
        return unsubscribe

    @property
    def is_udp(self):
        return self.method in ('udp_client', 'udp_listen')

    @property
    def is_tcp(self):
        return self.method in ('tcp_client', 'tcp_listen')

    @property
    def choosing(self):
        """S17: it is not known yet which sender is the robot behind the address (or it was refused)."""
        return self._chosen is None and self._target is None and self.method != 'serial'

    # -- sending ----------------------------------------------------------------------------------
    def send(self, msg, hold=False, force=False, expected_target=None):
        """Send a MAVLink message; never raises: False when it could not be sent (counted, logged). S6.9.2: with
        hold (teleop's stick commands) a droppable message (MANUAL_CONTROL / RC override) is not sent on TCP while
        control_hold() (it would only wait in the TCP buffers); force (a neutral: the hold starting, close()) is
        never dropped by a full TCP socket either, it waits in the outbox like a command."""
        droppable = msg.get_type() in DROPPABLE and not force
        if self._check is not None and self.choosing and msg.get_type() not in ('HEARTBEAT', 'TIMESYNC'):
            return False                                 # S17: no command before it is known who the robot is
        if droppable and hold and self.control_hold():
            with self._lock:
                self._held += 1
            return False
        try:
            with self._send_lock:
                if expected_target is not None and self._target is not expected_target:
                    return False                     # prepared for a different robot before LOST
                data = msg.pack(self._tx)
                self._tx.seq = (self._tx.seq + 1) % 256
                transport = self._transport
                if transport is None:
                    return False
                if self.is_udp:
                    sent = transport.send(data, heartbeat=msg.get_type() == 'HEARTBEAT')
                    if (sent and msg.get_type() == 'COMMAND_LONG'
                            and msg.command == mavlink.MAV_CMD_COMPONENT_ARM_DISARM and msg.param1 >= 0.5):
                        transport.arm_unconfirmed = True
                else:
                    sent = transport.send(data, droppable=droppable)
            if sent:
                with self._lock:
                    self._count_traffic('tx', len(data), time.perf_counter())
            return sent
        except OSError as exc:
            self._send_error('send failed: %s', exc)
        except (mavlink.MAVError, struct.error, ValueError, TypeError, AttributeError) as exc:  # malformed
            self._send_error('cannot pack %s: %s', getattr(msg, 'get_type', lambda: '?')(), exc)
        return False

    def control_hold(self):
        """S6.9.2: True on TCP while nothing came from the vehicle for tcp_hold_silence_s (also on a new socket that
        has not delivered a message yet): stick commands sent now would wait in the TCP buffers and reach the
        robot late, as a burst. Never on UDP (a lost datagram is simply gone)."""
        s = self.settings
        if not self.is_tcp or not s.tcp_hold_silence_s:
            return False
        with self._lock:
            last = self._last_target_rx
            if last is None or self._transport is None:
                return False                      # never heard (nothing is driven yet) / no socket (send fails)
            gaps = sorted(g for _t, g in self._rx_gaps)
        # a robot that sends only HEARTBEAT (1 Hz) is silent 1 s between messages: never shorter than twice the
        # usual gap (the median: one long outage does not move it)
        usual = gaps[len(gaps) // 2] if gaps else 0.0
        return time.perf_counter() - last > max(s.tcp_hold_silence_s, HOLD_GAP_FACTOR * usual)

    def _send_error(self, text, *args):
        with self._lock:
            self._send_errors += 1
        self._errors('send', text, *args)

    def target_ids(self):
        """(sysid, compid) of the target, else (target_sysid or 1, 1)."""
        with self._lock:
            if self._target is not None:
                return self._target.sysid, self._target.compid
        return self.settings.target_sysid or 1, 1

    def command(self, cmd, *params, timeout=None, attempts=None, target=None):
        """COMMAND_LONG with COMMAND_ACK matching; resent (confirmation + 1) when no ACK comes.

        Returns the COMMAND_ACK (any result); raises CommandTimeout after the last attempt. A
        MAV_RESULT_IN_PROGRESS ACK extends the wait for the final one. S17: while the link still finds out who
        the robot is, the command waits, as long as its attempts would take.
        """
        timeout = self.settings.command_timeout_s if timeout is None else timeout
        attempts = self.settings.command_attempts if attempts is None else attempts
        if not self.wait_chosen(timeout * attempts):
            raise CommandTimeout('command {} not sent: no robot chosen'.format(cmd))
        sysid, compid = target or self.target_ids()
        vehicle = self._target if self.is_udp else None
        values = list(params) + [0] * (7 - len(params))
        for attempt in range(attempts):
            t0 = time.perf_counter()
            msg = mavlink.MAVLink_command_long_message(sysid, compid, cmd, attempt, *values)
            if vehicle is None:
                self.send(msg)
            else:
                self.send(msg, expected_target=vehicle)
            ack = self._wait_ack(cmd, sysid, t0, timeout)
            if ack is not None:
                if attempt == 0:          # a later attempt's ACK may answer an earlier send: no RTT from it
                    self._add_rtt(time.perf_counter(), time.perf_counter() - t0, 'COMMAND_ACK')
                return ack
        raise CommandTimeout('no COMMAND_ACK for command {} after {} attempt(s) of {} s'.format(
            cmd, attempts, timeout))

    def wait_chosen(self, timeout):
        """S17: wait until it is known who the robot is; False when it is not in time (or was refused)."""
        deadline = time.perf_counter() + timeout
        with self._ack_cond:
            while self.choosing:
                left = deadline - time.perf_counter()
                if left <= 0 or self._stop.is_set() or self._refusal is not None:
                    return False
                self._ack_cond.wait(min(left, 0.1))
        return True

    def _wait_ack(self, cmd, sysid, t0, timeout):
        deadline = t0 + timeout
        with self._ack_cond:
            while True:
                final = None
                for t, ack in self._acks:
                    if t >= t0 and ack.command == cmd and ack.get_srcSystem() == sysid:
                        if ack.result == mavlink.MAV_RESULT_IN_PROGRESS:
                            deadline = max(deadline, t + timeout)
                        else:
                            final = ack
                if final is not None:
                    return final
                left = deadline - time.perf_counter()
                if left <= 0 or self._stop.is_set():
                    return None
                self._ack_cond.wait(min(left, 0.1))

    # -- status -----------------------------------------------------------------------------------
    @property
    def state(self):
        with self._lock:
            return self._state

    def foreign_controllers(self, within_s=None):
        """S6.9.3 / S6.10.6: ((sysid, compid, kind), ...) of other programs seen sending control commands; within_s:
        only those seen in the last within_s seconds (a program closed since then no longer counts)."""
        now = time.perf_counter()
        with self._lock:
            return tuple(sorted(k for k, t in self._foreign_seen.items() if within_s is None or now - t <= within_s))

    def status(self):
        """A LinkStatus snapshot."""
        now = time.perf_counter()
        window = self.settings.stats_window_s
        with self._lock:
            target = self._target
            stats = self._sources.get((target.sysid, target.compid)) if target else None
            last_hb = self._last_hb[1] if self._last_hb else None
            recent_gaps = [g for t, g in self._loss_events if t >= now - window]
            # a late (reordered) packet counts -1: its skip may be older than the window, so the sum
            # can be <= 0 (no loss in the window), never a share below 0
            lost_w = max(0, sum(recent_gaps))
            loss_window = lost_w / (len(recent_gaps) + lost_w) if recent_gaps else None
            intervals = [i for t, i in self._hb_intervals if t >= now - window]
            rtt_source = 'TIMESYNC' if 'TIMESYNC' in self._rtt_sources else (
                'COMMAND_ACK' if 'COMMAND_ACK' in self._rtt_sources else None)
            lost = self._state == LinkState.LOST
            recent = [r for t, r, s in self._rtt if s == rtt_source and t >= now - window and not lost]
            silence = now - self._last_target_rx if self._last_target_rx is not None else None
            gaps = [g for t, g in self._rx_gaps if t >= now - window] + ([silence] if silence is not None else [])
            ordered = sorted(recent)
            rtt_p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))] if ordered else None
            rates = {kind: sum(n for t, n in dq if t >= now - RATE_WINDOW_S) / RATE_WINDOW_S
                     for kind, dq in self._traffic.items()}
            reconnect_in = None
            if self._reconnecting:
                reconnect_in = max(0.0, self._next_retry_at - now) if self._next_retry_at else 0.0
            others = tuple(
                OtherSource(key[0], key[1], s.describe(), s.mav_type, s.received, s.lost,
                            now - s.last_seen if s.last_seen else None, dict(s.msg_types))
                for key, s in sorted(self._sources.items())
                if not (target and key == (target.sysid, target.compid)))
            profile = target.profile if target else None
            return LinkStatus(
                state=self._state, state_age_s=now - self._state_since, transport=self.typed.transport,
                address=self.typed.address, target=target, vehicles=tuple(self._vehicles.values()),
                armed=profiles.is_armed(last_hb.base_mode) if last_hb else None,
                custom_mode=last_hb.custom_mode if last_hb else None,
                mode_name=profile.mode_name(last_hb.custom_mode) if last_hb else None,
                vehicle_state_age_s=now - self._last_hb[0] if self._last_hb else None,
                # stale unless CONNECTED / DEGRADED, and also while no socket delivers HEARTBEATs
                vehicle_state_stale=vehicle_state_stale(
                    self._state, now - self._last_hb[0] if self._last_hb else None, self.settings,
                    hb_on_socket=self._transport is not None and self._hb_this_connection),
                heartbeat_age_s=now - self._last_hb[0] if self._last_hb else None,
                hb_interval_max_window_s=max(intervals) if intervals else None,
                hb_interval_max_s=self._hb_interval_max,
                loss_window=loss_window, loss_total=stats.loss if stats else None,
                received=stats.received if stats else 0, lost=stats.lost if stats else 0,
                bad_data=self._bad_data, bad_data_ids=dict(self._bad_data_ids),
                bad_data_reason=self._bad_data_last[0], bad_data_source=self._bad_data_last[1],
                bad_data_header=self._bad_data_header,
                rx_msgs_per_s=rates['msgs'], rx_bytes_per_s=rates['rx'], tx_bytes_per_s=rates['tx'],
                rtt_source=rtt_source, rtt_last_s=recent[-1] if recent else None,
                rtt_median_s=statistics.median(recent) if recent else None,
                rtt_max_s=max(recent) if recent else None, rtt_p95_s=rtt_p95,
                rx_silence_s=silence, rx_gap_max_window_s=max(gaps) if gaps else None,
                rx_window_packets=len(recent_gaps) + lost_w,
                other_sources=others, hint_code=self._hint[0], hint=self._hint[1],
                send_errors=self._send_errors,
                send_blocked=getattr(self._transport, 'blocked', 0) + self._blocked_closed,
                control_held=self._held,
                connects=self._connects, reconnecting=self._reconnecting,
                reconnect_attempts=self._reconnect_attempts, reconnect_in_s=reconnect_in,
                tx_packets=self._tx_packets, source=self._source_text(), method=None if self.method == 'auto' else self.method,
                others_heard=self._others(now), refusal=self._refusal)

    def _others(self, now):
        """Other robots heard on our port (dropped, never written to)."""
        if self._search is not None:
            return self._search.strangers(now)
        if self._server is not None:
            return self._server.others(now)
        return self._check.strangers(now) if self._check is not None else 0

    # -- the link thread --------------------------------------------------------------------------
    def _run(self):
        try:
            self._connect_and_serve()
        finally:                                       # also on an error: every port is free again
            with self._lock:
                self._close_transport()
                self._set_state(LinkState.DISCONNECTED, time.perf_counter())
            self._close_dials()
            self._deliver()

    def _connect_and_serve(self):
        backoff = self.settings.reconnect_min_s
        adopted = None                                 # S12 R2: a side TCP connection that won
        while not self._stop.is_set():
            self._tick()                               # CONNECTING, or the HEARTBEAT age once heard
            with self._lock:
                if self._reconnecting:
                    self._reconnect_attempts += 1
                    self._next_retry_at = None
            try:
                transport, adopted = (adopted, None) if adopted is not None else (self._open(), None)
            except _OpenError as exc:
                if exc.code == 'stopped':
                    break
                if not exc.code.startswith('several'):     # the refusal has named the robots already
                    self._set_hint_from(exc.code, exc.fmt, backoff)
                self._errors(exc.code, 'cannot open %s %s: %s', self.settings.transport, self.settings.address,
                             exc.fmt.get('error') or exc.fmt.get('text') or exc.code)
                with self._lock:
                    if self._reconnecting:
                        self._events.append(('reconnect', (self._reconnect_attempts,
                                                           str(exc.fmt.get('error', exc.code)))))
                self._deliver()
                if exc.code in FATAL_HINTS and self.method != 'serial':
                    break
                if self._wait(backoff):
                    break
                backoff = min(backoff * 2, self.settings.reconnect_max_s)
                continue
            with self._lock:
                if self._target is None:                     # a reconnect of a chosen robot keeps the choice
                    self._check = getattr(transport, 'check', None) or self._new_check(transport, time.perf_counter())
                self._transport = transport
                self._connected_at = time.perf_counter()
                self._connects += 1
                self._reconnecting, self._reconnect_attempts, self._next_retry_at = False, 0, None
                for stats in self._sources.values():        # a new stream: sequence numbers restart
                    stats.last_seq = None
                    stats.received = 0                       # S11 A3: outage window must not count as loss
                    stats.lost = 0
                self._loss_events.clear()                    # S11 A3: restart loss window after reconnect
                self._rx_gaps.clear()
                self._rtt.clear()
                self._rtt_sources.clear()
                self._target_rx_on_socket = None
                self._last_target_rx = None
                # a fresh HEARTBEAT is awaited; the outage is not a heartbeat interval
                self._hb_this_connection = False
                self._update_state(self._connected_at)
            self._deliver()
            failure = self._serve(transport)
            if failure is not None and failure[0] in FATAL_HINTS:     # S17: several robots behind the address: refused
                break
            stale = failure is not None and failure[0] in ('tcp_stale', 'tcp_side')
            with self._lock:
                self._close_transport(abort=stale)       # S6.9.2: stale -> RST, the old commands are dropped
            if self._stop.is_set() or failure is None:
                break
            if failure[0] == 'tcp_side':                 # S12 R2: a new connection took over: no backoff, no hint
                adopted = self._taken(failure[1])
                self._errors('tcp_side', '%s %s: a new connection took over a silent one', self.settings.transport,
                             self.settings.address)
                continue
            # the socket closed or failed: reopen the same transport after the backoff
            code, reason = failure
            self._errors(code, '%s %s closed: %s', self.settings.transport, self.settings.address, reason)
            with self._lock:
                self._reconnecting, self._reconnect_attempts = True, 0
                heard = self._received_since_connect
                if heard:                            # a server that accepts but never speaks: backoff doubles
                    backoff = self.settings.reconnect_min_s
            self._tick()                               # DEGRADED at once once heard, else CONNECTING
            self._set_hint_from(code, {'error': reason}, backoff)
            if self.method == 'tcp_listen':
                adopted = self._redial()                 # S17 B: the robot dials again
                if adopted is None:
                    break
                adopted = self._taken(adopted)
                continue
            if heard and self._side_connect_on():
                # S12 R2: no blocking connect with its own SYN backoff: a fresh try every SIDE_EVERY_S
                adopted = self._side_reconnect()
                if adopted is None:
                    break
                adopted = _TcpStream(adopted.sock, adopted.chunks)
                continue
            if self._wait(backoff):
                break
            backoff = min(backoff * 2, self.settings.reconnect_max_s)

    def _tick(self):
        """Move the state by the HEARTBEAT age while there is no socket to serve."""
        with self._lock:
            self._update_state(time.perf_counter())
        self._deliver()

    def _wait(self, seconds):
        """The reconnect backoff, ticking the state; True when stopped."""
        end = time.perf_counter() + seconds
        with self._lock:
            if self._reconnecting:
                self._next_retry_at = end
        while True:
            left = end - time.perf_counter()
            if left <= 0:
                return False
            if self._stop.wait(min(left, 0.1)):
                return True
            self._tick()

    def _open(self):
        if self.method == 'serial':
            return _Serial(self.settings)
        if self.method in ('auto', 'tcp_listen'):
            return self._find()
        settings = self._with_ip()
        return _TcpClient(settings, self._stop, tick=self._tick) if self.method == 'tcp_client' else _Udp(settings)

    def _with_ip(self):
        """The settings for a socket. S17: a name is looked up aside: a slow name server holds neither the state nor a
        stop."""
        s = self.settings
        if not s.host or is_ip(s.host):
            return s
        found = {}
        threading.Thread(target=look_up, args=(s.host, found), name='mavlink-link-name', daemon=True).start()
        while not found:
            if self._stop.wait(TICK_S / 5):
                raise _OpenError('stopped')
            self._tick()
        if 'error' in found:
            raise _OpenError('resolve_failed', error=found['error'])
        return dataclasses.replace(s, host=found['ip'], local_port=s.local_port)

    def _find(self):
        """S17: look for the robot behind the address (robot.search); the transport it was found on, open."""
        auto = self.method == 'auto'
        search = self._search = RobotSearch(self.settings, self.settings.search_methods, pack=self._pack,
                                            first=self.settings.first_method)
        try:
            while not self._stop.is_set():
                search.step(TICK_S)
                now = time.perf_counter()
                self._tick()
                for code, fmt, _when in () if auto else search.failures.values():
                    if code == 'listen_busy' and not search.naming or code == 'listen_not_local':
                        raise _OpenError(code, **dict(fmt, text=search.busy_text(fmt) if 'port' in fmt else fmt['text']))
                if search.refusal is not None:
                    with self._lock:
                        self._refuse(search.refusal)
                    raise _OpenError(search.refusal.kind)
                if search.found is not None:
                    return self._use(search.found)
                if auto:
                    self._not_found_yet(now, search)
                else:
                    self._waiting_hint(now, search)
            raise _OpenError('stopped')
        finally:
            with self._lock:
                self._search = None
            search.close()

    def _use(self, found):
        """The search found the robot: from now on the link has this method only, until it is closed."""
        found.transport.check = found.check
        with self._lock:
            if self.method == 'auto':
                self.settings = self.settings.for_method(found.method)
                self.method = found.method
            self._server, self._dials = found.server, found.waiting
        return found.transport

    def _not_found_yet(self, now, search):
        """S17 C: Auto: after NOT_FOUND_S the user is told why, the search goes on. A robot that was never reached: until
        GIVE_UP_S; one that worked before may just be switched off: until the user disconnects."""
        waited = now - search.opened
        if waited < NOT_FOUND_S or self._still_checking(now, search, waited):
            return
        why = reasons.reasons(search.evidence(now))
        text = reasons.text(why)
        with self._lock:
            self._set_hint('not_found', HINTS['not_found'].format(text=text), why)
        if waited > GIVE_UP_S and not self.settings.first_method:
            raise _OpenError('not_found', text=text)

    def _still_checking(self, now, check, waited):
        """The robot answers, it is only not sure yet that it is one: that is said, and nobody calls it missing. check: a
        RobotCheck or a RobotSearch."""
        if not check.checking(now):
            return False
        with self._lock:
            self._set_hint('checking', HINTS['checking'].format(s=waited))
        return True

    def _waiting_hint(self, now, search):
        s = self.settings
        waited = now - search.opened
        if waited < s.no_heartbeat_hint_s or self._still_checking(now, search, waited):
            return
        with self._lock:
            if not s.host:
                self._set_hint('no_address', HINTS['no_address'].format(n=search.strangers(now)))
            else:
                why = [r for r in reasons.reasons(search.evidence(now)) if r.certain]
                self._set_hint('tcp_listen_silent', HINTS['tcp_listen_silent'].format(
                    addr=s.local_port, s=waited, why=reasons.text(why)).rstrip(), why)

    def _pack(self, msg):
        with self._send_lock:
            data = msg.pack(self._tx)
            self._tx.seq = (self._tx.seq + 1) % 256
        return data

    def _close_dials(self):
        dials, self._dials = self._dials, []
        for probe in dials:
            probe.close()
        server, self._server = self._server, None
        if server is not None:
            server.close()

    def _taken(self, side):
        """The connection that takes over, ready for the link: a side connection we opened, or one the robot dialled."""
        if self.method != 'tcp_listen':
            return _TcpStream(side.sock, side.chunks)
        with self._lock:
            side.check.look_again(time.perf_counter())
            self._check = side.check
        return side.take(self._chosen)

    def _serve_dials(self, ready, now, silent):
        """S17 B: the connections the robot dialled while one is in use. The one that brought a HEARTBEAT of our robot takes
        over when the old one is silent (or closed); a second live one never does. Two robots behind one address: ARM is
        refused, control goes on."""
        if self._server.sock in ready:
            before = len(self._dials)
            accept_probes(self._server, self._dials, self.settings, now)
            if len(self._dials) > before:
                with self._lock:
                    self._check.look_again(now)          # its clock tells our robot from another one
        serve_probes(self._dials, ready, now, self._pack)
        for probe in list(self._dials):
            probe.check.verdict(now)                     # once it is decided it is hardly asked any more
            beat = probe.beats.get(self._chosen)
            if beat is None:
                if probe.beats and now - min(b[0] for b in probe.beats.values()) > SIDE_LIFE_S:
                    self._dials.remove(probe)            # another robot number: it can never take over
                    probe.close()
                continue
            with self._lock:
                heard = self._target_rx_on_socket
            both = heard is not None and heard > beat[0] + TAKE_OVER_S and beat[2] >= 2
            same = same_autopilot(self._check, probe.check, self._chosen)
            if both and (same is False or same is None and beat[2] >= BOTH_LIVE):
                with self._lock:
                    if self._refusal is None:
                        self._refuse(Verdict('several_same', vehicles=((self._chosen, beat[3]),)))
                if same is False:
                    self._dials.remove(probe)
                    probe.close()
                continue
            alive = heard is None or beat[1] > heard     # it spoke after the old one fell silent: no outage of both
            if silent and alive and (self._refusal is None or same):
                self._dials.remove(probe)
                return probe
        return None

    def _redial(self):
        """S17 B: the connection is gone; wait until the robot's new one brings its HEARTBEAT. None when stopped."""
        while not self._stop.is_set():
            self._tick()
            try:
                ready = select.select([self._server.sock] + [p.sock for p in self._dials], [], [], TICK_S)[0]
            except (OSError, ValueError) as exc:
                self._errors('select', 'select failed: %s', exc)
                self._stop.wait(TICK_S)
                ready = [self._server.sock] + [p.sock for p in self._dials]
            won = self._serve_dials(ready, time.perf_counter(), silent=True)
            if won is not None:
                return won
        return None

    def _close_transport(self, abort=False):
        if self._transport is not None:
            self._blocked_closed += getattr(self._transport, 'blocked', 0)
            try:
                if abort:
                    self._transport.close(abort=True)
                else:
                    self._transport.close()
            except OSError as exc:
                self._errors('close', 'close failed: %s', exc)
            self._transport = None

    def _serve(self, transport):
        """Receive and run the timers until stopped (None) or the socket fails: (hint code, reason)."""
        parser = getattr(transport, 'parser', None)     # S17: found by the search: go on with its parser
        if parser is None and self.is_udp:
            parser = UdpParsers()
        elif parser is None:
            parser = mavlink.MAVLink(None)
            parser.robust_parsing = True
        with self._lock:
            self._received_since_connect = False
        pending = getattr(transport, 'pending', None)
        if pending:                                   # S12 R2: what the side connection brought before it won
            transport.pending = []
            self._parse(parser, pending, time.perf_counter())
        for when, msg in getattr(transport, 'messages', ()):
            self._replay(msg, when)
        sides = []                                    # S12 R2: side TCP connections (never send)
        try:
            return self._serve_loop(transport, parser, sides)
        finally:
            for side in sides:
                side.close()

    def _replay(self, msg, when):
        """S17: the HEARTBEAT this connection was taken for, with the time it came. The packets around it were read before the
        link had the connection: its number says nothing about lost ones."""
        def forget_number():
            stats = self._sources.get((msg.get_srcSystem(), msg.get_srcComponent()))
            if stats is not None:
                stats.last_seq = None
        with self._lock:
            forget_number()
            when = max(when, self._last_target_rx or when)
        self._handle(msg, when)
        with self._lock:
            forget_number()

    def _new_check(self, transport, now):
        """S17: the rule which sender is the robot, for this socket."""
        s = self.settings
        ids = dict(sysid=s.target_sysid, expected=s.expected_sysid)
        if self.method == 'serial':
            return None
        if self.is_tcp:
            return RobotCheck((s.host, s.port), now, stream=True, **ids)
        # a free port was never written from: nobody can have been sending to it
        return RobotCheck(transport.address or ('', 0), now, write=self.method == 'udp_client',
                          listen_s=0.0 if not s.local_port else LISTEN_S, **ids)

    def _choose_robot(self, transport, now):
        """S17: send what the check asks for and take its verdict. True: refused, close the socket."""
        check = self._check
        if check is None:
            return False
        if self.is_udp and transport.unreachable:
            transport.unreachable = False
            check.unreachable(now)
        with self._lock:
            due = check.due(now)
        for kind, number, addr in due:
            msg = (mavlink.MAVLink_timesync_message(0, number) if kind == 'number' else self._our_heartbeat())
            if kind == 'number' or self.heartbeat_enabled:
                self._send_to(msg, addr)
        with self._lock:
            verdict = check.verdict(now)
            if self._chosen is None and verdict is not None:
                if verdict.kind == 'one':
                    self._take(transport, verdict, now)
                else:
                    self._refuse(verdict)
                    return True
            elif verdict is not None and verdict.kind != 'one' and self._refusal is None:
                self._refuse(verdict)                 # found while driving: nothing is cut, ARM is blocked
            robot = check.chosen if self._chosen is not None else None
            if self.is_udp and robot is not None and robot.proven and robot.source != transport.peer:
                transport.choose(robot.source, robot.destination, now)         # its second address changed, proven anew
                privacy.register(*robot.source)
                self._events.append(('choice', ('other_address', self._choice_info(now))))
            if not self._others_told and self._chosen is not None and now - check.opened >= OTHERS_AFTER_S:
                if self._others(now):
                    self._others_told = True
                    self._events.append(('choice', ('others', self._choice_info(now))))
        return False

    def _take(self, transport, verdict, now):
        """The robot is known (lock held): its last HEARTBEAT makes it the target."""
        self._chosen = verdict.key
        if self.is_udp:
            transport.choose(verdict.source, verdict.destination, verdict.heartbeat_at)
            if verdict.proven:
                privacy.register(*verdict.source)
        stats = self._sources.setdefault(verdict.key, SourceStats())
        stats.last_seen = stats.last_seen or verdict.heartbeat_at
        self._last_target_rx = self._target_rx_on_socket = max(verdict.heartbeat_at, stats.last_seen)
        self._received_since_connect = True
        self._on_heartbeat(verdict.heartbeat, verdict.key, stats, verdict.heartbeat_at)
        self._update_state(now)
        self._ack_cond.notify_all()                      # a command may be waiting for the robot
        self._events.append(('choice', ('other_address' if verdict.proven else 'typed_address',
                                        dict(self._choice_info(now), heartbeat=verdict.heartbeat))))

    def _refuse(self, verdict):
        """Several robots behind the address (lock held)."""
        self._refusal = verdict.kind
        for key, msg in verdict.vehicles:
            if msg is not None and key not in self._vehicles:
                self._vehicles[key] = self._identity(msg, key)
        ids = ', '.join('№{}'.format(key[0]) for key, _msg in verdict.vehicles)
        if self._chosen is None:
            self._set_hint(verdict.kind, HINTS[verdict.kind].format(ids=ids))
        self._events.append(('choice', (verdict.kind, self._choice_info(time.perf_counter()))))

    def _choice_info(self, now):
        return {'how': self.method, 'auto': self._auto, 'others': self._others(now), 'vehicles': tuple(self._vehicles.values())}

    @staticmethod
    def _our_heartbeat():
        return mavlink.MAVLink_heartbeat_message(
            mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, mavlink.MAV_STATE_ACTIVE, 3)

    def _send_to(self, msg, addr):
        """The check's own packets: to this address on UDP, down the connection on TCP."""
        if not self.is_udp:
            return self.send(msg)
        try:
            with self._send_lock:
                data = msg.pack(self._tx)
                self._tx.seq = (self._tx.seq + 1) % 256
                if self._transport is None:
                    return False
                self._transport.send_to(data, addr)
            with self._lock:
                self._count_traffic('tx', len(data), time.perf_counter())
            return True
        except OSError as exc:
            self._send_error('send failed: %s', exc)
            return False

    def _serve_loop(self, transport, parser, sides):
        next_hb = time.perf_counter()                 # the first HEARTBEAT at once
        next_sync = next_hb + 0.2
        while not self._stop.is_set():
            now = time.perf_counter()
            wait = max(0.0, min(TICK_S, next_hb - now, next_sync - now))
            connecting = [x.sock for x in sides if not x.connected]
            dials = [self._server.sock] + [x.sock for x in self._dials] if self._server is not None else []
            try:
                ready, writable, failed = select.select(
                    [transport.sock] + [x.sock for x in sides if x.connected] + dials, connecting, connecting, wait)
            except (OSError, ValueError) as exc:
                if self._stop.is_set():
                    return None
                self._errors('select', 'select failed: %s', exc)
                return 'socket_error', str(exc)
            if sides:
                won = self._serve_sides(sides, ready, writable, failed)
                if won is not None:
                    return 'tcp_side', won
            closed = None
            if ready and (self.method != 'tcp_listen' or transport.sock in ready):
                try:
                    chunks = transport.receive()
                except _Closed as exc:
                    chunks, closed = [], str(exc)
                if chunks and chunks[-1] is None:
                    chunks, closed = chunks[:-1], 'closed by peer'
                self._parse(parser, chunks, time.perf_counter())
            with self._send_lock:
                try:
                    transport.flush()
                except OSError as exc:
                    self._send_error('send failed: %s', exc)
            now = time.perf_counter()
            if self._choose_robot(transport, now):
                self._deliver()
                return self._refusal, 'several robots behind the address'
            # UDP: until the robot is chosen only the check writes, and only to the typed address
            if self.heartbeat_enabled and now >= next_hb and (self._chosen is not None or not self.is_udp):
                self.send(self._our_heartbeat())
            if now >= next_hb:
                next_hb += self.settings.heartbeat_interval_s
                if next_hb < now:
                    next_hb = now + self.settings.heartbeat_interval_s
            if now >= next_sync:
                self._send_timesync(now)
                next_sync = now + self.settings.timesync_interval_s
            with self._lock:
                self._update_state(now)
                self._update_hint(now, transport)
            self._deliver()
            if self._server is not None:
                with self._lock:
                    quiet = now - (self._target_rx_on_socket or self._connected_at)
                won = self._serve_dials(ready, now, silent=closed is not None or quiet > TAKE_OVER_S)
                if won is not None:
                    return 'tcp_side', won
            if closed is not None:
                connected = [x for x in sides if x.connected]
                if connected:                          # S12 R2: a one-client server took the new one: use it
                    sides.remove(connected[-1])
                    return 'tcp_side', connected[-1]
                return getattr(transport, 'closed_code', 'tcp_reset'), closed
            if self._side_connect_on() and self._target_rx_on_socket is not None:
                self._keep_sides(sides, now)
            stale = self._stale_s(now)
            if stale is not None:
                return 'tcp_stale', 'немає даних від робота {:.1f} с'.format(stale)
        return None

    def _side_reconnect(self):
        """S12 R2: after the old socket was given up, side connections only (a new one every SIDE_EVERY_S, each
        lives SIDE_LIFE_S without data) until one brings data from the robot; None when stopped."""
        sides = []
        try:
            while not self._stop.is_set():
                now = time.perf_counter()
                for side in [x for x in sides if self._side_expired(x, now)]:
                    sides.remove(side)
                    side.close()
                if not sides or now - sides[-1].started_at >= SIDE_EVERY_S:
                    with self._lock:
                        self._reconnect_attempts += 1
                        attempt = self._reconnect_attempts
                    try:
                        side = _TcpSide(self.settings, now)
                    except _OpenError as exc:
                        self._side_failed(exc, attempt)
                    except OSError as exc:
                        self._errors('tcp_side', 'side connect failed: %s', exc)
                    else:
                        side.attempt = attempt        # a refusal comes ~2 s later: the event names this try
                        sides.append(side)
                self._tick()
                connecting = [x.sock for x in sides if not x.connected]
                reading = [x.sock for x in sides if x.connected]
                if not sides:
                    self._stop.wait(TICK_S)
                    continue
                try:
                    ready, writable, failed = select.select(reading, connecting, connecting, TICK_S)
                except (OSError, ValueError) as exc:
                    self._errors('select', 'select failed: %s', exc)
                    self._stop.wait(TICK_S)
                    continue
                won = self._serve_sides(sides, ready, writable, failed, on_error=self._side_failed)
                if won is not None and (not sides or self._side_stays(won)):
                    return won
            return None
        finally:
            for side in sides:
                side.close()

    def _side_stays(self, won):
        """S17: two tries often connect within some 20 ms of each other; a server for one client then drops the first,
        which has just brought data. Such a one is not taken: the other is about to bring data (else one more
        connection and a second without a HEARTBEAT follow)."""
        end = time.perf_counter() + SIDE_STAYS_S
        try:
            while time.perf_counter() < end:
                if select.select([won.sock], [], [], max(0.0, end - time.perf_counter()))[0]:
                    won.receive()
            return True
        except (_Closed, OSError, ValueError):
            won.close()
            return False

    def _side_expired(self, side, now):
        """A side connected without data for SIDE_LIFE_S is given up; one still connecting gets the whole connect
        timeout (Windows reports a refusal only after ~2 s)."""
        life = SIDE_LIFE_S if side.connected else max(SIDE_LIFE_S, self.settings.tcp_connect_timeout_s)
        return now - side.started_at > life

    def _side_failed(self, exc, attempt=None):
        """A failed try of the side reconnect: the same hint and 'reconnect' event (with that try's number) as a failed
        reopen."""
        self._set_hint_from(exc.code, exc.fmt, SIDE_EVERY_S)
        self._errors(exc.code, 'cannot open %s %s: %s', self.settings.transport, self.settings.address,
                     exc.fmt.get('error') or exc.code)
        with self._lock:
            number = self._reconnect_attempts if attempt is None else attempt
            self._events.append(('reconnect', (number, str(exc.fmt.get('error', exc.code)))))
        self._deliver()

    def _side_connect_on(self):
        return self.method == 'tcp_client' and self.settings.tcp_side_connect_s > 0

    def _keep_sides(self, sides, now):
        """S12 R2: while the vehicle, once heard on this socket, is silent for tcp_side_connect_s, try a new
        connection every SIDE_EVERY_S (each lives SIDE_LIFE_S without data); when it speaks again, close them.
        The old socket itself is still reset after tcp_stale_reconnect_s: commands sent before the hold would
        otherwise arrive late when it comes back."""
        with self._lock:
            heard = self._target_rx_on_socket
        quiet = None if heard is None else now - heard
        if quiet is None or quiet <= self.settings.tcp_side_connect_s:
            while sides:
                sides.pop().close()
            return
        for side in [x for x in sides if self._side_expired(x, now)]:
            sides.remove(side)
            side.close()
        if sides and now - sides[-1].started_at < SIDE_EVERY_S:
            return
        try:
            sides.append(_TcpSide(self.settings, now))
        except (_OpenError, OSError) as exc:
            self._errors('tcp_side', 'side connect failed: %s', getattr(exc, 'fmt', None) or exc)

    def _serve_sides(self, sides, ready, writable, failed, on_error=None):
        """Connect, read and drop side connections; returns the one that brought data, removed from ``sides``."""
        for side in list(sides):
            try:
                if side.sock in writable or side.sock in failed:
                    side.on_connect_ready()
                if side.sock in ready and side.receive():
                    sides.remove(side)
                    return side
            except (_OpenError, _Closed, OSError) as exc:
                sides.remove(side)
                side.close()
                if on_error is not None and isinstance(exc, _OpenError):
                    on_error(exc, getattr(side, 'attempt', None))
                else:
                    self._errors('tcp_side', 'side connection failed: %s', getattr(exc, 'fmt', None) or exc)
        return None

    def _stale_s(self, now):
        """S6.9.2: seconds without a vehicle message on this TCP socket (since it opened, if none yet) once that is
        over tcp_stale_reconnect_s, else None."""
        s = self.settings
        if not self.is_tcp or not s.tcp_stale_reconnect_s:
            return None
        with self._lock:
            since = max(self._connected_at or now, self._target_rx_on_socket or 0.0)
            if self._chosen is None and self._check is not None:      # S17: heard, but not sure yet that it is one
                since = max(since, self._check.vehicle_at or 0.0)
        quiet = now - since
        return quiet if quiet > s.tcp_stale_reconnect_s else None

    def _send_timesync(self, now):
        with self._lock:
            if self._target is None:
                return
            ts1 = time.perf_counter_ns()
            self._timesync_pending[ts1] = now
            for key in [k for k, t in self._timesync_pending.items() if now - t > self.settings.stats_window_s]:
                del self._timesync_pending[key]
        self.send(mavlink.MAVLink_timesync_message(0, ts1))

    def _parse(self, parser, chunks, now):
        check = self._check
        for data in chunks:
            addr = None
            if self.is_udp:
                data, addr = data
                with self._lock:
                    if not check.admits(addr, data, now):
                        continue                          # S17: a stranger, thrown away unread
                self._transport.last_from = addr
            with self._lock:
                self._count_traffic('rx', len(data), now)
            try:
                if self.is_udp:
                    msgs = parser.feed(self._transport.last_from, data, now)
                else:
                    msgs = parser.parse_buffer(data) or []
            except mavlink.MAVError as exc:
                msgs = []
                self._count_bad(str(exc), now)
                self._errors('parse', 'bad MAVLink data: %s', exc)
            for msg in msgs:
                if check is not None:
                    with self._lock:
                        check.feed(msg, addr, now)
                self._handle(msg, now)

    def _source_text(self, packet=False):
        """Where the bytes came from: the UDP sender of the last datagram, else the configured peer."""
        if self.is_udp and not packet:
            addr = getattr(self._transport, 'peer', None)
            if not addr:
                return ''
        else:
            addr = getattr(self._transport, 'last_from', None) or (self.settings.host, self.settings.port)
        return '{}:{}'.format(addr[0], addr[1])

    def _count_bad(self, reason, now, data=b''):
        """S6.7.6: count a BAD_DATA, keep its reason and source; the 'bad_data' event rate-limited (its reason with
        the frame header, S6.8.6). A bad HEARTBEAT from another sysid / compid than the target: 'foreign_heartbeat'
        once per pair (another program on this port, not the autopilot). The link state is not touched."""
        source = self._source_text(packet=True)
        header = frame_header(data)
        header_text = header.text() if header is not None else None
        with self._lock:
            self._bad_data += 1
            self._bad_data_last = (reason, source)
            self._bad_data_header = header_text
            target = self._target
            pair = (header.sysid, header.compid) if header is not None else None
            if (pair is not None and header.msgid == mavlink.MAVLINK_MSG_ID_HEARTBEAT and target is not None
                    and pair != (target.sysid, target.compid) and pair not in self._foreign_hb):
                self._foreign_hb.add(pair)
                self._events.append(('foreign_heartbeat', (pair[0], pair[1], source)))
            # the header of a bad frame may be the corrupted part: only a sender already heard in valid frames
            if (pair is not None and header.msgid in FOREIGN_CONTROL and pair in self._sources
                    and (target is None or pair != (target.sysid, target.compid))):
                self._note_foreign_control(pair, FOREIGN_CONTROL[header.msgid], source)
            event_reason = '{}; кадр: {}'.format(reason, header_text) if header_text else reason
            match = _BAD_MSGID.search(reason or '')
            if match:
                msg_id = int(match.group(1))
                self._bad_data_ids[msg_id] = self._bad_data_ids.get(msg_id, 0) + 1
            if self._bad_data_event is None or now - self._bad_data_event >= BAD_DATA_EVENT_S:
                self._bad_data_event = now
                self._events.append(('bad_data', (self._bad_data, event_reason, source)))
        self._errors('bad_data', 'BAD_DATA from %s: %s', source, event_reason)
        self._deliver()

    def _note_foreign_control(self, pair, kind, source):
        """S6.9.3 (lock held): another program (not us: our own messages never come back) sends control commands
        to the robot; 'foreign_control' (sysid, compid, kind, source) once per source and kind."""
        ours = (self.settings.gcs_sysid, self.settings.gcs_compid)
        if tuple(pair) != ours:
            self._foreign_seen[(pair[0], pair[1], kind)] = time.perf_counter()
        if (pair[0], pair[1], kind) in self._foreign_control or tuple(pair) == ours:   # cannot be told from ours
            return
        self._foreign_control.add((pair[0], pair[1], kind))
        self._events.append(('foreign_control', (pair[0], pair[1], kind, source)))

    def _accept_udp(self, msg, key, now):
        """Gate packets claiming the vehicle's exact system and component IDs before counting them."""
        udp = self._transport
        addr = udp.last_from
        kind = msg.get_type()
        if self._target is None:
            return True                         # not chosen yet: seen in the statistics, never the target
        if key != (self._target.sysid, self._target.compid):
            return True                         # keep other components visible in source statistics
        if kind == 'HEARTBEAT' and not is_vehicle_heartbeat(msg):
            return False
        uid = board_uid(msg) if kind == 'AUTOPILOT_VERSION' else None
        replacement = False
        if addr != udp.peer and addr[0] != udp.address[0]:
            return False                        # a second address just proven: _choose_robot switches, no question is sent
        if udp.peer is not None and addr != udp.peer:
            check = self._check
            if check is not None and udp.uid is None and check.ours(addr, key) is False:
                check.neighbours.add(addr)          # S17: another clock, another robot: not asked again either
                self._events.append(('udp_conflict', ()))
                return False
            conflicts = len(udp.rejected)
            match = udp.candidate(addr, now, uid, lambda: self._probe_udp_board(udp, key, addr))
            if not conflicts and udp.rejected:
                self._events.append(('udp_conflict', ()))
            if match is False:
                return False
            if match is None:
                if (self._state != LinkState.LOST or kind != 'HEARTBEAT' or self._last_hb is None
                        or profiles.is_armed(self._last_hb[1].base_mode) or profiles.is_armed(msg.base_mode)
                        or (self.udp_replacement_allowed and not self.udp_replacement_allowed())
                        or check is not None and not check.ours(addr, key)):
                    return False
                replacement = True
        armed = kind == 'HEARTBEAT' and profiles.is_armed(msg.base_mode)
        if not replacement and addr == udp.peer and not (armed and udp.arm_unconfirmed):
            udp.accept_vehicle(now, uid)             # the usual packet: where we send to stays, so no send is waited for
            return True                              # (self._lock is held here: the next stick command would wait too)
        with self._send_lock:
            if replacement:
                if udp.arm_unconfirmed:
                    return False
                self._target = None
                self._vehicles.pop(key)
                self._acks.clear()
                self._timesync_pending.clear()
                udp.uid = None
                self._chosen = key
            if armed:
                udp.arm_unconfirmed = False          # the heartbeat now accounts for this ARM
            moved = addr != udp.peer
            udp.accept_vehicle(now, uid)
            if moved and self._check is not None:
                self._check.moved_to(addr)
        return True

    def _probe_udp_board(self, udp, key, addr):
        """One nonblocking datagram to the candidate only: what is its board uid, what is its clock. Never change the
        command destination."""
        msgs = [mavlink.MAVLink_command_long_message(
            *key, mavlink.MAV_CMD_REQUEST_MESSAGE, 0, mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION, 0, 0, 0, 0, 0, 0)]
        now = time.perf_counter()
        if self._check is not None:
            msgs.append(mavlink.MAVLink_timesync_message(0, self._check.ask_port(addr, now)))
        try:
            with self._send_lock:
                data = b''
                for msg in msgs:
                    data += msg.pack(self._tx)
                    self._tx.seq = (self._tx.seq + 1) % 256
                udp.sock.sendto(data, addr)
            self._count_traffic('tx', len(data), now)
        except OSError as exc:
            self._send_error('UDP board request failed: %s', exc)

    def _handle(self, msg, now):
        mtype = msg.get_type()
        if mtype == 'BAD_DATA':
            self._count_bad(getattr(msg, 'reason', '') or '', now, getattr(msg, 'data', b''))
            return
        key = (msg.get_srcSystem(), msg.get_srcComponent())
        with self._lock:
            if self.is_udp and not self._accept_udp(msg, key, now):
                return
            self._received_since_connect = True
            self._count_traffic('msgs', 1, now)
            stats = self._sources.get(key)
            if stats is None:
                stats = self._sources[key] = SourceStats()
            elif stats.last_seen is not None and now - stats.last_seen > self.settings.lost_after_s:
                stats.last_seq = None          # silent longer than LOST: the sender restarted or was gone
                # S11 A3: outage window must not be reported as current loss after the gap.
                stats.received = 0
                stats.lost = 0
                if self._target is not None and key == (self._target.sysid, self._target.compid):
                    self._loss_events.clear()
                    self._rx_gaps.clear()
                    self._rtt.clear()
                    self._rtt_sources.clear()
                    self._last_target_rx = None
            gap = stats.count(msg.get_seq())
            stats.last_seen = now
            stats.msg_types[mtype] = stats.msg_types.get(mtype, 0) + 1
            if mtype == 'HEARTBEAT':
                self._on_heartbeat(msg, key, stats, now)         # may choose this source as the target
            target = self._target
            is_target = target is not None and key == (target.sysid, target.compid)
            # ACK waiters and some subscribers match only the system id. A companion
            # on another UDP address is diagnostic only, even with the same sysid.
            if (self.is_udp and target is not None and not is_target
                    and key[0] == target.sysid and self._transport.last_from != self._transport.peer):
                return
            # to our robot (or to all): commands for another vehicle on the same port are not about us
            ours = {target.sysid} if target is not None else {k[0] for k in self._vehicles}
            to_us = bool(ours) and getattr(msg, 'target_system', getattr(msg, 'target', 0)) in ours | {0}
            if not is_target and to_us and msg.get_msgId() in FOREIGN_CONTROL:
                self._note_foreign_control(key, FOREIGN_CONTROL[msg.get_msgId()], self._source_text(packet=True))
            elif (not is_target and to_us and mtype == 'COMMAND_LONG'
                    and msg.command == mavlink.MAV_CMD_COMPONENT_ARM_DISARM):
                self._note_foreign_control(key, 'COMMAND_LONG ARM/DISARM', self._source_text(packet=True))
            if is_target:
                self._loss_events.append((now, gap))
                self._trim(self._loss_events, now)
                if self._last_target_rx is not None:
                    self._rx_gaps.append((now, now - self._last_target_rx))
                    self._trim(self._rx_gaps, now)
                self._last_target_rx = self._target_rx_on_socket = now
            if mtype == 'COMMAND_ACK':
                self._acks.append((now, msg))
                self._ack_cond.notify_all()
            elif mtype == 'TIMESYNC' and is_target and msg.tc1 != 0:
                sent = self._timesync_pending.pop(msg.ts1, None)
                if sent is not None:
                    self._add_rtt(now, now - sent, 'TIMESYNC')
                    if self._check is not None:
                        self._check.clock_answer(key, msg.tc1 / 1e9, sent, now)
            elif mtype == 'STATUSTEXT' and target is not None and key[0] == target.sysid:
                self._events.append(('statustext', (msg.severity, msg.text, key)))
            self._events.append(('message', (msg, now)))
        self._deliver()

    def _on_heartbeat(self, msg, key, stats, now):
        stats.mav_type, stats.autopilot = msg.type, msg.autopilot
        if not is_vehicle_heartbeat(msg):
            return
        if key not in self._vehicles:
            replaced = self._target is None and self._last_hb is not None and self.is_udp
            self._vehicles[key] = self._identity(msg, key, self._source_text() if replaced else '')
        allowed = self._chosen == key if self._check is not None else self.settings.target_sysid in (0, key[0])
        if self._target is None and allowed:
            self._target = self._vehicles[key]
            self._events.append(('target', (self._target,)))
        if self._target is not None and key == (self._target.sysid, self._target.compid):
            # an outage (LOST, or a new socket) is reported as such, not as one long heartbeat interval
            # S7 C1: another message can end LOST before the first HEARTBEAT: _lost_since_hb remembers it
            if (self._last_hb is not None and self._hb_this_connection and self._state != LinkState.LOST
                    and not self._lost_since_hb):
                interval = now - self._last_hb[0]
                self._hb_intervals.append((now, interval))
                self._trim(self._hb_intervals, now)
                self._hb_interval_max = max(self._hb_interval_max or 0.0, interval)
            self._last_hb = (now, msg)
            self._hb_this_connection = True
            self._lost_since_hb = False
            self._update_state(now)

    @staticmethod
    def _identity(msg, key, replacement_source=''):
        version = 2 if msg.get_msgbuf()[:1] == bytes([mavlink.PROTOCOL_MARKER_V2]) else 1
        return Identity(key[0], key[1], msg.autopilot, msg.type, version, profiles.identify(msg.autopilot, msg.type),
                        replacement_source)

    def _add_rtt(self, now, rtt, source):
        with self._lock:
            self._rtt.append((now, rtt, source))
            self._rtt_sources.add(source)
            self._trim(self._rtt, now)

    def recent_counts(self, window_s=0.1):
        """(packets sent, messages received) in the last window_s seconds (S6.8.4 --record), at most RATE_WINDOW_S."""
        now = time.perf_counter()
        with self._lock:
            return tuple(sum(1 for t, _n in self._traffic[kind] if now - t < window_s) for kind in ('tx', 'msgs'))

    def _count_traffic(self, kind, n, now):
        dq = self._traffic[kind]
        dq.append((now, n))
        if kind == 'tx':
            self._tx_packets += 1                 # S11 A2: for the LOST episode's journal summary
        while dq and dq[0][0] < now - RATE_WINDOW_S:
            dq.popleft()

    def _trim(self, dq, now):
        horizon = now - self.settings.stats_window_s
        while dq and dq[0][0] < horizon:
            dq.popleft()

    # -- state and hints (called with the lock held) ---------------------------------------------
    def _set_state(self, state, now):
        if state == LinkState.LOST:
            self._lost_since_hb = True
        if state != self._state:
            old = self._state
            self._state, self._state_since = state, now
            self._events.append(('state', (old, state)))

    def _update_state(self, now):
        if self._last_hb is None:                  # the vehicle was never heard: the socket's progress
            self._set_state(LinkState.CONNECTING if self._transport is None else LinkState.WAITING_HEARTBEAT, now)
            return
        self._set_state(link_state(self._silence_s(now), now - self._last_hb[0], self.settings,
                                   transport_up=self._transport is not None,
                                   heard_on_socket=self._hb_this_connection), now)

    def _silence_s(self, now):
        """S7 C1: since the last message of any kind from the target (the HEARTBEAT's time if none came later)."""
        last = self._last_hb[0]
        if self._last_target_rx is not None:
            last = max(last, self._last_target_rx)
        return now - last

    def _why_silent(self, now, transport, certain=False):
        """The reasons of robot.reasons for a link with an explicit type (lock held)."""
        s, check, packets = self.settings, self._check, transport.rx_packets
        dropped = getattr(check, 'dropped', 0) if self.is_udp else 0
        if self._firewall is None and not packets:
            self._firewall = firewall.Look(s, (self.method,))
        found = reasons.reasons(reasons.Evidence(
            host=s.host, port=s.port, local_port=s.local_port, methods=(self.method,), received=max(0, packets - dropped),
            closed=getattr(check, 'closed_at', None) is not None, others=self._others(now), anything=bool(packets),
            connected=self.is_tcp, firewall=self._firewall.verdict if self._firewall is not None else ''))
        return [r for r in found if r.certain or not certain]

    def _update_hint(self, now, transport):
        s = self.settings
        if self._state == LinkState.CONNECTED:
            self._set_hint(None, None)
            return
        if self._state == LinkState.LOST:
            self._set_hint('heartbeat_lost', HINTS['heartbeat_lost'].format(s=self._silence_s(now)))
            return
        if self._state != LinkState.WAITING_HEARTBEAT or now - self._connected_at < s.no_heartbeat_hint_s:
            return
        waited = now - self._connected_at
        if self._check is not None and self._still_checking(now, self._check, waited):
            return
        others = [k for k in self._sources]
        fmt = dict(addr=s.address, host=s.host, s=waited, device=s.host, baud=s.port)
        if others:
            gcs = [k for k in others if self._sources[k].mav_type in (None, mavlink.MAV_TYPE_GCS)]
            who = 'іншу наземну станцію' if len(gcs) == len(others) else 'інші компоненти, не автопілот'
            ids = ', '.join('{}/{} {}'.format(k[0], k[1], self._sources[k].describe()) for k in others)
            self._set_hint('only_other_sources', HINTS['only_other_sources'].format(who=who, ids=ids))
        elif self.is_udp and not s.host:
            self._set_hint('no_address', HINTS['no_address'].format(n=self._check.strangers(now)))
        elif self.method == 'udp_client':
            why = self._why_silent(now, transport)
            self._set_hint('udp_no_heartbeat', HINTS['udp_no_heartbeat'].format(why=reasons.text(why), **fmt), why)
        elif self.is_udp:
            if not transport.rx_packets:
                why = self._why_silent(now, transport, certain=True)
                self._set_hint('udp_listen_silent', HINTS['udp_listen_silent'].format(
                    why=reasons.text(why), **fmt).rstrip(), why)
        elif self.method == 'serial':
            self._set_hint('serial_no_heartbeat', HINTS['serial_no_heartbeat'].format(**fmt))
        else:
            why = self._why_silent(now, transport)
            self._set_hint('tcp_no_heartbeat', HINTS['tcp_no_heartbeat'].format(why=reasons.text(why), **fmt), why)

    def _set_hint(self, code, text, why=()):
        """The current hint; an event when its code changes or a cause (robot.reasons) is found that was not told yet, so the
        journal has every cause once. The text alone may update without an event, e.g. seconds."""
        if (code, text) == self._hint:
            return
        causes = {reason.code for reason in why}
        changed = code != self._hint[0] or not causes <= self._causes_told
        self._causes_told = causes | (self._causes_told if code == self._hint[0] else set())
        self._hint = (code, text)
        if changed:
            self._events.append(('hint', (code, text)))

    def _set_hint_from(self, code, fmt, backoff):
        s = self.settings
        values = dict(addr=s.address, host=s.host, backoff=s.reconnect_max_s, timeout=s.tcp_connect_timeout_s,
                      error=fmt.get('error', ''), device=s.host, baud=s.port, text=fmt.get('text', ''),
                      proto=fmt.get('proto', 'UDP'), port=s.port)
        with self._lock:
            if code == 'tcp_stale' and self._hint[0] == 'tcp_no_heartbeat':       # why it is silent stays the hint
                if code not in self._causes_told:
                    self._causes_told = self._causes_told | {code}
                    self._events.append(('hint', (code, HINTS[code].format(**values))))
            else:
                self._set_hint(code, HINTS[code].format(**values))
        self._deliver()

    # -- events -----------------------------------------------------------------------------------
    def _deliver(self):
        with self._lock:
            if not self._events:
                return
            events, self._events = self._events, []
            listeners = {name: list(fns) for name, fns in self._listeners.items()}
        status = None
        for name, args in events:
            fns = listeners[name]
            if not fns:
                continue
            if name == 'state':
                status = status or self.status()
                args = args + (status,)
            for fn in fns:
                try:
                    fn(*args)
                except Exception as exc:     # a consumer's bug must not stop the link thread
                    self._errors('listener', 'listener for %s raised %r', name, exc)
