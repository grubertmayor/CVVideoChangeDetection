"""Settings of one robot link (robot.link.MavLink). Defaults live here only.

They are not in params.py / the UI yet: the UI stage registers them in PARAM_SPECS.
"""
import dataclasses

# Transport, chosen strictly (no automatic fallback, the same policy as RTSP TCP/UDP):
#   udp_client - we send to HOST:PORT, the robot replies to our address (the "enter the IP" mode)
#   udp_listen - we listen on HOST:PORT (HOST = local address, 0.0.0.0 = all), the robot pushes to us
#   tcp_client - we connect to HOST:PORT (ArduPilot SITL, mavlink-router TCP server)
TRANSPORTS = ('udp_client', 'udp_listen', 'tcp_client')

# pymavlink connection-string prefixes -> transport
PYMAVLINK_PREFIXES = {'udpout': 'udp_client', 'udpin': 'udp_listen', 'udp': 'udp_listen', 'tcp': 'tcp_client'}


@dataclasses.dataclass
class LinkSettings:
    transport: str = 'udp_client'
    host: str = '127.0.0.1'
    port: int = 14550
    local_port: int = 0                 # udp_client: our UDP port (0 = any free port)
    # our ids: sysid 255 = ArduPilot's MAV_GCS_SYSID default (MANUAL_CONTROL is accepted only from
    # it); component 25 (MAV_COMP_ID_USER1), not Mission Planner's 190 (docs/robot_sim.md)
    gcs_sysid: int = 255
    gcs_compid: int = 25
    target_sysid: int = 0               # 0 = the first vehicle that answers
    heartbeat_interval_s: float = 1.0   # our GCS HEARTBEAT
    degraded_after_s: float = 1.5       # vehicle HEARTBEAT age -> DEGRADED
    lost_after_s: float = 3.0           # vehicle HEARTBEAT age -> LOST
    no_heartbeat_hint_s: float = 5.0    # no vehicle HEARTBEAT this long after connecting -> a hint
    tcp_connect_timeout_s: float = 3.0
    reconnect_min_s: float = 0.5        # TCP reconnect backoff, doubled up to reconnect_max_s
    reconnect_max_s: float = 5.0
    timesync_interval_s: float = 2.0    # RTT probe (TIMESYNC request)
    stats_window_s: float = 10.0        # "last N s" figures in LinkStatus
    command_timeout_s: float = 1.5      # per COMMAND_LONG attempt
    command_attempts: int = 3

    def validate(self):
        """Raise ValueError naming the first bad field."""
        if self.transport not in TRANSPORTS:
            raise ValueError('transport must be one of {}, got {!r}'.format(', '.join(TRANSPORTS), self.transport))
        if not self.host and self.transport != 'udp_listen':
            raise ValueError('host is empty')
        for name in ('port', 'local_port'):
            value = getattr(self, name)
            if not 0 <= value <= 65535 or (name == 'port' and value == 0 and self.transport != 'udp_listen'):
                raise ValueError('{} must be 1..65535, got {}'.format(name, value))
        for name in ('gcs_sysid', 'gcs_compid'):
            if not 1 <= getattr(self, name) <= 255:
                raise ValueError('{} must be 1..255, got {}'.format(name, getattr(self, name)))
        if not 0 <= self.target_sysid <= 255:
            raise ValueError('target_sysid must be 0..255, got {}'.format(self.target_sysid))
        if not 0 < self.degraded_after_s < self.lost_after_s:
            raise ValueError('need 0 < degraded_after_s < lost_after_s, got {} / {}'.format(
                self.degraded_after_s, self.lost_after_s))
        if not 0 < self.reconnect_min_s <= self.reconnect_max_s:
            raise ValueError('need 0 < reconnect_min_s <= reconnect_max_s')
        for name in ('heartbeat_interval_s', 'no_heartbeat_hint_s', 'tcp_connect_timeout_s', 'timesync_interval_s',
                     'stats_window_s', 'command_timeout_s'):
            if getattr(self, name) <= 0:
                raise ValueError('{} must be > 0'.format(name))
        if self.command_attempts < 1:
            raise ValueError('command_attempts must be >= 1')
        return self

    @property
    def address(self):
        return '{}:{}'.format(self.host, self.port)


def parse_connection(spec, **overrides):
    """LinkSettings from 'TRANSPORT HOST PORT' or a pymavlink string.

    'udp_client 10.0.0.5 14550', 'tcp:127.0.0.1:5762', 'udpout:HOST:PORT', 'udpin:[HOST:]PORT',
    'udp:[HOST:]PORT' (= udpin). `overrides` set other LinkSettings fields. Raises ValueError.
    """
    parts = spec.split()
    if len(parts) == 3:
        transport, host, port_text = parts
    elif len(parts) == 1 and ':' in spec:
        prefix, _, rest = spec.partition(':')
        transport = PYMAVLINK_PREFIXES.get(prefix)
        if transport is None:
            raise ValueError('unknown connection {!r}: use udp_client|udp_listen|tcp_client HOST PORT or '
                             'tcp:HOST:PORT, udpout:HOST:PORT, udpin:[HOST:]PORT'.format(spec))
        host, _, port_text = rest.rpartition(':')
        if not host:
            host = '0.0.0.0' if transport == 'udp_listen' else ''
    else:
        raise ValueError('cannot parse connection {!r}'.format(spec))
    return settings_for(transport, host, port_text, **overrides)


def settings_for(transport, host, port, **overrides):
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError('port must be a number, got {!r}'.format(port)) from None
    return LinkSettings(transport=transport, host=host, port=port, **overrides).validate()
