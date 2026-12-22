"""pymavlink with MAVLink 2 framing for the robot tools.

pymavlink chooses the wire protocol when its dialect module is imported: MAVLink 1 unless the
environment variable MAVLINK20 is set. Every robot tool imports mavutil from here, so the
environment is set first; if mavutil was already imported with MAVLink 1 (by another module),
the dialect is loaded again with MAVLink 2.

Usage:  from robot.mavlink_v2 import mavutil, mavlink, mavlink_connection

Open links with mavlink_connection() from here, not mavutil's: it fixes two Windows problems of
pymavlink 2.4.50 UDP links (see the function).
"""
import os
import socket
import sys
import threading
import types

os.environ['MAVLINK20'] = '1'

from pymavlink import mavutil  # noqa: E402

if mavutil.mavlink.WIRE_PROTOCOL_VERSION != '2.0':
    mavutil.set_dialect(mavutil.current_dialect)

mavlink = mavutil.mavlink

_PATCH_LOCK = threading.Lock()


def board_uid(msg):
    """Stable board key from AUTOPILOT_VERSION, including boards with only uid2."""
    uid = getattr(msg, 'uid', 0)
    uid2 = bytes(getattr(msg, 'uid2', b'') or b'')
    return '{:016x}'.format(uid) if uid else (uid2.hex() if any(uid2) else None)


def disable_udp_connreset(sock):
    """Windows: an ICMP port-unreachable for an earlier sendto makes the next recvfrom raise
    ConnectionResetError (WSAECONNRESET), e.g. while the robot is not started yet. Turn it off."""
    if sys.platform == 'win32' and hasattr(socket, 'SIO_UDP_CONNRESET'):
        sock.ioctl(socket.SIO_UDP_CONNRESET, False)


def mavlink_connection(device, **kwargs):
    """mavutil.mavlink_connection with MAVLink 2 and Windows UDP fixes.

    pymavlink binds a `udpout:HOST:PORT` socket on Windows to 0.0.0.0:PORT, the destination's
    own port. With a server on the same machine that either fails (server on 0.0.0.0:PORT) or,
    worse, makes the server receive its own replies (server on 127.0.0.1:PORT). Here the socket
    is bound to a free port instead, as on Linux.
    """
    if device.startswith('udpout:') and sys.platform == 'win32':
        with _PATCH_LOCK:
            real_platform = mavutil.platform
            mavutil.platform = types.SimpleNamespace(system=lambda: 'Linux')
            try:
                conn = mavutil.mavlink_connection(device, **kwargs)
            finally:
                mavutil.platform = real_platform
        conn.port.bind(('0.0.0.0', 0))       # recvfrom on Windows needs a bound socket
    else:
        conn = mavutil.mavlink_connection(device, **kwargs)
    if isinstance(conn, mavutil.mavudp):
        disable_udp_connreset(conn.port)
    return conn
