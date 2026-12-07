"""A minimal GCS side of a MAVLink link for the robot tools (sim_smoke, tests).

It records every message it receives with its arrival time (time.perf_counter: on Windows with
Python 3.12 time.monotonic ticks in 15.6 ms steps), counts sequence gaps per sender, sends a GCS
HEARTBEAT at 1 Hz and, while `manual_stream` is set, MANUAL_CONTROL at 25 Hz.

Downlink loss is the sequence gaps of the vehicle only: the first source whose HEARTBEAT is an
autopilot. Other sources (another GCS, a companion computer) are counted apart: an autopilot
forwards their packets from its other channels, so their sequence numbers jump between the
packets we see (ArduPilot forwards Mission Planner's HEARTBEAT, ~1 gap per second), which is not
loss on our link. Undecodable packets (BAD_DATA) are counted apart, by message id when known.
"""
import dataclasses
import logging
import re
import threading
import time

from tools.mavlink_v2 import mavlink, mavlink_connection

log = logging.getLogger(__name__)

# sysid 255: ArduPilot accepts MANUAL_CONTROL only from its GCS sysid (MAV_GCS_SYSID in Rover 4.7,
# SYSID_MYGCS before; 255 by default). Component 25 (MAV_COMP_ID_USER1), not Mission Planner's 190:
# with both GCS on one autopilot each one tells the other's forwarded packets from its own.
GCS_SYSID = 255
GCS_COMPID = mavlink.MAV_COMP_ID_USER1              # 25
MANUAL_HZ = 25.0

# HEARTBEAT types that are never the vehicle we drive, even with an autopilot field set
NON_VEHICLE_TYPES = frozenset(
    getattr(mavlink, name) for name in (
        'MAV_TYPE_GCS', 'MAV_TYPE_ADSB', 'MAV_TYPE_ONBOARD_CONTROLLER', 'MAV_TYPE_GIMBAL', 'MAV_TYPE_CAMERA',
        'MAV_TYPE_ANTENNA_TRACKER', 'MAV_TYPE_FLARM', 'MAV_TYPE_SERVO', 'MAV_TYPE_ODID', 'MAV_TYPE_BATTERY',
        'MAV_TYPE_CHARGING_STATION', 'MAV_TYPE_LOG', 'MAV_TYPE_OSD', 'MAV_TYPE_IMU', 'MAV_TYPE_GPS',
        'MAV_TYPE_WINCH')
    if hasattr(mavlink, name))
_BAD_MSGID = re.compile(r'msgID (\d+)')


def is_vehicle_heartbeat(msg):
    """A HEARTBEAT from an autopilot of a vehicle (not a GCS, companion, camera, gimbal, ...)."""
    return msg.autopilot != mavlink.MAV_AUTOPILOT_INVALID and msg.type not in NON_VEHICLE_TYPES


@dataclasses.dataclass
class SourceStats:
    """What one (sysid, compid) sent on this link."""
    received: int = 0
    lost: int = 0                     # sequence gaps (for a forwarded source: packets not forwarded)
    last_seq: int = None
    mav_type: int = None              # from its HEARTBEAT, None before one
    autopilot: int = None
    msg_types: dict = dataclasses.field(default_factory=dict)    # message type -> count

    def describe(self):
        """Its HEARTBEAT type, else the message types seen (a GCS whose HEARTBEAT is not forwarded)."""
        if self.mav_type is not None:
            entry = mavlink.enums['MAV_TYPE'].get(self.mav_type)
            return entry.name if entry else str(self.mav_type)
        return 'no HEARTBEAT: ' + ', '.join('{} {}'.format(k, v) for k, v in sorted(self.msg_types.items()))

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


class AckTimeout(AssertionError):
    """No COMMAND_ACK arrived in time (an AssertionError so tests report it as a failure)."""


class GcsLink:
    def __init__(self, connection, heartbeat=True, sysid=GCS_SYSID, compid=GCS_COMPID,
                 target=(1, 1)):
        self.conn = mavlink_connection(connection, source_system=sysid, source_component=compid,
                                       autoreconnect=False)
        self.target_system, self.target_component = target
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self.messages = []
        self._sources = {}                     # (sysid, compid) -> SourceStats
        self.vehicle = None                    # (sysid, compid) of the first autopilot HEARTBEAT
        self.bad_data = 0
        self.bad_data_ids = {}                 # message id -> BAD_DATA count (when the reason names it)
        self._latest = {}                      # (src, type) -> newest message
        self.ack_times = []                    # command -> COMMAND_ACK round trips, s
        self._errors = 0
        self._stop = threading.Event()
        self.heartbeat_enabled = heartbeat
        self.manual_stream = None              # (x, y, z, r): MANUAL_CONTROL at 25 Hz while set
        self._threads = [threading.Thread(target=fn, daemon=True)
                         for fn in (self._receive, self._heartbeat, self._manual_loop)]
        for thread in self._threads:
            thread.start()

    def close(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(2)
        self.conn.close()

    @staticmethod
    def now():
        return time.perf_counter()

    # -- link ---------------------------------------------------------------------------------
    def _receive(self):
        while not self._stop.is_set():
            try:
                msg = self.conn.recv_match(blocking=True, timeout=0.02)
            except OSError as exc:
                if self._stop.is_set():
                    return
                self._errors += 1
                if self._errors in (1, 10, 100) or self._errors % 1000 == 0:
                    log.warning('MAVLink receive error (%d so far): %s', self._errors, exc)
                time.sleep(0.05)
                continue
            if msg is None:
                continue
            if msg.get_type() == 'BAD_DATA':
                self._count_bad_data(msg)
                continue
            now = time.perf_counter()
            key = (msg.get_srcSystem(), msg.get_srcComponent())
            with self._lock:
                stats = self._sources.get(key)
                if stats is None:
                    stats = self._sources[key] = SourceStats()
                stats.count(msg.get_seq())
                stats.msg_types[msg.get_type()] = stats.msg_types.get(msg.get_type(), 0) + 1
                if msg.get_type() == 'HEARTBEAT':
                    stats.mav_type, stats.autopilot = msg.type, msg.autopilot
                    if self.vehicle is None and is_vehicle_heartbeat(msg):
                        self.vehicle = key
                self.messages.append((now, msg))
                self._latest[(key, msg.get_type())] = msg
                self._latest[(None, msg.get_type())] = msg

    def _count_bad_data(self, msg):
        match = _BAD_MSGID.search(getattr(msg, 'reason', '') or '')
        with self._lock:
            self.bad_data += 1
            if match:
                msg_id = int(match.group(1))
                self.bad_data_ids[msg_id] = self.bad_data_ids.get(msg_id, 0) + 1

    def _heartbeat(self):
        # the first one at once: a UDP-listening robot replies only after a GCS packet
        while True:
            if self.heartbeat_enabled:
                self.send(mavlink.MAVLink_heartbeat_message(
                    mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, mavlink.MAV_STATE_ACTIVE, 3))
            if self._stop.wait(1.0):
                return

    def _manual_loop(self):
        period = 1.0 / MANUAL_HZ
        next_t = time.perf_counter()
        while not self._stop.is_set():
            stream = self.manual_stream
            if stream is not None:
                self.manual(*stream)
            next_t += period
            delay = next_t - time.perf_counter()
            if delay < -0.5:
                next_t = time.perf_counter()
            if self._stop.wait(max(0.0, delay)):
                return

    def send(self, msg):
        try:
            with self._send_lock:
                self.conn.mav.send(msg)
        except OSError as exc:
            self._errors += 1
            if self._errors in (1, 10, 100) or self._errors % 1000 == 0:
                log.warning('MAVLink send error (%d so far): %s', self._errors, exc)

    # -- queries ------------------------------------------------------------------------------
    def since(self, t0, mtype=None, src=None):
        with self._lock:
            return [(t, m) for t, m in self.messages
                    if t >= t0 and (mtype is None or m.get_type() == mtype)
                    and (src is None or (m.get_srcSystem(), m.get_srcComponent()) == src)]

    def wait(self, mtype, cond=lambda m: True, timeout=3.0, since=None):
        t0 = time.perf_counter() if since is None else since
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            for _t, m in self.since(t0, mtype):
                if cond(m):
                    return m
            time.sleep(0.01)
        raise AckTimeout('no {} within {} s'.format(mtype, timeout))

    def latest(self, mtype, src=None):
        """The newest message of a type (from `src` = (sysid, compid) when given), or None."""
        with self._lock:
            return self._latest.get((src, mtype))

    def _vehicle_stats(self):
        return self._sources.get(self.vehicle) if self.vehicle else None

    @property
    def seq_received(self):
        """Packets received from the vehicle."""
        with self._lock:
            stats = self._vehicle_stats()
            return stats.received if stats else 0

    @property
    def seq_lost(self):
        """Vehicle packets missing from its sequence numbers."""
        with self._lock:
            stats = self._vehicle_stats()
            return stats.lost if stats else 0

    @property
    def measured_loss(self):
        """Downlink loss of the vehicle, 0..1 (other sources do not count)."""
        with self._lock:
            stats = self._vehicle_stats()
            return stats.loss if stats else 0.0

    def counters(self):
        """One consistent snapshot: (vehicle received, vehicle lost, BAD_DATA count, copy of BAD_DATA ids)."""
        with self._lock:
            stats = self._vehicle_stats()
            return (stats.received if stats else 0, stats.lost if stats else 0, self.bad_data,
                    dict(self.bad_data_ids))

    def other_sources(self):
        """{(sysid, compid): SourceStats copy} of every source that is not the vehicle."""
        with self._lock:
            return {key: dataclasses.replace(stats, msg_types=dict(stats.msg_types))
                    for key, stats in self._sources.items() if key != self.vehicle}

    # -- commands -----------------------------------------------------------------------------
    def command(self, command, *params, timeout=3.0):
        params = list(params) + [0] * (7 - len(params))
        t0 = time.perf_counter()
        self.send(mavlink.MAVLink_command_long_message(
            self.target_system, self.target_component, command, 0, *params))
        ack = self.wait('COMMAND_ACK', lambda m: m.command == command, timeout=timeout, since=t0)
        self.ack_times.append(time.perf_counter() - t0)
        return ack

    @property
    def max_round_trip(self):
        """The longest command -> COMMAND_ACK time seen so far, s (0 before any ACK)."""
        return max(self.ack_times, default=0.0)

    def command_retry(self, command, *params, timeout=1.5, attempts=4):
        """(ack, seconds from the last send to its ACK, attempts used); a lost command or ACK is
        sent again. Raises AckTimeout when every attempt timed out."""
        for attempt in range(1, attempts + 1):
            t0 = time.perf_counter()
            try:
                ack = self.command(command, *params, timeout=timeout)
            except AckTimeout:
                continue
            return ack, time.perf_counter() - t0, attempt
        raise AckTimeout('no COMMAND_ACK for command {} after {} attempts'.format(command, attempts))

    def arm(self, arm=True, timeout=3.0):
        return self.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1 if arm else 0, timeout=timeout)

    def set_mode(self, custom_mode, timeout=3.0):
        return self.command(mavlink.MAV_CMD_DO_SET_MODE, mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                            custom_mode, timeout=timeout)

    def set_interval(self, msg_id, hz, timeout=3.0):
        return self.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 1e6 / hz, timeout=timeout)

    def manual(self, x=0, y=0, z=0, r=0):
        self.send(mavlink.MAVLink_manual_control_message(self.target_system, x, y, z, r, 0))

    def drive(self, seconds, x=0, y=0, hz=MANUAL_HZ):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            self.manual(x, y)
            time.sleep(1.0 / hz)

    def rate(self, mtype, seconds):
        t0 = time.perf_counter()
        time.sleep(seconds)
        return len(self.since(t0, mtype)) / seconds
