"""A minimal GCS side of a MAVLink link for the robot tools (sim_smoke, tests).

It records every message it receives with its arrival time (time.perf_counter: on Windows with
Python 3.12 time.monotonic ticks in 15.6 ms steps), counts sequence gaps per sender (downlink
loss), sends a GCS HEARTBEAT at 1 Hz and, while `manual_stream` is set, MANUAL_CONTROL at 25 Hz.
"""
import logging
import threading
import time

from tools.mavlink_v2 import mavlink, mavlink_connection

log = logging.getLogger(__name__)

GCS_SYSID = 255
GCS_COMPID = mavlink.MAV_COMP_ID_MISSIONPLANNER     # 190
MANUAL_HZ = 25.0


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
        self.seq_received = 0
        self.seq_lost = 0
        self._last_seq = {}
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
            if msg is None or msg.get_type() == 'BAD_DATA':
                continue
            now = time.perf_counter()
            key = (msg.get_srcSystem(), msg.get_srcComponent())
            seq = msg.get_seq()
            with self._lock:
                gap = (seq - self._last_seq[key] - 1) % 256 if key in self._last_seq else 0
                if gap < 128:
                    self.seq_lost += gap
                    self._last_seq[key] = seq
                elif gap != 255 and self.seq_lost > 0:
                    # a late (reordered) packet: it was counted lost when its number was skipped
                    self.seq_lost -= 1
                # gap == 255: a duplicate of the last packet, nothing lost
                self.seq_received += 1
                self.messages.append((now, msg))
                self._latest[(key, msg.get_type())] = msg
                self._latest[(None, msg.get_type())] = msg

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

    @property
    def measured_loss(self):
        total = self.seq_lost + self.seq_received
        return self.seq_lost / total if total else 0.0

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
