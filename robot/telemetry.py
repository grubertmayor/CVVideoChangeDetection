"""Telemetry: what the target vehicle reports (battery, attitude, IMU, motion, state), Qt-free.

    telemetry = Telemetry(link)                # subscribes to the link's messages
    snap = telemetry.snapshot()                 # TelemetrySnapshot, thread-safe
    snap.battery_voltage.value, snap.battery_voltage.stale, snap.battery_voltage.age_s
    telemetry.subscribe('reboot', lambda old_boot_s, new_boot_s: ...)
    telemetry.close()

Only the link's target vehicle is read; other sources (another GCS, companions) are ignored.
Every value is a Field (value, unit, updated_at, source_msg, age_s, stale). A field is stale when
older than stale_factor x the expected period of its source message (at least stale_min_s), or
when the link is not CONNECTED / DEGRADED. MAVLink "unknown" sentinels (UINT16_MAX, -1, INT16_MAX,
NaN) give value None. Read-only: nothing is sent to the vehicle here (robot/streams.py asks for
the messages).
"""
import collections
import dataclasses
import logging
import math
import threading
import time

from robot.link import LinkState, _RateLimitedLog, enum_name
from robot.settings import TelemetrySettings

log = logging.getLogger(__name__)

G = 9.80665                       # m/s^2 per g
DEG = 180.0 / math.pi
UINT16_MAX = 65535
INT16_MAX = 32767
REBOOT_BACKSTEP_S = 2.0           # the boot clock going back more than this is a reboot (not reordering)

# IMU source priority: SI units first, then scaled (mG, mrad/s), then raw (units per autopilot)
IMU_PRIORITY = ('HIGHRES_IMU', 'SCALED_IMU', 'SCALED_IMU2', 'SCALED_IMU3', 'RAW_IMU')
BOOT_TIME_MESSAGES = ('SYSTEM_TIME', 'ATTITUDE')
CELL_RANGE_V = (1.0, 5.0)         # a BATTERY_STATUS voltage in this range is one cell, not the pack
CELL_FULL_V = 4.25                # cell count estimate: ceil(pack V / this)
LIVE_STATES = (LinkState.CONNECTED, LinkState.DEGRADED)
LEVELS = ('ok', 'low', 'critical')

EVENTS = ('reboot',)


@dataclasses.dataclass(frozen=True)
class Field:
    value: object = None
    unit: str = ''
    updated_at: float = None      # time.perf_counter() of the message it came from
    source_msg: str = None
    age_s: float = None
    stale: bool = True

    @property
    def known(self):
        return self.value is not None


MISSING = Field()


@dataclasses.dataclass(frozen=True)
class TelemetrySnapshot:
    link_state: LinkState = LinkState.DISCONNECTED
    # battery
    battery_voltage: Field = MISSING           # V, pack
    battery_current: Field = MISSING           # A
    battery_remaining: Field = MISSING         # %, the autopilot's own estimate
    battery_consumed: Field = MISSING          # mAh
    battery_cells: Field = MISSING             # count
    battery_cell_min: Field = MISSING          # V (per cell; pack / cells when not reported per cell)
    battery_cell_avg: Field = MISSING          # V
    battery_source: str = None                 # 'BATTERY_STATUS' or 'SYS_STATUS'
    battery_cells_from: str = None             # 'BATTERY_STATUS' (per-cell values), 'setting', 'estimated'
    battery_level: str = None                  # 'ok', 'low', 'critical'; None = unknown (no fresh data)
    # attitude
    roll: Field = MISSING                      # deg
    pitch: Field = MISSING
    yaw: Field = MISSING                       # deg 0..360
    roll_rate: Field = MISSING                 # deg/s
    pitch_rate: Field = MISSING
    yaw_rate: Field = MISSING
    # IMU
    acc: Field = MISSING                       # (x, y, z) m/s^2, or 'raw' units
    gyro: Field = MISSING                      # (x, y, z) deg/s, or 'raw'
    acc_norm: Field = MISSING                  # |a| m/s^2 (9.81 at rest)
    imu_source: str = None
    # motion
    ground_speed: Field = MISSING              # m/s
    heading: Field = MISSING                   # deg 0..360
    # vehicle
    armed: Field = MISSING
    mode: Field = MISSING                      # mode name
    system_status: Field = MISSING             # MAV_STATE name
    time_boot: Field = MISSING                 # s since the autopilot booted
    reboots: int = 0
    rates: dict = dataclasses.field(default_factory=dict)       # message type -> Hz (stats window)

    def fields(self):
        """name -> Field, in display order."""
        return {f.name: getattr(self, f.name) for f in dataclasses.fields(self)
                if isinstance(getattr(self, f.name), Field)}


def _u16(value, scale=1.0):
    return None if value is None or value == UINT16_MAX else value * scale


def _neg1(value, scale=1.0):
    return None if value is None or value == -1 else value * scale


def _finite(value, scale=1.0):
    if value is None or isinstance(value, float) and not math.isfinite(value):
        return None
    return value * scale


def _no_sensor(msg):
    """Every accel and gyro field 0: no such IMU (ArduPilot SITL sends SCALED_IMU3 like that)."""
    return not any((msg.xacc, msg.yacc, msg.zacc, msg.xgyro, msg.ygyro, msg.zgyro))


class Telemetry:
    def __init__(self, link, settings=None):
        self.link = link
        self.settings = (settings or TelemetrySettings()).validate()
        s = self.settings
        self._lock = threading.Lock()
        self._listeners = {name: [] for name in EVENTS}
        self._values = {}                    # name -> (value, unit, t, source)
        self._battery = {}                   # source msg -> (dict, t)
        self._imu = {}                       # msg -> (acc, gyro, unit_acc, unit_gyro, t)
        self._times = collections.defaultdict(collections.deque)   # msg type -> receive times
        self._first_seen = {}
        self._boot = None                    # (boot s, t)
        self._reboots = 0
        self._errors = _RateLimitedLog()
        self.expected_hz = {'HEARTBEAT': 1.0, 'SYS_STATUS': s.rate_sys_status_hz,
                            'BATTERY_STATUS': s.rate_battery_hz, 'ATTITUDE': s.rate_attitude_hz,
                            'VFR_HUD': s.rate_vfr_hud_hz}
        for name in IMU_PRIORITY:
            self.expected_hz[name] = s.rate_imu_hz
        status = link.status()
        self._target = (status.target.sysid, status.target.compid) if status.target else None
        self._profile = status.target.profile if status.target else None
        self._unsubscribe = [link.subscribe('message', self._on_message),
                             link.subscribe('target', self._on_target)]

    def close(self):
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []

    def subscribe(self, event, fn):
        if event not in self._listeners:
            raise ValueError('unknown event {!r}; one of {}'.format(event, ', '.join(EVENTS)))
        self._listeners[event].append(fn)

        def unsubscribe():
            if fn in self._listeners[event]:
                self._listeners[event].remove(fn)
        return unsubscribe

    # -- input ------------------------------------------------------------------------------------
    def _on_target(self, ident):
        with self._lock:
            self._target = (ident.sysid, ident.compid)
            self._profile = ident.profile

    def _on_message(self, msg, now):
        with self._lock:
            if self._target is None or (msg.get_srcSystem(), msg.get_srcComponent()) != self._target:
                return
            mtype = msg.get_type()
            times = self._times[mtype]
            times.append(now)
            self._first_seen.setdefault(mtype, now)
            while times and times[0] < now - self.settings.stats_window_s:
                times.popleft()
            handler = _HANDLERS.get(mtype)
            reboot = handler(self, msg, now) if handler else None
        if reboot is not None:
            for fn in list(self._listeners['reboot']):
                try:
                    fn(*reboot)
                except Exception as exc:          # a consumer's bug must not stop the link thread
                    self._errors('listener', 'reboot listener %r failed: %s', fn, exc)

    def _set(self, name, value, unit, now, source):
        self._values[name] = (value, unit, now, source)

    def _heartbeat(self, msg, now):
        self._set('system_status', enum_name('MAV_STATE', msg.system_status), '', now, 'HEARTBEAT')

    def _sys_status(self, msg, now):
        self._battery['SYS_STATUS'] = (dict(
            voltage=_u16(msg.voltage_battery, 0.001), current=_neg1(msg.current_battery, 0.01),
            remaining=_neg1(msg.battery_remaining), consumed=None, cells_v=None), now)

    def _battery_status(self, msg, now):
        if msg.id != 0:
            return
        raw = [v for v in msg.voltages if v not in (UINT16_MAX,)]
        raw += [v for v in (getattr(msg, 'voltages_ext', None) or ()) if v not in (0, UINT16_MAX)]
        volts = [v / 1000.0 for v in raw]
        cells = volts if volts and all(CELL_RANGE_V[0] <= v <= CELL_RANGE_V[1] for v in volts) else None
        self._battery['BATTERY_STATUS'] = (dict(
            voltage=sum(volts) if volts else None, current=_neg1(msg.current_battery, 0.01),
            remaining=_neg1(msg.battery_remaining), consumed=_neg1(msg.current_consumed),
            cells_v=cells), now)

    def _attitude(self, msg, now):
        for name, value in (('roll', msg.roll), ('pitch', msg.pitch), ('yaw', msg.yaw)):
            deg = _finite(value, DEG)
            if name == 'yaw' and deg is not None:
                deg %= 360.0
            self._set(name, deg, 'deg', now, 'ATTITUDE')
        for name, value in (('roll_rate', msg.rollspeed), ('pitch_rate', msg.pitchspeed),
                            ('yaw_rate', msg.yawspeed)):
            self._set(name, _finite(value, DEG), 'deg/s', now, 'ATTITUDE')
        return self._boot_time(msg.time_boot_ms / 1000.0, now, 'ATTITUDE')

    def _system_time(self, msg, now):
        return self._boot_time(msg.time_boot_ms / 1000.0, now, 'SYSTEM_TIME')

    def _boot_time(self, boot_s, now, source):
        reboot = None
        if self._boot is not None and boot_s < self._boot[0] - REBOOT_BACKSTEP_S:
            self._reboots += 1
            reboot = (self._boot[0], boot_s)
        self._boot = (boot_s, now)
        self._set('time_boot', boot_s, 's', now, source)
        return reboot

    def _scaled_imu(self, msg, now):
        if _no_sensor(msg):
            return
        acc = tuple(v * G / 1000.0 for v in (msg.xacc, msg.yacc, msg.zacc))
        gyro = tuple(v / 1000.0 * DEG for v in (msg.xgyro, msg.ygyro, msg.zgyro))
        self._imu[msg.get_type()] = (acc, gyro, 'm/s2', 'deg/s', now)

    def _highres_imu(self, msg, now):
        acc = tuple(_finite(v) for v in (msg.xacc, msg.yacc, msg.zacc))
        gyro = tuple(_finite(v, DEG) for v in (msg.xgyro, msg.ygyro, msg.zgyro))
        if None in acc or None in gyro:
            return
        self._imu['HIGHRES_IMU'] = (acc, gyro, 'm/s2', 'deg/s', now)

    def _raw_imu(self, msg, now):
        if _no_sensor(msg):
            return
        scale = getattr(self._profile, 'raw_imu_scale', None)
        acc = (msg.xacc, msg.yacc, msg.zacc)
        gyro = (msg.xgyro, msg.ygyro, msg.zgyro)
        if scale:
            acc = tuple(v * scale[0] for v in acc)
            gyro = tuple(v * scale[1] for v in gyro)
            self._imu['RAW_IMU'] = (acc, gyro, 'm/s2', 'deg/s', now)
        else:
            self._imu['RAW_IMU'] = (acc, gyro, 'raw', 'raw', now)

    def _vfr_hud(self, msg, now):
        self._set('ground_speed', _finite(msg.groundspeed), 'm/s', now, 'VFR_HUD')
        heading = msg.heading
        self._set('heading', heading % 360 if heading is not None and heading not in (-1, INT16_MAX) else None,
                  'deg', now, 'VFR_HUD')

    # -- output -----------------------------------------------------------------------------------
    def rate(self, mtype, now=None, window=None):
        """Measured Hz of a message type from the target over `window` s (default the stats window;
        at most the stats window); 0.0 when it stopped, None before any."""
        now = time.perf_counter() if now is None else now
        with self._lock:
            return self._rate(mtype, now, window)

    def times(self, mtype, since):
        """Receive times of a message type from the target since `since` (within the stats window)."""
        with self._lock:
            return [t for t in self._times.get(mtype, ()) if t >= since]

    def _rate(self, mtype, now, window=None):
        window = self.settings.stats_window_s if window is None else min(window, self.settings.stats_window_s)
        times = [t for t in self._times.get(mtype, ()) if t >= now - window]
        if not times:
            return 0.0 if mtype in self._first_seen else None
        span = min(window, now - self._first_seen[mtype])
        return len(times) / span if span > 0.5 else None

    def _stale_after(self, source, now):
        hz = self.expected_hz.get(source) or self._rate(source, now) or 1.0
        return max(self.settings.stale_min_s, self.settings.stale_factor / hz)

    def _field(self, value, unit, t, source, now, live):
        if t is None:
            return Field(None, unit, None, source, None, True)
        age = now - t
        return Field(value, unit, t, source, age, not live or age > self._stale_after(source, now))

    def snapshot(self):
        now = time.perf_counter()
        status = self.link.status()
        live = status.state in LIVE_STATES
        with self._lock:
            out = {name: self._field(v, unit, t, src, now, live) for name, (v, unit, t, src) in self._values.items()}
            out.update(self._battery_fields(now, live))
            out.update(self._imu_fields(now, live))
            rates = {m: self._rate(m, now) for m in self._times}
            reboots = self._reboots
        hb_t = now - status.vehicle_state_age_s if status.vehicle_state_age_s is not None else None
        out['armed'] = Field(status.armed, '', hb_t, 'HEARTBEAT', status.vehicle_state_age_s,
                             status.vehicle_state_stale)
        out['mode'] = Field(status.mode_name, '', hb_t, 'HEARTBEAT', status.vehicle_state_age_s,
                            status.vehicle_state_stale)
        return TelemetrySnapshot(link_state=status.state, reboots=reboots, rates=rates, **out)

    def _battery_fields(self, now, live):
        s = self.settings
        source = None
        for name in ('BATTERY_STATUS', 'SYS_STATUS'):
            entry = self._battery.get(name)
            if entry is not None and now - entry[1] <= self._stale_after(name, now):
                source = name
                break
        if source is None:                   # nothing fresh: the newest one, stale
            entries = [(entry[1], name) for name, entry in self._battery.items()]
            if not entries:
                return {}
            source = max(entries)[1]
        values, t = self._battery[source]

        def field(value, unit):
            return self._field(value, unit, t, source, now, live)
        volts = values['voltage']
        cells_v = values['cells_v']
        if cells_v:
            cells, cells_from = len(cells_v), 'BATTERY_STATUS'
        elif s.battery_cells:
            cells, cells_from = s.battery_cells, 'setting'
        elif volts:
            cells, cells_from = max(1, math.ceil(volts / CELL_FULL_V)), 'estimated'
        else:
            cells, cells_from = None, None
        cell_avg = volts / cells if volts and cells else None
        cell_min = min(cells_v) if cells_v else cell_avg
        out = dict(battery_voltage=field(volts, 'V'), battery_current=field(values['current'], 'A'),
                   battery_remaining=field(values['remaining'], '%'),
                   battery_consumed=field(values['consumed'], 'mAh'), battery_cells=field(cells, ''),
                   battery_cell_min=field(cell_min, 'V'), battery_cell_avg=field(cell_avg, 'V'),
                   battery_source=source, battery_cells_from=cells_from)
        out['battery_level'] = self._level(out['battery_cell_min'], out['battery_remaining'])
        return out

    def _level(self, cell, remaining):
        """'ok' / 'low' / 'critical' by the per-cell voltage, worsened by the autopilot's remaining %;
        None when there is no fresh voltage (stale data never says 'ok')."""
        s = self.settings
        if cell.stale or cell.value is None:
            return None
        level = 0
        if cell.value <= s.battery_cell_crit_v:
            level = 2
        elif cell.value <= s.battery_cell_low_v:
            level = 1
        if not remaining.stale and remaining.value is not None:
            if remaining.value <= s.battery_remaining_crit_pct:
                level = max(level, 2)
            elif remaining.value <= s.battery_remaining_low_pct:
                level = max(level, 1)
        return LEVELS[level]

    def _imu_fields(self, now, live):
        chosen = None
        for name in IMU_PRIORITY:              # the best fresh source, else the newest stale one
            entry = self._imu.get(name)
            if entry is not None and now - entry[4] <= self._stale_after(name, now):
                chosen = name
                break
        if chosen is None:
            if not self._imu:
                return {}
            chosen = max((entry[4], name) for name, entry in self._imu.items())[1]
        acc, gyro, unit_acc, unit_gyro, t = self._imu[chosen]
        norm = math.sqrt(sum(v * v for v in acc)) if unit_acc == 'm/s2' else None
        return dict(acc=self._field(acc, unit_acc, t, chosen, now, live),
                    gyro=self._field(gyro, unit_gyro, t, chosen, now, live),
                    acc_norm=self._field(norm, 'm/s2', t, chosen, now, live), imu_source=chosen)


_HANDLERS = {
    'HEARTBEAT': Telemetry._heartbeat,
    'SYS_STATUS': Telemetry._sys_status,
    'BATTERY_STATUS': Telemetry._battery_status,
    'ATTITUDE': Telemetry._attitude,
    'SYSTEM_TIME': Telemetry._system_time,
    'SCALED_IMU': Telemetry._scaled_imu,
    'SCALED_IMU2': Telemetry._scaled_imu,
    'SCALED_IMU3': Telemetry._scaled_imu,
    'HIGHRES_IMU': Telemetry._highres_imu,
    'RAW_IMU': Telemetry._raw_imu,
    'VFR_HUD': Telemetry._vfr_hud,
}
