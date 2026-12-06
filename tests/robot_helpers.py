"""Test helpers for the robot tools: an in-process fake_robot and a minimal GCS link."""
import math
import threading
import time

from tools.mavlink_v2 import mavlink, mavlink_connection


def start_robot(*extra_args, listen='udp:127.0.0.1:0'):
    """A FakeRobot on a free local port, running in a background thread; stop() it after use."""
    from tools import fake_robot
    args = fake_robot.parse_args(['--quiet'] + (['--listen', listen] if listen else []) + list(extra_args))
    robot = fake_robot.FakeRobot(args)
    robot.start()
    return robot


class Gcs:
    """A GCS side of a MAVLink link that records every message it receives with its arrival time."""

    def __init__(self, connection, heartbeat=True, sysid=255, compid=190):
        self.conn = mavlink_connection(connection, source_system=sysid, source_component=compid,
                                               autoreconnect=False)
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self.messages = []
        self.seq_received = 0
        self.seq_lost = 0
        self._last_seq = {}
        self._stop = threading.Event()
        self.heartbeat_enabled = heartbeat
        self.manual_stream = None              # (x, y): MANUAL_CONTROL sent at 25 Hz while set
        self._rx = threading.Thread(target=self._receive, daemon=True)
        self._hb = threading.Thread(target=self._heartbeat, daemon=True)
        self._mc = threading.Thread(target=self._manual_stream, daemon=True)
        self._rx.start()
        self._hb.start()
        self._mc.start()

    def close(self):
        self._stop.set()
        self._rx.join(2)
        self._hb.join(2)
        self._mc.join(2)
        self.conn.close()

    # -- link ---------------------------------------------------------------------------------
    def _receive(self):
        while not self._stop.is_set():
            try:
                msg = self.conn.recv_match(blocking=True, timeout=0.02)
            except OSError:
                if self._stop.is_set():
                    return
                time.sleep(0.01)
                continue
            if msg is None or msg.get_type() == 'BAD_DATA':
                continue
            now = time.perf_counter()
            key = (msg.get_srcSystem(), msg.get_srcComponent())
            seq = msg.get_seq()
            with self._lock:
                if key in self._last_seq:
                    gap = (seq - self._last_seq[key] - 1) % 256
                    self.seq_lost += gap
                self._last_seq[key] = seq
                self.seq_received += 1
                self.messages.append((now, msg))

    def _heartbeat(self):
        # the first heartbeat at once: a UDP-listening robot replies only after a GCS packet
        while True:
            if self.heartbeat_enabled:
                self.send(mavlink.MAVLink_heartbeat_message(
                    mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, mavlink.MAV_STATE_ACTIVE, 3))
            if self._stop.wait(1.0):
                return

    def _manual_stream(self):
        while not self._stop.wait(0.04):
            stream = self.manual_stream
            if stream is not None:
                self.manual(*stream)

    def send(self, msg):
        with self._send_lock:
            self.conn.mav.send(msg)

    # -- queries ------------------------------------------------------------------------------
    def since(self, t0, mtype=None):
        with self._lock:
            return [(t, m) for t, m in self.messages if t >= t0 and (mtype is None or m.get_type() == mtype)]

    def wait(self, mtype, cond=lambda m: True, timeout=3.0, since=None):
        t0 = time.perf_counter() if since is None else since
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            for _t, m in self.since(t0, mtype):
                if cond(m):
                    return m
            time.sleep(0.01)
        raise AssertionError('no {} within {} s'.format(mtype, timeout))

    def latest(self, mtype):
        with self._lock:
            for _t, m in reversed(self.messages):
                if m.get_type() == mtype:
                    return m
        return None

    # -- commands -----------------------------------------------------------------------------
    def command(self, command, *params, timeout=3.0):
        params = list(params) + [0] * (7 - len(params))
        t0 = time.perf_counter()
        self.send(mavlink.MAVLink_command_long_message(1, 1, command, 0, *params))
        return self.wait('COMMAND_ACK', lambda m: m.command == command, timeout=timeout, since=t0)

    def arm(self, arm=True, timeout=3.0):
        return self.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1 if arm else 0, timeout=timeout)

    def set_mode(self, custom_mode):
        return self.command(mavlink.MAV_CMD_DO_SET_MODE, mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, custom_mode)

    def set_interval(self, msg_id, hz, timeout=3.0):
        return self.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 1e6 / hz, timeout=timeout)

    def manual(self, x=0, y=0, z=0, r=0):
        self.send(mavlink.MAVLink_manual_control_message(1, x, y, z, r, 0))

    def drive(self, seconds, x=0, y=0, hz=25):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            self.manual(x, y)
            time.sleep(1.0 / hz)

    def rate(self, mtype, seconds):
        t0 = time.perf_counter()
        time.sleep(seconds)
        return len(self.since(t0, mtype)) / seconds


def speed_of(local_position):
    return math.hypot(local_position.vx, local_position.vy)
