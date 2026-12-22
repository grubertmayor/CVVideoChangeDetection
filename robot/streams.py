"""Streams: ask the target vehicle for exactly the telemetry we use, Qt-free.

    streams = Streams(link, telemetry)          # TelemetrySettings from the telemetry
    streams.subscribe('report', lambda report: ...)
    streams.start()
    streams.report()                            # the latest StreamReport
    streams.close()

When the link reaches CONNECTED for a target (the first time, after LOST -> CONNECTED, after the
telemetry saw the autopilot reboot) it requests SYS_STATUS, BATTERY_STATUS, ATTITUDE, the IMU message
and VFR_HUD at the TelemetrySettings rates:
- MAV_CMD_SET_MESSAGE_INTERVAL per message, matched to its COMMAND_ACK. The IMU message: the best of
  HIGHRES_IMU > SCALED_IMU > SCALED_IMU2 > SCALED_IMU3 > RAW_IMU the vehicle accepts.
- If the first request (SYS_STATUS) is UNSUPPORTED / DENIED / unanswered, REQUEST_DATA_STREAM with
  the ArduPilot groups instead (EXTENDED_STATUS, EXTRA1, RAW_SENSORS, EXTRA2), and the report says so.
CHECK_AFTER_S after the last request the measured rates (from the intervals between messages, so a
1 Hz stream is measured right in a 3 s check) are compared with the requested ones (+-RATE_TOLERANCE); a
message that does not arrive or is far off is reported once per request.

trim_streams (on by default since S3.0): also turn off, on our channel, every other stream the vehicle sends
us (SET_MESSAGE_INTERVAL -1 per message type seen; with REQUEST_DATA_STREAM, the groups we do not
use). ArduPilot applies both per channel (docs/robot_sim.md: measured with Mission Planner on
another port). The commands run on this module's own thread, never on the link thread.
"""
import copy
import dataclasses
import logging
import threading
import time

from robot.link import CommandTimeout, LinkState, _RateLimitedLog, enum_name
from robot.mavlink_v2 import mavlink
from robot.telemetry import IMU_PRIORITY

log = logging.getLogger(__name__)

CHECK_AFTER_S = 3.0
TRIM_AFTER_S = 1.5                # trimming waits to see which streams arrive (1 Hz ones included)
REBOOT_COVERED_S = 1.0            # a reboot seen this soon after a request started is covered by it
SETTLE_S = 0.3                    # rates are measured from this long after the last request
RATE_TOLERANCE = 0.2
# S7 C3 review: streams another of our parts may run faster (RcMonitor: SERVO_OUTPUT_RAW at 10 Hz for the output
# watch); for these the requested rate is a minimum, faster is not off
AT_LEAST = ('SERVO_OUTPUT_RAW',)
EVENTS = ('report',)

# messages that are not periodic streams: never turned off by trimming
KEEP = frozenset(('HEARTBEAT', 'STATUSTEXT', 'COMMAND_ACK', 'COMMAND_LONG', 'TIMESYNC', 'PARAM_VALUE',
                  'AUTOPILOT_VERSION', 'MISSION_ACK', 'MISSION_COUNT', 'MISSION_ITEM_INT', 'MISSION_REQUEST',
                  'MISSION_REQUEST_INT', 'PROTOCOL_VERSION', 'BAD_DATA', 'SYSTEM_TIME',
                  # S11 A3: readiness / motor-delay watch reads these; trimming them breaks receiver/readiness.
                  'RC_CHANNELS', 'RC_CHANNELS_RAW', 'SERVO_OUTPUT_RAW'))
# REQUEST_DATA_STREAM groups (ArduPilot) for the fallback
GROUP_OF = {
    'SYS_STATUS': mavlink.MAV_DATA_STREAM_EXTENDED_STATUS,
    'BATTERY_STATUS': mavlink.MAV_DATA_STREAM_EXTENDED_STATUS,
    'ATTITUDE': mavlink.MAV_DATA_STREAM_EXTRA1,
    'IMU': mavlink.MAV_DATA_STREAM_RAW_SENSORS,
    'VFR_HUD': mavlink.MAV_DATA_STREAM_EXTRA2,
}
# S11 A3: keep RC_CHANNELS group (readiness/motor-delay reads RC inputs); raw controller/position/extra3 stay off.
UNUSED_GROUPS = (mavlink.MAV_DATA_STREAM_RAW_CONTROLLER,
                 mavlink.MAV_DATA_STREAM_POSITION, mavlink.MAV_DATA_STREAM_EXTRA3)


@dataclasses.dataclass
class StreamReport:
    reason: str                       # 'connected', 'reconnected', 'reboot' (merged with '+')
    method: str = None                # 'SET_MESSAGE_INTERVAL' or 'REQUEST_DATA_STREAM'
    fallback_reason: str = None       # why REQUEST_DATA_STREAM was used
    requested: dict = dataclasses.field(default_factory=dict)    # message -> Hz
    results: dict = dataclasses.field(default_factory=dict)      # message -> 'ACCEPTED', 'DENIED', 'no ACK', ...
    measured: dict = dataclasses.field(default_factory=dict)     # message -> Hz (CHECK_WINDOW_S), after the check
    problems: list = dataclasses.field(default_factory=list)     # text per message missing / far off
    trimmed: list = dataclasses.field(default_factory=list)      # messages / groups turned off
    imu_message: str = None
    started_at: float = None
    requested_at: float = None        # the last request sent
    checked: bool = False


def rate_off(name, hz, measured):
    """A measured rate that is not the requested one (± RATE_TOLERANCE); for AT_LEAST streams only too slow."""
    if name in AT_LEAST:
        return measured < hz * (1 - RATE_TOLERANCE)
    return abs(measured - hz) > RATE_TOLERANCE * hz


class Streams:
    def __init__(self, link, telemetry, settings=None):
        self.link = link
        self.telemetry = telemetry
        self.settings = settings or telemetry.settings
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._pending = None                # reason of the next request
        self._report = None
        self._thread = None
        self._seen_connected = False
        self._outage = False             # S7 C1: LOST seen since the last CONNECTED
        self._request_started = None        # the current / last request (perf_counter)
        self._listeners = {name: [] for name in EVENTS}
        self._errors = _RateLimitedLog()
        self._unsubscribe = [link.subscribe('state', self._on_state)]
        telemetry.subscribe('reboot', self._on_reboot)

    # -- lifecycle --------------------------------------------------------------------------------
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='robot-streams', daemon=True)
            self._thread.start()
        if self.link.state == LinkState.CONNECTED:
            self._request_later('connected')

    def close(self, timeout=1.0):
        self._stop.set()
        self._wake.set()
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        if self._thread is not None:
            self._thread.join(timeout)

    def subscribe(self, event, fn):
        if event not in self._listeners:
            raise ValueError('unknown event {!r}; one of {}'.format(event, ', '.join(EVENTS)))
        self._listeners[event].append(fn)

        def unsubscribe():
            if fn in self._listeners[event]:
                self._listeners[event].remove(fn)
        return unsubscribe

    def report(self):
        with self._lock:
            return copy.deepcopy(self._report) if self._report else None

    # -- triggers (link / telemetry threads) -------------------------------------------------------
    def _on_state(self, old, new, status):
        if new == LinkState.LOST:
            self._outage = True          # S7 C1: LOST may end in DEGRADED (a message before the HEARTBEAT)
        if new != LinkState.CONNECTED:
            return
        if not self._seen_connected:
            self._seen_connected = True
            self._request_later('connected')
        elif old == LinkState.LOST or self._outage:
            self._request_later('reconnected')
        self._outage = False

    def _on_reboot(self, old_boot_s, new_boot_s):
        if self.link.state in (LinkState.LOST, LinkState.CONNECTING, LinkState.WAITING_HEARTBEAT) or self._outage:
            return                       # the LOST -> CONNECTED request covers it
        with self._lock:
            started = self._request_started
        if started is not None and time.perf_counter() - started < REBOOT_COVERED_S:
            return                       # seen right after reconnecting: the request running covers it
        self._request_later('reboot')

    def _request_later(self, reason):
        with self._lock:                 # triggers before the request starts are merged: one request
            if self._pending and reason not in self._pending.split('+'):
                reason = self._pending + '+' + reason
            self._pending = reason
        self._wake.set()

    # -- the requests (own thread) -------------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stop.is_set():
                return
            with self._lock:
                reason, self._pending = self._pending, None
                if reason is not None:
                    self._request_started = time.perf_counter()
            if reason is None:
                continue
            try:
                self._request(reason)
            except Exception as exc:          # one failed cycle must not end the thread
                self._errors('streams', 'stream request failed: %s', exc)

    def _rates(self):
        s = self.settings
        return {'SYS_STATUS': s.rate_sys_status_hz, 'BATTERY_STATUS': s.rate_battery_hz,
                'ATTITUDE': s.rate_attitude_hz, 'IMU': s.rate_imu_hz, 'VFR_HUD': s.rate_vfr_hud_hz}

    def _command(self, *params):
        """The MAV_RESULT name of SET_MESSAGE_INTERVAL / ..., or 'no ACK'."""
        try:
            ack = self.link.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, *params)
        except CommandTimeout:
            return 'no ACK'
        return enum_name('MAV_RESULT', ack.result).replace('MAV_RESULT_', '')

    @staticmethod
    def _interval_us(hz):
        return 1e6 / hz if hz > 0 else -1

    def _measured(self, name, since):
        times = self.telemetry.times(name, since)
        return (len(times) - 1) / (times[-1] - times[0]) if len(times) >= 2 and times[-1] > times[0] else 0.0

    def _refresh(self, reason, last):
        """S7 C3: after LOST -> CONNECTED the autopilot still has our intervals (a reboot is its own trigger): measure
        first, then ask again only for the streams whose rate is off (a weak link: every request is a command with
        retries). The report lists only what was asked."""
        report = StreamReport(reason=reason, started_at=time.perf_counter(), method=last.method,
                              fallback_reason=last.fallback_reason, imu_message=last.imu_message)
        report.requested = dict(last.requested)
        report.requested_at = report.started_at
        if report.method == 'REQUEST_DATA_STREAM':     # _check maps 'IMU' back (also when none was found last time)
            report.requested['IMU'] = report.requested.pop(last.imu_message, None) or self._rates()['IMU']
        if self._stop.wait(CHECK_AFTER_S):
            return
        def measured_name(name):
            return report.imu_message if name == 'IMU' and report.imu_message else name
        off = [name for name, hz in report.requested.items() if hz > 0 and rate_off(
            name, hz, self._measured(measured_name(name), report.started_at + SETTLE_S))]
        if off:
            if report.method == 'SET_MESSAGE_INTERVAL':
                for name in off:
                    if hasattr(mavlink, 'MAVLINK_MSG_ID_' + name):
                        report.results[name] = self._command(getattr(mavlink, 'MAVLINK_MSG_ID_' + name),
                                                             self._interval_us(report.requested[name]))
            else:
                target = self.link.target_ids()
                for group, hz in self._groups(self._rates()).items():
                    self.link.send(mavlink.MAVLink_request_data_stream_message(
                        target[0], target[1], group, int(round(hz)), 1 if hz > 0 else 0))
            report.requested_at = time.perf_counter()
            self._publish(report)
            if self._stop.wait(CHECK_AFTER_S):
                return
        if self.settings.trim_streams:
            self._trim(report)               # a stream someone turned on meanwhile
        self._check(report)
        self._publish(report)

    def _groups(self, rates):
        groups = {}
        for name, group in GROUP_OF.items():
            groups[group] = max(groups.get(group, 0), rates[name])
        return groups

    def _request(self, reason):
        with self._lock:
            last = self._report
        if reason == 'reconnected' and last is not None and last.checked and last.method is not None:
            self._refresh(reason, last)
            return
        report = StreamReport(reason=reason, started_at=time.perf_counter())
        rates = self._rates()
        first = self._command(mavlink.MAVLINK_MSG_ID_SYS_STATUS, self._interval_us(rates['SYS_STATUS']))
        if first == 'ACCEPTED':
            report.method = 'SET_MESSAGE_INTERVAL'
            report.results['SYS_STATUS'] = first
            report.requested['SYS_STATUS'] = rates['SYS_STATUS']
            for name in ('BATTERY_STATUS', 'ATTITUDE', 'VFR_HUD'):
                report.requested[name] = rates[name]
                report.results[name] = self._command(getattr(mavlink, 'MAVLINK_MSG_ID_' + name),
                                                     self._interval_us(rates[name]))
            for name in IMU_PRIORITY:         # the best IMU message the vehicle accepts
                result = self._command(getattr(mavlink, 'MAVLINK_MSG_ID_' + name), self._interval_us(rates['IMU']))
                report.results[name] = result
                if result == 'ACCEPTED':
                    report.imu_message = name
                    report.requested[name] = rates['IMU']
                    break
            else:
                report.problems.append('IMU: no IMU message accepted ({})'.format(', '.join(
                    '{} {}'.format(name, report.results[name]) for name in IMU_PRIORITY)))
            servo_hz = getattr(self.settings, 'rate_servo_hz', 0.0)
            if servo_hz > 0:                  # S7 C4: the motor outputs, for the stick -> motor delay
                report.requested['SERVO_OUTPUT_RAW'] = servo_hz
                report.results['SERVO_OUTPUT_RAW'] = self._command(mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW,
                                                                   self._interval_us(servo_hz))
        else:
            report.method = 'REQUEST_DATA_STREAM'
            report.fallback_reason = 'SET_MESSAGE_INTERVAL SYS_STATUS: {}'.format(first)
            target = self.link.target_ids()
            for group, hz in self._groups(rates).items():
                self.link.send(mavlink.MAVLink_request_data_stream_message(
                    target[0], target[1], group, int(round(hz)), 1 if hz > 0 else 0))
            for name in ('SYS_STATUS', 'BATTERY_STATUS', 'ATTITUDE', 'VFR_HUD'):
                report.requested[name] = rates[name]
            report.requested['IMU'] = rates['IMU']
        report.requested_at = time.perf_counter()
        self._publish(report)
        if self.settings.trim_streams:
            if self._stop.wait(TRIM_AFTER_S):
                return
            self._trim(report)
            if self._stop.wait(CHECK_AFTER_S - TRIM_AFTER_S):
                return
            self._trim(report)                 # streams first seen since the first pass
        elif self._stop.wait(CHECK_AFTER_S):
            return
        self._check(report)
        self._publish(report)

    def _trim(self, report):
        needed = set(report.requested) | {report.imu_message}
        done = {text.split(' ')[0] for text in report.trimmed}
        if report.method == 'SET_MESSAGE_INTERVAL':
            rates = self.telemetry.snapshot().rates
            for name in sorted(rates):
                if (name in needed or name in KEEP or name in done or report.method != 'SET_MESSAGE_INTERVAL'
                        or not hasattr(mavlink, 'MAVLINK_MSG_ID_' + name)):
                    continue
                result = self._command(getattr(mavlink, 'MAVLINK_MSG_ID_' + name), -1)
                report.trimmed.append('{} ({})'.format(name, result))
        elif not report.trimmed:
            target = self.link.target_ids()
            for group in UNUSED_GROUPS:
                self.link.send(mavlink.MAVLink_request_data_stream_message(target[0], target[1], group, 0, 0))
                report.trimmed.append(enum_name('MAV_DATA_STREAM', group))

    def _check(self, report):
        if report.method == 'REQUEST_DATA_STREAM':
            imu = self.telemetry.snapshot().imu_source
            hz = report.requested.pop('IMU', None)
            if imu and hz is not None:
                report.requested[imu] = hz
                report.imu_message = imu
            else:
                report.problems.append('IMU: no IMU message arrives')
        for name, hz in report.requested.items():
            times = self.telemetry.times(name, report.requested_at + SETTLE_S)
            measured = (len(times) - 1) / (times[-1] - times[0]) if len(times) >= 2 and times[-1] > times[0] else 0.0
            report.measured[name] = measured
            if hz <= 0:
                continue
            if measured == 0:
                report.problems.append('{}: requested {:g} Hz, none or one arrived in {:.0f} s ({})'.format(
                    name, hz, CHECK_AFTER_S - SETTLE_S, report.results.get(name, report.method)))
            elif rate_off(name, hz, measured):
                report.problems.append('{}: requested {:g} Hz, measured {:.1f} Hz'.format(name, hz, measured))
        report.checked = True
        for text in report.problems:
            log.warning('streams (%s, %s): %s', report.reason, report.method, text)

    def _publish(self, report):
        with self._lock:
            self._report = report
        snapshot = copy.deepcopy(report)          # the worker keeps filling `report`
        for fn in list(self._listeners['report']):
            try:
                fn(snapshot)
            except Exception as exc:          # a consumer's bug must not stop the requests
                self._errors('listener', 'report listener %r failed: %s', fn, exc)
