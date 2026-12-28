"""S17: who is heard on our port. The rows of the window «Показати роботів» and the names a console tool prints for a
connection without an address. Nobody is picked here and nothing is sent here: the caller owns the socket.

    heard = HeardRobots()
    heard.feed(data, ('100.64.0.12', 14550), now)      # every datagram of every sender
    for row in heard.rows(now): ...                    # Heard: in the order they appeared, gone 5 s after the last HEARTBEAT
    for addr, msg in heard.questions(now): ...         # the board uid, at most twice per robot, only from one in DISARM

Rows are one per address and system id: a robot that restarts comes back from another source port and stays one row.
"""
import dataclasses
import itertools
import logging
import select
import time

from robot import profiles
from robot.chosen_robot import is_vehicle_heartbeat
from robot.mavlink_v2 import UdpParsers, board_uid, mavlink

log = logging.getLogger(__name__)

GONE_S = 5.0                 # a row leaves this long after the last HEARTBEAT
LISTEN_S = 3.0               # a console tool listens this long (HEARTBEATs come once a second)
UID_EVERY_S = 1.5            # the second and last question, if the first was lost
UID_TIMES = 2
MAX_ROWS = 256
TWO_PORTS = 3                # HEARTBEATs from one port after the other one appeared: two robots, not a restart
SOURCES = 256                # more senders than the link itself expects: everybody on the port is listed


@dataclasses.dataclass
class Heard:
    ip: str
    port: int                         # where its last HEARTBEAT came from
    sysid: int
    compid: int
    autopilot: int
    mav_type: int
    armed: bool
    first: float
    last: float
    path: str = 'udp'                 # 'udp' or 'tcp' (it dialled our port)
    uid: str = None
    twins: bool = False               # two robots with one address and one system id
    asked: int = 0
    asked_at: float = 0.0
    ports: dict = dataclasses.field(default_factory=dict)      # source port -> [first, last]

    @property
    def key(self):
        return self.ip, self.sysid

    @property
    def robot(self):
        """«ArduRover, №1»."""
        return '{}, №{}'.format(vehicle_name(self.autopilot, self.mav_type), self.sysid)


def vehicle_name(autopilot, mav_type):
    """The program on the robot in one word where it has a name of its own, else autopilot and vehicle type."""
    name = profiles.identify(autopilot, mav_type).name
    entry = mavlink.enums['MAV_TYPE'].get(mav_type)
    kind = entry.name.replace('MAV_TYPE_', '').replace('_', ' ').lower() if entry else str(mav_type)
    if autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA and mav_type in (mavlink.MAV_TYPE_GROUND_ROVER,
                                                                         mavlink.MAV_TYPE_SURFACE_BOAT):
        return 'ArduRover' if mav_type == mavlink.MAV_TYPE_GROUND_ROVER else 'ArduRover (boat)'
    return '{} ({})'.format(name, kind)


class HeardRobots:
    def __init__(self):
        self._parsers = UdpParsers()
        self._parsers.MAX_SOURCES = SOURCES
        self._rows = {}               # key -> Heard, in the order of appearance
        self.frames = self.noise = 0  # MAVLink messages; datagrams without one
        self.stations = {}            # (ip, sysid) of ground stations -> last time

    def feed(self, data, addr, now, path='udp'):
        """What one sender sent; True when its HEARTBEAT was in it."""
        try:
            messages = self._parsers.feed((path, *addr), data, now)
        except mavlink.MAVError as exc:
            log.debug('not MAVLink from a sender: %s', exc)
            messages = []
        good = [m for m in messages if m.get_type() != 'BAD_DATA' and not m.get_type().startswith('UNKNOWN')]
        self.frames += len(good)
        self.noise += not good
        beat = False
        for msg in good:
            kind = msg.get_type()
            if kind == 'HEARTBEAT':
                if is_vehicle_heartbeat(msg):
                    self._heartbeat(msg, addr, now, path)
                    beat = True
                elif msg.type == mavlink.MAV_TYPE_GCS:
                    self.stations[(addr[0], msg.get_srcSystem())] = now
            elif kind == 'AUTOPILOT_VERSION':
                row = self._rows.get((addr[0], msg.get_srcSystem()))
                if row is not None and row.asked:
                    row.uid = board_uid(msg) or row.uid
        return beat

    def _heartbeat(self, msg, addr, now, path):
        key = (addr[0], msg.get_srcSystem())
        row = self._rows.get(key)
        if row is None:
            if len(self._rows) >= MAX_ROWS:
                return
            row = self._rows[key] = Heard(addr[0], addr[1], key[1], msg.get_srcComponent(), msg.autopilot, msg.type,
                                          False, now, now, path)
        row.port, row.last, row.path = addr[1], now, path
        row.compid, row.autopilot, row.mav_type = msg.get_srcComponent(), msg.autopilot, msg.type
        row.armed = profiles.is_armed(msg.base_mode)
        seen = row.ports.setdefault(addr[1], [now, now, 0])
        seen[1], seen[2] = now, seen[2] + 1
        for port in [p for p, (_first, last, _n) in row.ports.items() if now - last > GONE_S]:
            del row.ports[port]
        speaking = [x for x in row.ports.values() if x[2] >= TWO_PORTS]
        row.twins = any(a[0] < b[1] and b[0] < a[1] for a, b in itertools.combinations(speaking, 2))

    def rows(self, now):
        for key in [k for k, row in self._rows.items() if now - row.last > GONE_S]:
            del self._rows[key]
        return [dataclasses.replace(row, ports={}) for row in self._rows.values()]

    def questions(self, now):
        """[(address, message)]: the board uid is asked twice at most, never from an armed robot or a pair of twins."""
        out = []
        for row in self._rows.values():
            if row.uid or row.armed or row.twins or row.asked >= UID_TIMES or now - row.last > 1.5 \
                    or now - row.asked_at < UID_EVERY_S:
                continue
            row.asked, row.asked_at = row.asked + 1, now
            out.append(((row.ip, row.port), row.path, mavlink.MAVLink_command_long_message(
                row.sysid, row.compid, mavlink.MAV_CMD_REQUEST_MESSAGE, 0,
                mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION, 0, 0, 0, 0, 0, 0)))
        return out


def listen_port(settings, seconds=LISTEN_S):
    """The robots heard on our UDP port for some seconds; nothing is sent. ValueError: the port cannot be opened."""
    from robot import autodetect
    try:
        sock = autodetect._udp_socket(settings.local_port, settings.bind_host)
    except OSError as exc:
        raise ValueError(autodetect.bind_text(exc, settings.bind_host, settings.local_port)) from None
    with sock:
        return _listen(sock, seconds)


def _listen(sock, seconds):
    heard = HeardRobots()
    end = time.perf_counter() + seconds
    while True:
        left = end - time.perf_counter()
        if left <= 0:
            return heard.rows(time.perf_counter())
        if select.select([sock], [], [], min(left, 0.1))[0]:
            try:
                data, addr = sock.recvfrom(65535)
            except (BlockingIOError, ConnectionResetError):
                continue
            heard.feed(data, addr, time.perf_counter())
