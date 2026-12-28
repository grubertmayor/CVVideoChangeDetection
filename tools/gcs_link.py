"""A GCS side of a MAVLink link for tests: robot.link.MavLink plus a message log and helpers.

The link core (connection, heartbeat, per-source loss, BAD_DATA, commands) is robot.link; this adds
what tests need: the message history (robot.messages.MessageLog), MANUAL_CONTROL streamed at 25 Hz
while `manual_stream` is set, and short command helpers that raise AckTimeout (an AssertionError).
"""
import threading
import time

from robot.link import CommandTimeout, MavLink
from robot.mavlink_v2 import mavlink
from robot.messages import MessageLog, MessageTimeout
from robot.settings import LinkSettings, parse_connection

GCS_SYSID = LinkSettings.gcs_sysid
GCS_COMPID = LinkSettings.gcs_compid
MANUAL_HZ = 25.0


# no COMMAND_ACK, or no awaited message, in time (an AssertionError so tests report it as a failure)
AckTimeout = MessageTimeout


class GcsLink:
    def __init__(self, connection, heartbeat=True, sysid=GCS_SYSID, compid=GCS_COMPID, target=None):
        self.settings = (connection if isinstance(connection, LinkSettings)
                         else parse_connection(connection, gcs_sysid=sysid, gcs_compid=compid))
        self.link = MavLink(self.settings)
        self.link.heartbeat_enabled = heartbeat
        self.log = MessageLog(self.link)
        self.target = target                    # (sysid, compid) for commands; None = the link's target
        self.ack_times = []                     # command -> COMMAND_ACK round trips, s
        self.manual_stream = None               # (x, y, z, r): MANUAL_CONTROL at 25 Hz while set
        self._stop = threading.Event()
        self.link.start()
        self._manual_thread = threading.Thread(target=self._manual_loop, name='gcs-manual', daemon=True)
        self._manual_thread.start()

    def close(self):
        self._stop.set()
        self._manual_thread.join(1)
        self.link.close()

    @staticmethod
    def now():
        return time.perf_counter()

    @property
    def heartbeat_enabled(self):
        return self.link.heartbeat_enabled

    @heartbeat_enabled.setter
    def heartbeat_enabled(self, value):
        self.link.heartbeat_enabled = value

    # -- link figures (robot.link.LinkStatus) -----------------------------------------------------
    @property
    def vehicle(self):
        target = self.link.status().target
        return (target.sysid, target.compid) if target else None

    @property
    def seq_received(self):
        return self.link.status().received

    @property
    def seq_lost(self):
        return self.link.status().lost

    @property
    def measured_loss(self):
        return self.link.status().loss_total or 0.0

    def other_sources(self):
        return {(o.sysid, o.compid): o for o in self.link.status().other_sources}

    def counters(self):
        """One consistent snapshot: (vehicle received, vehicle lost, BAD_DATA count, BAD_DATA ids)."""
        status = self.link.status()
        return status.received, status.lost, status.bad_data, status.bad_data_ids

    @property
    def bad_data(self):
        return self.link.status().bad_data

    @property
    def bad_data_ids(self):
        return self.link.status().bad_data_ids

    # -- sending ----------------------------------------------------------------------------------
    def send(self, msg):
        self.link.wait_chosen(3.0)               # S17: nothing is sent before the link knows who the robot is
        return self.link.send(msg)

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

    def manual(self, x=0, y=0, z=0, r=0):
        sysid = (self.target or self.link.target_ids())[0]
        self.send(mavlink.MAVLink_manual_control_message(sysid, x, y, z, r, 0))

    def drive(self, seconds, x=0, y=0, hz=MANUAL_HZ):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            self.manual(x, y)
            time.sleep(1.0 / hz)

    # -- messages (robot.messages.MessageLog) -----------------------------------------------------
    def since(self, t0, mtype=None, src=None):
        return self.log.since(t0, mtype, src)

    def wait(self, mtype, cond=lambda m: True, timeout=3.0, since=None):
        if mtype == 'HEARTBEAT':
            self.link.wait_chosen(timeout)       # S17: the robot is heard and the link knows it is the robot
        return self.log.wait(mtype, cond, timeout=timeout, since=since)

    def latest(self, mtype, src=None):
        return self.log.latest(mtype, src)

    def rate(self, mtype, seconds):
        return self.log.rate(mtype, seconds)

    # -- commands ---------------------------------------------------------------------------------
    def command(self, command, *params, timeout=3.0):
        """One attempt; the COMMAND_ACK, or AckTimeout."""
        ack, _dt, _n = self.command_retry(command, *params, timeout=timeout, attempts=1)
        return ack

    def command_retry(self, command, *params, timeout=1.5, attempts=4):
        """(ack, seconds from the last send to its ACK, attempts used); a lost command or ACK is
        sent again. Raises AckTimeout when every attempt timed out."""
        self.link.wait_chosen(timeout * attempts)
        for attempt in range(1, attempts + 1):
            t0 = time.perf_counter()
            try:
                ack = self.link.command(command, *params, timeout=timeout, attempts=1, target=self.target)
            except CommandTimeout:
                continue
            dt = time.perf_counter() - t0
            self.ack_times.append(dt)
            return ack, dt, attempt
        raise AckTimeout('no COMMAND_ACK for command {} after {} attempts'.format(command, attempts))

    @property
    def max_round_trip(self):
        """The longest command -> COMMAND_ACK time seen so far, s (0 before any ACK)."""
        return max(self.ack_times, default=0.0)

    def arm(self, arm=True, timeout=3.0):
        return self.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1 if arm else 0, timeout=timeout)

    def set_mode(self, custom_mode, timeout=3.0):
        return self.command(mavlink.MAV_CMD_DO_SET_MODE, mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                            custom_mode, timeout=timeout)

    def set_interval(self, msg_id, hz, timeout=3.0):
        return self.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 1e6 / hz, timeout=timeout)
