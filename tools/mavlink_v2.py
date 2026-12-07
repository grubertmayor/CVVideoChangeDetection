"""Moved to robot/mavlink_v2.py; kept so `from tools.mavlink_v2 import ...` still works."""
from robot.mavlink_v2 import (  # noqa: F401
    disable_udp_connreset, mavlink, mavlink_connection, mavutil)
