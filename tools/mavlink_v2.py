"""pymavlink with MAVLink 2 framing for the robot tools.

pymavlink chooses the wire protocol when its dialect module is imported: MAVLink 1 unless the
environment variable MAVLINK20 is set. Every robot tool imports mavutil from here, so the
environment is set first; if mavutil was already imported with MAVLink 1 (by another module),
the dialect is loaded again with MAVLink 2.

Usage:  from tools.mavlink_v2 import mavutil, mavlink
"""
import os

os.environ['MAVLINK20'] = '1'

from pymavlink import mavutil  # noqa: E402

if mavutil.mavlink.WIRE_PROTOCOL_VERSION != '2.0':
    mavutil.set_dialect(mavutil.current_dialect)

mavlink = mavutil.mavlink
