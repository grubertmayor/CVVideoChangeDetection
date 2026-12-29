"""Settings of one robot link (robot.link.MavLink) and its telemetry. Defaults live here only.

They are not in params.py / the UI yet: the UI stage registers them in PARAM_SPECS.
"""
import dataclasses
import os

# Transport, chosen strictly (no automatic fallback, the same policy as RTSP TCP/UDP). HOST is always the robot's
# address: the robot is the device behind it, whatever its sysid (S17, robot.chosen_robot):
#   udp        - we write to HOST:PORT from local_port; 'udp_client' is the same with local_port = PORT (one number)
#   udp_listen - PORT is ours; the robot HOST sends to it; we never write first. No HOST: nobody is picked
#   tcp_client - we connect to HOST:PORT (ArduPilot SITL, mavlink-router TCP server)
#   tcp_listen - S17: PORT is ours; the robot HOST dials it, everybody else is closed at once
#   auto       - S17: udp_client, tcp_client and tcp_listen at once (robot.search), PORT is the robot's and ours; the
#                first proven one is used until the link is closed, first_method = the one that worked last time
#   serial     - S9.1: a serial port: HOST = the device (COM5, /dev/ttyACM0), PORT = the baud (0 = not known yet:
#                detected first, robot.autodetect); USB to the autopilot, SiK / RFD telemetry radios
# 'udp' without HOST (an old profile) = udp_listen without an address.
TRANSPORTS = ('auto', 'udp', 'udp_client', 'udp_listen', 'tcp_client', 'tcp_listen', 'serial')
UDP_TRANSPORTS = ('udp', 'udp_client', 'udp_listen')
LISTEN_TRANSPORTS = ('udp_listen', 'tcp_listen')
METHODS = ('udp_client', 'udp_listen', 'tcp_client', 'tcp_listen')
METHOD_TITLES = {'auto': 'Auto', 'udp_client': 'UDP client', 'udp_listen': 'UDP listen', 'tcp_client': 'TCP client',
                 'tcp_listen': 'TCP listen',
                 'serial': 'COM-порт'}          # LinkSettings.method as the window and the journal name it
SERIAL_BAUD_RANGE = (1200, 4000000)
CONTROL_METHODS = ('auto', 'manual_control', 'rc_override')      # S6.7.2
RC_ARM_MODES = ('auto', 'software', 'autopilot', 'force')         # S6.8.5

# pymavlink connection-string prefixes -> transport
PYMAVLINK_PREFIXES = {'udpout': 'udp_client', 'udpin': 'udp_listen', 'udp': 'udp_listen', 'tcp': 'tcp_client'}


def is_loopback(host):
    """An address of this PC itself (127.x.x.x, localhost): a simulator runs next to us."""
    return str(host or '').lower() == 'localhost' or str(host or '').startswith('127.')


@dataclasses.dataclass
class LinkSettings:
    transport: str = 'udp_client'
    host: str = None
    port: int = None
    local_port: int = None
    # our ids: sysid 255 = ArduPilot's MAV_GCS_SYSID default (MANUAL_CONTROL is accepted only from
    # it); component 25 (MAV_COMP_ID_USER1), not Mission Planner's 190 (docs/robot_sim.md)
    gcs_sysid: int = 255
    gcs_compid: int = 25
    target_sysid: int = 0               # only this one behind the address (picked by the user, --sysid); 0 = any
    expected_sysid: int = 0             # S17: which one of several behind the address (an old profile, a remembered
                                        # choice); it filters nothing else
    first_method: str = ''              # S17 'auto': the method that worked last time, tried alone first (4 s)
    # S7 C2: our GCS HEARTBEAT rate. ArduPilot counts HEARTBEAT, MANUAL_CONTROL and RC_CHANNELS_OVERRIDE from
    # SYSID_MYGCS as «GCS seen» (its GCS failsafe, FS_GCS_TIMEOUT); between sticks only the HEARTBEAT does. 2 Hz:
    # 10 chances in the default 5 s instead of 5 (a 1.7 s outage + 18 % loss lose few); ≈ 0.9 kbit/s with headers.
    gcs_heartbeat_hz: float = 2.0
    degraded_after_s: float = 1.5       # vehicle HEARTBEAT age -> DEGRADED
    lost_after_s: float = 3.0           # S7 C1: no message at all from the vehicle this long -> LOST
    no_heartbeat_hint_s: float = 5.0    # no vehicle HEARTBEAT this long after connecting -> a hint
    tcp_connect_timeout_s: float = 3.0
    reconnect_min_s: float = 0.5        # TCP reconnect backoff, doubled up to reconnect_max_s
    reconnect_max_s: float = 1.0        # S12 B6 [ПРИПУЩЕННЯ]: was 5 s (a long outage then cost up to 5 s more)
    # S6.9.2, TCP only (robot1 2026-12-12: an outage left a socket open and silent for 38 s; commands sent meanwhile
    # wait in the TCP buffers and arrive as a burst when it ends). NEW
    tcp_stale_reconnect_s: float = 5.0  # nothing from the vehicle on the open socket this long: close it, reconnect
    # S12 R2: nothing from the vehicle this long on a socket that was heard: try a new connection next to it (the
    # first one with data carries control; after tcp_stale_reconnect_s only new ones). 0 = off. NEW [ПРИПУЩЕННЯ]
    tcp_side_connect_s: float = 2.0
    dscp_ef: bool = False               # S7 C5: mark MAVLink packets DSCP EF (46): a router with QoS sends them first
    tcp_hold_silence_s: float = 1.0     # nothing from the vehicle this long: one neutral, then no stick commands
    timesync_interval_s: float = 2.0    # RTT probe (TIMESYNC request)
    stats_window_s: float = 10.0        # "last N s" figures in LinkStatus
    command_timeout_s: float = 1.5      # per COMMAND_LONG attempt
    command_attempts: int = 3

    bind_host: str = '0.0.0.0'

    def __post_init__(self):
        udp = self.transport == 'udp'
        if self.host is None:
            self.host = '' if udp else '127.0.0.1'
        if self.transport in LISTEN_TRANSPORTS and self.host in ('0.0.0.0', '*'):
            self.host = ''
        if self.port is None:
            self.port = 0 if udp and not self.host else 14550
        if self.local_port is None:
            if self.transport in LISTEN_TRANSPORTS:
                self.local_port = self.port
            elif self.transport in ('udp_client', 'auto'):      # one number; a simulator on this PC already holds it
                self.local_port = 0 if is_loopback(self.host) else self.port
            else:
                self.local_port = 14550 if udp else 0
        if self.transport == 'udp_client':
            self.transport = 'udp'

    @property
    def heartbeat_interval_s(self):
        """Seconds between our GCS HEARTBEATs (from gcs_heartbeat_hz)."""
        return 1.0 / self.gcs_heartbeat_hz

    def validate(self):
        """Raise ValueError naming the first bad field."""
        if self.transport not in TRANSPORTS:
            raise ValueError('transport must be one of {}, got {!r}'.format(', '.join(TRANSPORTS), self.transport))
        if self.transport == 'udp' and (not self.local_port and not is_loopback(self.host)
                                        or bool(self.host) != bool(self.port)):
            raise ValueError('UDP: вкажіть локальний порт і, за потреби, адресу разом з портом')
        if not self.host and self.transport not in ('udp', *LISTEN_TRANSPORTS):
            raise ValueError('host is empty' if self.transport != 'serial' else 'serial: the port name is empty')
        if self.transport == 'serial' and self.host.isdigit():
            raise ValueError('serial: the port name first (COM5, /dev/ttyACM0), then the baud; got {!r}'.format(self.host))
        if self.transport == 'serial' and self.port and not SERIAL_BAUD_RANGE[0] <= self.port <= SERIAL_BAUD_RANGE[1]:
            raise ValueError('serial baud must be {}..{} (0 = detect), got {}'.format(*SERIAL_BAUD_RANGE, self.port))
        for name in ('port', 'local_port'):
            if name == 'port' and self.transport == 'serial':
                continue                    # the baud, checked above
            value = getattr(self, name)
            if not 0 <= value <= 65535 or (name == 'port' and value == 0 and self.transport != 'udp'):
                raise ValueError('{} must be 1..65535, got {}'.format(name, value))
        if self.first_method and self.first_method not in METHODS:
            raise ValueError('first_method must be one of {}, got {!r}'.format(', '.join(METHODS), self.first_method))
        for name in ('gcs_sysid', 'gcs_compid'):
            if not 1 <= getattr(self, name) <= 255:
                raise ValueError('{} must be 1..255, got {}'.format(name, getattr(self, name)))
        for name in ('target_sysid', 'expected_sysid'):
            if not 0 <= getattr(self, name) <= 255:
                raise ValueError('{} must be 0..255, got {}'.format(name, getattr(self, name)))
        if not 0 < self.degraded_after_s < self.lost_after_s:
            raise ValueError('need 0 < degraded_after_s < lost_after_s, got {} / {}'.format(
                self.degraded_after_s, self.lost_after_s))
        if not 0 < self.reconnect_min_s <= self.reconnect_max_s:
            raise ValueError('need 0 < reconnect_min_s <= reconnect_max_s')
        if not 0.5 <= self.gcs_heartbeat_hz <= 10:
            raise ValueError('gcs_heartbeat_hz must be 0.5..10, got {}'.format(self.gcs_heartbeat_hz))
        for name in ('no_heartbeat_hint_s', 'tcp_connect_timeout_s', 'timesync_interval_s',
                     'stats_window_s', 'command_timeout_s'):
            if getattr(self, name) <= 0:
                raise ValueError('{} must be > 0'.format(name))
        if self.command_attempts < 1:
            raise ValueError('command_attempts must be >= 1')
        if not 0 <= self.tcp_stale_reconnect_s <= 600:
            raise ValueError('tcp_stale_reconnect_s must be 0..600 s (0 = off), got {}'.format(self.tcp_stale_reconnect_s))
        if not 0 <= self.tcp_side_connect_s <= 60:
            raise ValueError('tcp_side_connect_s must be 0..60 s (0 = off), got {}'.format(self.tcp_side_connect_s))
        if not 0 <= self.tcp_hold_silence_s <= 10:
            raise ValueError('tcp_hold_silence_s must be 0..10 s (0 = off), got {}'.format(self.tcp_hold_silence_s))
        return self

    @property
    def address(self):
        # Preserve v1 address keys for cached identities and wheel mappings.
        if self.transport in (*UDP_TRANSPORTS, *LISTEN_TRANSPORTS) and not self.host:
            return '{}:{}'.format(self.bind_host, self.local_port)
        return '{}:{}'.format(self.host, self.port)

    @property
    def method(self):
        """How the link works: 'udp_client' (we write to the robot), 'udp_listen', 'tcp_client', 'tcp_listen',
        'serial', or 'auto' as long as it is not known."""
        if self.transport == 'udp':
            return 'udp_client' if self.host else 'udp_listen'
        return self.transport

    @property
    def search_methods(self):
        """What a search tries at once: Auto all of them (without a local port nobody can dial us), a type itself."""
        if self.transport != 'auto':
            return (self.method,)
        return ('udp_client', 'tcp_client', *(('tcp_listen',) if self.local_port else ()))

    def for_method(self, method):
        """S17: these settings as the explicit type `method` (Auto tries several; a found one is then fixed)."""
        listen = method in LISTEN_TRANSPORTS
        local = self.local_port if self.transport != 'tcp_client' else self.port
        return dataclasses.replace(self, transport='udp' if method == 'udp_client' else method,
                                   port=(local or self.port) if listen else self.port,
                                   local_port=local if listen or method == 'udp_client' else 0)

    @property
    def device(self):
        """S9.1 serial: the port name (COM5, /dev/ttyACM0); None for network transports."""
        return self.host if self.transport == 'serial' else None

    @property
    def baud(self):
        """S9.1 serial: the baud (0 = not known yet); None for network transports."""
        return self.port if self.transport == 'serial' else None


@dataclasses.dataclass
class AutodetectSettings:
    """S9.2: robot.autodetect (HOST PORT / serial typed: the program finds UDP, TCP or serial)."""
    timeout_s: float = 6.0              # all network probes together
    settle_s: float = 1.5               # after the first answer: how long the other probes may still answer
    serial_listen_s: float = 1.5        # per baud, listening only
    redetect_hint_s: float = 10.0       # a detected profile that cannot connect this long: «robot_profile detect»

    def validate(self):
        if not 2 <= self.timeout_s <= 30:
            raise ValueError('timeout_s must be 2..30 s, got {}'.format(self.timeout_s))
        if not 0 <= self.settle_s <= 5:
            raise ValueError('settle_s must be 0..5 s, got {}'.format(self.settle_s))
        if not 0.5 <= self.serial_listen_s <= 5:
            raise ValueError('serial_listen_s must be 0.5..5 s, got {}'.format(self.serial_listen_s))
        if not 0 <= self.redetect_hint_s <= 120:
            raise ValueError('redetect_hint_s must be 0..120 s (0 = off), got {}'.format(self.redetect_hint_s))
        return self


AUTODETECT_TOOLTIPS = {
    'timeout_s': '[NEW] Загальний час пошуку UDP і TCP за введеною адресою. Більше часу дає змогу знайти '
                 'повільного робота, менше скорочує очікування. Діапазон 2..30 с, 6 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'settle_s': '[NEW] Після відповіді UDP чекаємо на інші результати. Більше — повніша таблиця, менше — '
                'швидше завершення. За наявності обох вибираємо UDP. Діапазон 0..5 с, 1.5 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'serial_listen_s': 'NEW. Скільки секунд слухати COM-порт на кожній швидкості (бод), нічого не надсилаючи. HEARTBEAT '
                       'приходить раз на секунду: менше 1 с може його пропустити; більше — повільніше перебір '
                       'швидкостей (6 швидкостей × це значення). Діапазон 0.5..5 с, 1.5 с (за замовчуванням).',
    'redetect_hint_s': 'NEW. Якщо профіль, визначений автоматично, не підключився за стільки секунд, програма один '
                       'раз підкаже «можливо, змінилась мережа: pixi run robot_profile detect НАЗВА». Транспорт сама не '
                       'змінює. Більше — менше хибних підказок на повільному зв’язку; 0 — не підказувати. Діапазон '
                       '0..120 с, 10 с (за замовчуванням). [ПРИПУЩЕННЯ]',
}


@dataclasses.dataclass
class TelemetrySettings:
    """robot.telemetry / robot.streams: what we ask the vehicle for and how old a value may be."""
    rate_sys_status_hz: float = 1.0     # requested rates (robot/streams.py); also the expected periods
    rate_battery_hz: float = 1.0        # BATTERY_STATUS
    rate_attitude_hz: float = 10.0
    rate_imu_hz: float = 5.0            # the IMU message (HIGHRES_IMU / SCALED_IMU* / RAW_IMU)
    rate_vfr_hud_hz: float = 2.0
    rate_servo_hz: float = 5.0          # S7 C4: SERVO_OUTPUT_RAW (the motor outputs: stick -> motor delay); 0 = off
    trim_streams: bool = True           # turn off, on our channel only, the autopilot's streams we do not use
                                        # (on by default: SITL 1616 -> 1030 B/s, another GCS unaffected)
    battery_cells: int = 0              # 0 = per-cell values from BATTERY_STATUS, else ceil(V / 4.25)
    battery_cell_low_v: float = 3.5
    battery_cell_crit_v: float = 3.3
    battery_remaining_low_pct: float = 20.0     # the autopilot's own remaining %: worsens the level
    battery_remaining_crit_pct: float = 10.0
    battery_hysteresis_v: float = 0.05  # S5.3 warnings: per cell above the threshold to go back up. NEW
    battery_hold_s: float = 3.0         # S5.3 warnings: a level must hold this long. NEW
    stale_factor: float = 3.0           # a value is stale after this many expected periods of its message
    stale_min_s: float = 1.5            # ... and never sooner than this
    stats_window_s: float = 10.0        # measured message rates

    RATES = ('rate_sys_status_hz', 'rate_battery_hz', 'rate_attitude_hz', 'rate_imu_hz', 'rate_vfr_hud_hz')

    def validate(self):
        if not 0 <= self.rate_servo_hz <= 20:
            raise ValueError('rate_servo_hz must be 0..20 Hz, got {}'.format(self.rate_servo_hz))
        for name in self.RATES:
            if not 0 <= getattr(self, name) <= 50:
                raise ValueError('{} must be 0..50 Hz, got {}'.format(name, getattr(self, name)))
        if not 0 <= self.battery_cells <= 24:
            raise ValueError('battery_cells must be 0..24, got {}'.format(self.battery_cells))
        if not 0 < self.battery_cell_crit_v < self.battery_cell_low_v <= 4.5:
            raise ValueError('need 0 < battery_cell_crit_v < battery_cell_low_v <= 4.5, got {} / {}'.format(
                self.battery_cell_crit_v, self.battery_cell_low_v))
        if not 0 <= self.battery_remaining_crit_pct <= self.battery_remaining_low_pct <= 100:
            raise ValueError('need 0 <= battery_remaining_crit_pct <= battery_remaining_low_pct <= 100')
        if not 0 <= self.battery_hysteresis_v <= 0.5:
            raise ValueError('battery_hysteresis_v must be 0..0.5 V, got {}'.format(self.battery_hysteresis_v))
        if not 0 <= self.battery_hold_s <= 60:
            raise ValueError('battery_hold_s must be 0..60 s, got {}'.format(self.battery_hold_s))
        if self.stale_factor < 1 or self.stale_min_s <= 0 or self.stats_window_s <= 0:
            raise ValueError('need stale_factor >= 1, stale_min_s > 0, stats_window_s > 0')
        return self


# a tool that keeps a journal file writes here (S6.10.9: {date} YYYY-MM-DD and {time} HH-MM-SS of the run's start,
# {robot} = the profile name or sysidN; a file per run, never appended to: robot.run_files)
# FRAMEGUARD_RUNS_DIR (robot.run_files): the same folder for the run's journal (tests: never the user's logs/robot)
DEFAULT_JOURNAL_FILE = (os.environ.get('FRAMEGUARD_RUNS_DIR', '').replace('\\', '/').rstrip('/') or 'logs/robot') \
    + '/{date}_{time}_{robot}.jsonl'


@dataclasses.dataclass
class JournalSettings:
    """robot.journal: the operator's event journal."""
    journal_size: int = 1000            # entries kept in memory (ring buffer)
    journal_file: str = ''              # JSON Lines path with {date} / {time} / {robot}; '' = no file

    def validate(self):
        if not 10 <= self.journal_size <= 100000:
            raise ValueError('journal_size must be 10..100000, got {}'.format(self.journal_size))
        try:
            self.journal_file.format(date='d', time='t', robot='r')
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError('journal_file: only {{date}}, {{time}} and {{robot}} placeholders, got {!r} ({})'.format(
                self.journal_file, exc)) from None
        return self


@dataclasses.dataclass
class JoystickSettings:
    """robot.joystick / robot.control_input: the TX12 (or any game controller) as a ControlInput stream."""
    joystick_device: str = ''           # name (part of it) or SDL GUID; '' = the first device
    joystick_poll_hz: float = 100.0     # reads per second, on the poll thread
    joystick_disconnect_s: float = 0.5  # no successful read this long = disconnected (neutral output)
    joystick_rescan_s: float = 0.5      # while disconnected: how often to look for the device again
    dead_zone: float = 0.05             # analog functions: |input| below this is 0 (per-function override)
    expo: float = 0.0                   # 0 linear .. 1 cubic: finer control near the centre
    deadman_required: bool = False      # throttle only while a mapped dead-man is held (off: self-centring gimbals)
    throttle_scale: float = 1.0         # max |throttle| sent (stage 4)
    steering_scale: float = 1.0         # max |steering|
    expo_max: float = 0.8               # S4.6.5: expo with the smoothing slider (S1) at the top; bottom = 0
    expo_throttle_factor: float = 1.0   # the slider's expo x this for throttle
    expo_steering_factor: float = 1.0   # ... and x this for steering
    expo_levels: tuple = (0.0, 0.4, 0.8)  # S4.6.7: expo of the SB levels off / medium / strong (x the factors)
    joystick_mapping_dir: str = ''      # where joystick_<GUID>.json mappings live; '' = default_robot_settings_dir()

    def validate(self):
        if not 10 <= self.joystick_poll_hz <= 1000:
            raise ValueError('joystick_poll_hz must be 10..1000, got {}'.format(self.joystick_poll_hz))
        if not 0.05 <= self.joystick_disconnect_s <= 5:
            raise ValueError('joystick_disconnect_s must be 0.05..5, got {}'.format(self.joystick_disconnect_s))
        if not 0.05 <= self.joystick_rescan_s <= 10:
            raise ValueError('joystick_rescan_s must be 0.05..10, got {}'.format(self.joystick_rescan_s))
        if not 0 <= self.dead_zone <= 0.5:
            raise ValueError('dead_zone must be 0..0.5, got {}'.format(self.dead_zone))
        if not 0 <= self.expo <= 1:
            raise ValueError('expo must be 0..1, got {}'.format(self.expo))
        for name in ('throttle_scale', 'steering_scale'):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError('{} must be > 0 and <= 1, got {}'.format(name, getattr(self, name)))
        for name in ('expo_max', 'expo_throttle_factor', 'expo_steering_factor'):
            if not 0 <= getattr(self, name) <= 1:
                raise ValueError('{} must be 0..1, got {}'.format(name, getattr(self, name)))
        try:
            levels = tuple(float(v) for v in self.expo_levels)
        except (TypeError, ValueError):
            raise ValueError('expo_levels must be 3 numbers, got {!r}'.format(self.expo_levels)) from None
        if len(levels) != 3 or not all(0 <= v <= 1 for v in levels):
            raise ValueError('expo_levels must be 3 values (off, medium, strong), each 0..1, got {}'.format(
                list(self.expo_levels)))
        self.expo_levels = levels
        return self

    def mapping_dir(self):
        return self.joystick_mapping_dir or default_robot_settings_dir()


@dataclasses.dataclass
class TeleopSettings:
    """robot.teleop: the MANUAL_CONTROL send loop, arm / disarm (MANUAL set on ARM; DISARM is the stop). NEW.
    S4.6.2 removed mode_mismatch_warn (no mode switch any more); S4.6.3 removed estop_force_disarm (every
    DISARM is sent with the force magic 21196)."""
    control_rate_hz: float = 40.0       # MANUAL_CONTROL per second, own thread, monotonic schedule (S12 T2: was 25)
    neutral_on_loss_s: float = 0.5      # joystick lost: neutral this long, then silence (robot timeout takes over)
    our_command_window_s: float = 2.0   # a mode / arm change this soon after our command is "нашою командою"
    reverse_steering: str = 'camera'    # S4.6.4: steering with REVERSE on: camera | mirror (profiles.reverse_output)
    throttle_slew_per_s: float = 0.0    # S4.6.5: max rise of |throttle| per second (0 = off); towards 0: never limited
    steering_slew_per_s: float = 0.0    # the same for steering
    control_method: str = 'auto'        # S6.7.2: auto | manual_control | rc_override (robot.rc_override.choose_plan)
    arm_force: bool = False             # S6.7.3: ARM with the force magic 21196 (bypasses the pre-arm checks)
    rc_arm: str = 'auto'                # S6.8.5: ARM for rc_override: auto | software | autopilot | force

    def validate(self):
        if not 10 <= self.control_rate_hz <= 50:
            raise ValueError('control_rate_hz must be 10..50, got {}'.format(self.control_rate_hz))
        if not 0 <= self.neutral_on_loss_s <= 5:
            raise ValueError('neutral_on_loss_s must be 0..5, got {}'.format(self.neutral_on_loss_s))
        if not 0.5 <= self.our_command_window_s <= 10:
            raise ValueError('our_command_window_s must be 0.5..10, got {}'.format(self.our_command_window_s))
        for name in ('throttle_slew_per_s', 'steering_slew_per_s'):
            if not 0 <= getattr(self, name) <= 20:
                raise ValueError('{} must be 0..20, got {}'.format(name, getattr(self, name)))
        if self.reverse_steering not in ('camera', 'mirror'):
            raise ValueError("reverse_steering must be 'camera' or 'mirror', got {!r}".format(self.reverse_steering))
        if self.rc_arm not in RC_ARM_MODES:
            raise ValueError('rc_arm must be one of {}, got {!r}'.format(', '.join(RC_ARM_MODES), self.rc_arm))
        if self.control_method not in CONTROL_METHODS:
            raise ValueError('control_method must be one of {}, got {!r}'.format(', '.join(CONTROL_METHODS),
                                                                                 self.control_method))
        return self


@dataclasses.dataclass
class LinkQualitySettings:
    """robot.link_quality (S6.4): the link grade good / poor / bad for the operator. NEW. Thresholds: a metric at
    or above *_poor is poor, at or above *_bad is bad; calibrated on the S6.1 profiles (docs/robot_sim.md)."""
    quality_silence_poor_s: float = 0.3      # no message of the vehicle for this long (an outage: fast)
    quality_silence_bad_s: float = 0.5
    quality_hb_poor_s: float = 1.5           # vehicle HEARTBEAT age (link DEGRADED / LOST)
    quality_hb_bad_s: float = 3.0
    quality_loss_poor: float = 0.05          # loss over the last 10 s, share
    quality_loss_bad: float = 0.15
    quality_rtt_poor_s: float = 0.6         # RTT median, last 10 s
    quality_rtt_bad_s: float = 1.5
    quality_rtt95_poor_s: float = 1.0        # RTT p95, last 10 s
    quality_rtt95_bad_s: float = 2.5
    quality_gap_poor_s: float = 1.0          # longest gap between vehicle messages, last 10 s
    quality_gap_bad_s: float = 2.5
    quality_cmd_age_poor_s: float = 0.4      # estimated command age at the robot (RTT / 2 + half a period)
    quality_cmd_age_bad_s: float = 1.0
    quality_hysteresis: float = 0.2          # a metric leaves a level only this share below its threshold
    quality_worse_hold_s: float = 0.2        # a worse grade is shown after this long
    quality_better_hold_s: float = 3.0       # a better grade after this long

    PAIRS = ('quality_silence', 'quality_hb', 'quality_loss', 'quality_rtt', 'quality_rtt95', 'quality_gap',
             'quality_cmd_age')

    def validate(self):
        for prefix in self.PAIRS:
            poor, bad = self.threshold(prefix, 'poor'), self.threshold(prefix, 'bad')
            limit = 1.0 if prefix == 'quality_loss' else 60.0
            if not 0 < poor < bad <= limit:
                raise ValueError('need 0 < {0}_poor < {0}_bad <= {1}, got {2} / {3}'.format(prefix, limit, poor, bad))
        if not 0 <= self.quality_hysteresis < 1:
            raise ValueError('quality_hysteresis must be 0..1 (not 1), got {}'.format(self.quality_hysteresis))
        for name in ('quality_worse_hold_s', 'quality_better_hold_s'):
            if not 0 <= getattr(self, name) <= 30:
                raise ValueError('{} must be 0..30 s, got {}'.format(name, getattr(self, name)))
        return self

    def threshold(self, prefix, level):
        return getattr(self, '{}_{}{}'.format(prefix, level, '' if prefix == 'quality_loss' else '_s'))


# S6.4 link quality: what it does, effect, range, default, units; [ПРИПУЩЕННЯ] = not measured on a real link
LINK_QUALITY_TOOLTIPS = {
    'quality_silence_poor_s': 'NEW. Якість зв’язку: скільки секунд без жодного повідомлення робота — «поганий». '
                              'Більше — менше тривог від коротких пауз, але обрив видно пізніше. Діапазон 0..60 с '
                              '(менше за поріг «дуже поганий»), 0.3 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_silence_bad_s': 'NEW. Якість зв’язку: скільки секунд без жодного повідомлення робота — «дуже поганий» '
                             '(обрив). Разом із затримкою погіршення визначає, як швидко видно обрив (типово < 1 с). '
                             'Більше — пізніше, менше — хибні тривоги на джитері. Діапазон 0..60 с, 0.5 с (за замовчуванням).',
    'quality_hb_poor_s': 'NEW. Якість зв’язку: вік останнього HEARTBEAT робота, з якого зв’язок «поганий» (як стан '
                         'DEGRADED). Діапазон 0..60 с, 1.5 с (за замовчуванням).',
    'quality_hb_bad_s': 'NEW. Якість зв’язку: вік HEARTBEAT робота, з якого зв’язок «дуже поганий» (як LOST). '
                        'Діапазон 0..60 с, 3 с (за замовчуванням).',
    'quality_loss_poor': 'NEW. Якість зв’язку: частка втрачених пакетів робота за 10 с, з якої зв’язок «поганий». '
                         'Більше — терпимо більше втрат без попередження. Діапазон 0..1, 0.05 (за замовчуванням) (5 %). '
                         '[ПРИПУЩЕННЯ]',
    'quality_loss_bad': 'NEW. Якість зв’язку: частка втрат за 10 с, з якої зв’язок «дуже поганий». Діапазон 0..1, '
                        '0.15 (за замовчуванням) (15 %). [ПРИПУЩЕННЯ]',
    'quality_rtt_poor_s': 'NEW. Якість зв’язку: медіана часу туди-назад (RTT) за 10 с, з якої зв’язок «поганий»: '
                          'робот отримує команду ~RTT / 2 після руху стіка. Більше — пізніше попередження. '
                          'Діапазон 0..60 с, 0.6 с (за замовчуванням) (600 мс). [ПРИПУЩЕННЯ]',
    'quality_rtt_bad_s': 'NEW. Якість зв’язку: медіана RTT, з якої зв’язок «дуже поганий». Діапазон 0..60 с, '
                         '1.5 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_rtt95_poor_s': 'NEW. Якість зв’язку: 95-й перцентиль RTT за 10 с (рідкі великі затримки), з якого '
                            'зв’язок «поганий». Діапазон 0..60 с, 1.0 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_rtt95_bad_s': 'NEW. Якість зв’язку: 95-й перцентиль RTT, з якого зв’язок «дуже поганий». Діапазон '
                           '0..60 с, 2.5 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_gap_poor_s': 'NEW. Якість зв’язку: найдовша пауза між повідомленнями робота за останні 10 с, з якої '
                          'зв’язок «поганий» (недавній обрив тримає оцінку ще 10 с). Діапазон 0..60 с, 1 с (за замовчуванням). '
                          '[ПРИПУЩЕННЯ]',
    'quality_gap_bad_s': 'NEW. Якість зв’язку: найдовша пауза за 10 с, з якої зв’язок «дуже поганий». Діапазон '
                         '0..60 с, 2.5 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_cmd_age_poor_s': 'NEW. Якість зв’язку: оцінений вік команди на роботі (RTT / 2 + пів періоду '
                              'надсилання; UDP), з якого зв’язок «поганий». Більше — терпимо більшу затримку '
                              'керування. Діапазон 0..60 с, 0.4 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_cmd_age_bad_s': 'NEW. Якість зв’язку: оцінений вік команди на роботі, з якого зв’язок «дуже поганий». '
                             'Діапазон 0..60 с, 1.0 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_hysteresis': 'NEW. Якість зв’язку: показник повертається на кращий рівень, лише коли він на цю частку '
                          'нижче порогу (0.2 = на 20 %). Більше — менше миготіння біля порогу, але оцінка пізніше '
                          'покращується. Діапазон 0..1 (не 1), 0.2 (за замовчуванням). [ПРИПУЩЕННЯ]',
    'quality_worse_hold_s': 'NEW. Якість зв’язку: скільки секунд гірша оцінка має триматися, перш ніж її покаже '
                            'статус і запише журнал. Більше — менше миготіння, але обрив видно пізніше. Діапазон '
                            '0..30 с, 0.2 с (за замовчуванням).',
    'quality_better_hold_s': 'NEW. Якість зв’язку: скільки секунд краща оцінка має триматися, перш ніж її покаже '
                             'статус і запише журнал. Більше — менше миготіння «добрий ↔ поганий». Діапазон 0..30 с, '
                             '3 с (за замовчуванням). [ПРИПУЩЕННЯ]',
}


# S6.9.2 link settings (the older LinkSettings keys predate the tooltip rule; the UI stage adds them)
LINK_TOOLTIPS = {
    'tcp_stale_reconnect_s': 'NEW. Лише TCP: якщо від робота нічого не надходить стільки секунд на відкритому '
                             'з’єднанні (зв’язок LOST або сервер робота «завис»), програма сама закриває з’єднання '
                             '(разом зі старими командами в ньому) і перепідключається з паузою, як після розриву. '
                             'Менше — швидше вихід із «завислого» з’єднання, але частіші перепідключення на поганому '
                             'зв’язку; більше — довше чекаємо, що старе з’єднання оживе; 0 — вимкнено. Діапазон '
                             '0..600 с, 5 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'tcp_side_connect_s': 'NEW. Лише TCP: якщо від робота, який уже відповідав на цьому з’єднанні, нічого не '
                          'надходить стільки секунд, програма пробує нове з’єднання поруч зі старим (раз на 1 с, '
                          'кожне живе 2 с без даних). Перше, яким прийдуть дані від робота, далі несе керування; '
                          'інше закривається разом зі старими командами в ньому. Команди завжди йдуть лише одним '
                          'з’єднанням. Старе все одно закривається через «перепідключення без даних», далі лише нові '
                          'спроби, без паузи. Менше — швидше після '
                          'обриву, але більше зайвих спроб на звичних паузах (до 1.7 с); 0 — вимкнено (як раніше). '
                          'Діапазон 0..60 с, 2 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'tcp_hold_silence_s': 'NEW. Лише TCP: якщо від робота нічого не надходить стільки секунд, програма надсилає '
                          'одну нейтраль (trim) і припиняє надсилати команди стіків, доки робот знову не озветься; '
                          'так команди не накопичуються в TCP і не приходять пачкою після обриву. Менше — менше '
                          'старих команд після короткого обриву, але коротка тиша посеред їзди зупинить робота; '
                          'більше — навпаки. Діапазон 0..10 с, 1.0 с (за замовчуванням) (S6.10.8, було 0.7: найдовша тиша в '
                          'нормальній їзді robot1 2026-12-12 — 0.58 с, 1.0 дає більший запас над нею; робот сам іде в '
                          'trim через RC_FS_TIMEOUT 1 с); 0 — вимкнено. '
                          'Не менше двох звичайних інтервалів між повідомленнями робота (робот лише з HEARTBEAT '
                          '1 Гц: 2 с).',
}


# S5.3 battery warnings (the older TelemetrySettings keys predate the tooltip rule; the UI stage adds them)
TELEMETRY_TOOLTIPS = {
    'battery_hysteresis_v': 'NEW. Попередження про батарею: на скільки вольт на банку напруга має піднятися вище '
                            'порогу (battery_cell_low_v / battery_cell_crit_v), щоб рівень повернувся вгору '
                            '(«заряд відновився»). Більше — менше хибних «відновився» після просідання під газом, '
                            'але пізніше; 0 — без гістерезису. Діапазон 0..0.5 В, 0.05 В (за замовчуванням). [ПРИПУЩЕННЯ]',
    'battery_hold_s': 'NEW. Попередження про батарею: скільки секунд новий рівень (низька / критична / відновився) '
                      'має триматися, перш ніж його покаже статус і запише журнал. Більше — менше миготіння від '
                      'просідання напруги під газом, але попередження приходить пізніше; 0 — одразу. Діапазон '
                      '0..60 с, 3 с (за замовчуванням). Дій на роботі немає, тільки попередження. [ПРИПУЩЕННЯ]',
}

# tooltips for the UI stage (PARAM_SPECS later): what it does, effect, range, default, units; all NEW
TELEOP_TOOLTIPS = {
    'control_rate_hz': 'NEW. Частота надсилання MANUAL_CONTROL роботу, Гц. Більше — плавніше керування і менша '
                       'затримка реакції, але більше трафіку; менше — керування ривками, при втратах пакетів '
                       'робот швидше спрацює за власним таймаутом. Діапазон 10..50; за замовчуванням UDP 40 Гц, TCP 25 Гц (до S12 '
                       'скрізь 25). Стенд S12: по UDP 40 Гц дало вік команди на роботі p50 на 10 мс менший при поганому '
                       'Starlink і не гірший на інших каналах, ціною 7.8 кбіт/с вгору замість 5; по TCP частіші команди '
                       'стають у чергу за втраченими (вік p50 3.6-5.1 с проти 0.9-2.9 с), тому там 25 Гц.',
    'neutral_on_loss_s': 'NEW. Скільки секунд після відключення пульта надсилати нейтраль (газ 0, кермо 0), потім '
                         'замовкнути, щоб спрацював таймаут робота (RC_OVERRIDE_TIME). Поки робот озброєний (або '
                         'це невідомо), тиші немає: нейтраль іде далі, щоб failsafe робота не роззброїв його (S9.0). '
                         'Більше — довше тримаємо робота в нейтралі; 0 — одразу тиша (для роззброєного робота). '
                         'Діапазон 0..5 с, 0.5 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'our_command_window_s': 'NEW. Зміна режиму / озброєння в цей час після нашої команди записується в журнал як '
                            '«нашою командою», пізніша — «змінено не нами». Більше — менше хибних «не нами» при '
                            'повільному зв’язку, але чужу зміну можна прийняти за свою. Діапазон 0.5..10 с, '
                            '2 с (за замовчуванням). [ПРИПУЩЕННЯ]',
    'reverse_steering': 'NEW. Кермо в режимі РЕВЕРС (їдемо туди, куди дивиться задня камера; газ інвертується). '
                        'camera — лівий стік вправо повертає картинку задньої камери вправо, і на місці, і в русі '
                        '(для ArduPilot кермо інвертується, коли робот їде назад, бо автопілот сам міняє напрям '
                        'повороту; потрібен PILOT_STEER_TYPE 0 або 2; газ назад менше 10 % повного ходу — після '
                        'throttle_scale — надсилається як 0, а знак керма змінюється на цій межі, як і в самого '
                        'автопілота). mirror — знак керма просто інвертується '
                        '(у русі картинка повертає в протилежний бік). Значення: camera | mirror, camera (за замовчуванням).',
    'throttle_slew_per_s': 'NEW. Наскільки швидко може зростати газ, частка повного ходу за секунду: 2.0 — від 0 до '
                           'повного за 0.5 с. Менше — плавніший розгін, але повільніша реакція; 0 — вимкнено. '
                           'Обмежується лише зростання: до нуля (гальмування, відпущений стік) — завжди одразу. '
                           'Діапазон 0..20 /с, 0 (за замовчуванням) (вимкнено). [ПРИПУЩЕННЯ]',
    'control_method': 'NEW. Як керувати роботом (S6.7.2). auto — за конфігурацією, прочитаною з робота: виходи моторів '
                      'з функціями ровера → MANUAL_CONTROL; прохідні канали RC (RCINn, RCINnScaled, RCPassThru) → '
                      'RC_CHANNELS_OVERRIDE на цих каналах; нічого не знайдено → керування заблоковане до перевірки '
                      'на підставці (pixi run robot_setup). manual_control — завжди MANUAL_CONTROL (контракт S5). '
                      'rc_override — завжди RC override за збереженим мапінгом або припущенням. Значення: auto | '
                      'manual_control | rc_override, auto (за замовчуванням).',
    'arm_force': 'NEW. Примусовий ARM (S6.7.3): ARM автопілота з «магічним» значенням 21196, яке обходить його '
                 'перевірки перед ARM (pre-arm: калібрування, батарея, радіо…). Лише для способу manual_control; у '
                 'журнал пишеться попередження зі списком проблем, які обходимо. Увімкнено — робот можна озброїти з '
                 'несправним датчиком; вимкнено — автопілот сам вирішує. Значення: так / ні, ні (за замовчуванням).',
    'rc_arm': 'NEW. ARM для роботів з RC override (S6.8.5). auto — за конфігурацією робота: програмний ARM (автопілот '
              'не озброюється; на SITL з копією robot1 виходи RCINnScaled ідуть за override і без ARM), ARM '
              'автопілота — якщо виходи без ARM можуть бути заблоковані (BRD_SAFETY_DEFLT 1 або BRD_SAFETYOPTION біт '
              '3). software — завжди програмний ARM. autopilot — завжди ARM автопілота з його перевірками (pre-arm). '
              'force — ARM автопілота з 21196 (обходить перевірки; один раз на робота треба ввести «так»; у журнал — '
              'список обійдених проблем). DISARM завжди роззброює автопілот, якщо він озброєний. Значення: auto | '
              'software | autopilot | force, auto (за замовчуванням).',
    'steering_slew_per_s': 'NEW. Наскільки швидко може зростати кермо, частка повного ходу за секунду (як '
                           'throttle_slew_per_s, для керма). Менше — плавніший початок повороту; 0 — вимкнено. До '
                           'нуля — завжди одразу. Діапазон 0..20 /с, 0 (за замовчуванням) (вимкнено). [ПРИПУЩЕННЯ]',
}

# S4.6.5 joystick settings (the older JoystickSettings keys predate the tooltip rule; the UI stage adds them)
JOYSTICK_TOOLTIPS = {
    'expo_max': 'NEW. Якщо замість SB призначено повзунок (S1): згладжування (expo) газу й керма, коли він '
                'угорі; унизу — 0 (лінійно), між ними — пропорційно. Більше — точніше біля центру стіка, але різкіше біля краю. Діапазон 0..1, '
                '0.8 (за замовчуванням). Поки повзунок не прочитано, діє `expo`. [ПРИПУЩЕННЯ]',
    'expo_throttle_factor': 'NEW. Частка згладжування (рівня SB або повзунка) для газу: 1 — повністю, 0 — газ '
                            'лінійний. Діапазон 0..1, 1.0 (за замовчуванням).',
    'expo_steering_factor': 'NEW. Частка згладжування (рівня SB або повзунка) для керма: 1 — повністю, 0 — кермо '
                            'лінійне. Діапазон 0..1, 1.0 (за замовчуванням).',
    'expo_levels': 'NEW. Згладжування (expo) газу й керма в трьох положеннях перемикача SB: вимкнено / середнє / '
                   'сильне (середнє положення SB — завжди «середнє»). Більше — точніше біля центру стіка, але '
                   'різкіше біля краю. Три значення, кожне 0..1, 0.0 / 0.4 / 0.8 (за замовчуванням); множаться на частки для '
                   'газу й керма. Діє одразу при перемиканні. [ПРИПУЩЕННЯ]',
}


def parse_expo_levels(text):
    """'0,0.4,0.8' (a command line) -> (0.0, 0.4, 0.8); the range is checked by JoystickSettings.validate()."""
    return tuple(float(v) for v in text.split(','))


def default_robot_settings_dir():
    r"""Per-user robot settings (joystick mappings): %APPDATA%\CVVideoChangeDetection\robot on Windows,
    ~/.config/CVVideoChangeDetection/robot elsewhere. FRAMEGUARD_ROBOT_SETTINGS_DIR overrides it (tests)."""
    override = os.environ.get('FRAMEGUARD_ROBOT_SETTINGS_DIR', '').strip()
    if override:
        return override
    base = os.environ.get('APPDATA') or os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, 'CVVideoChangeDetection', 'robot')


def parse_connection(spec, **overrides):
    """LinkSettings from 'TRANSPORT HOST PORT' or a pymavlink string.

    'udp_client 10.0.0.5 14550', 'tcp:127.0.0.1:5762', 'udpout:HOST:PORT', 'udpin:[HOST:]PORT',
    'udp:[HOST:]PORT' (= udpin); S9.1: 'serial COM5 57600', 'serial /dev/ttyACM0' (baud 0: detect).
    `overrides` set other LinkSettings fields. Raises ValueError.
    """
    parts = spec.split()
    if len(parts) in (2, 4) and parts[0] == 'udp':
        local = int(parts[1])
        host, port = parts[2:] if len(parts) == 4 else ('', 0)
        return settings_for('udp', host, port, local_port=local, **overrides)
    if len(parts) == 2 and parts[0] == 'serial':
        return settings_for('serial', parts[1], 0, **overrides)
    if len(parts) == 2 and parts[0] in LISTEN_TRANSPORTS:       # S17: our port, no address yet
        return settings_for(parts[0], '', parts[1], **overrides)
    if len(parts) == 3:
        transport, host, port_text = parts
    elif len(parts) == 1 and ':' in spec:
        prefix, _, rest = spec.partition(':')
        transport = PYMAVLINK_PREFIXES.get(prefix)
        if transport is None:
            raise ValueError('unknown connection {!r}: use udp_client|udp_listen|tcp_client|tcp_listen HOST PORT or '
                             'tcp:HOST:PORT, udpout:HOST:PORT, udpin:[HOST:]PORT'.format(spec))
        host, _, port_text = rest.rpartition(':')
        if not host:
            host = '0.0.0.0' if transport == 'udp_listen' else ''
    else:
        raise ValueError('cannot parse connection {!r}'.format(spec))
    if transport == 'udp_listen' and len(parts) == 1:           # pymavlink's udpin:HOST:PORT: HOST is our own address
        # only this PC itself can write to a loopback address: that is where the robot (a simulator) is, too
        return settings_for(transport, host if is_loopback(host) else '', port_text, bind_host=host or '0.0.0.0',
                            **overrides)
    if transport == 'udp':
        raise ValueError('UDP: udp ЛОКАЛЬНИЙ_ПОРТ [АДРЕСА ПОРТ]')
    return settings_for(transport, host, port_text, **overrides)


def settings_for(transport, host, port, **overrides):
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError('port must be a number, got {!r}'.format(port)) from None
    return LinkSettings(transport=transport, host=host, port=port, **overrides).validate()
