"""Which autopilot a vehicle runs, from its HEARTBEAT: profile name, mode names, armed flag.

Minimal identification only (stage 1); full profiles (axis mapping, limits) come in stages 2 and 4.
"""
import dataclasses
import math

from robot.mavlink_v2 import mavlink

# ArduPilot Rover custom_mode (ROVER_MODE enum; MANUAL 0, HOLD 4, GUIDED 15 checked on SITL 4.7.3)
ARDUPILOT_ROVER_MODES = {
    0: 'MANUAL', 1: 'ACRO', 3: 'STEERING', 4: 'HOLD', 5: 'LOITER', 6: 'FOLLOW', 7: 'SIMPLE', 8: 'DOCK',
    9: 'CIRCLE', 10: 'AUTO', 11: 'RTL', 12: 'SMART_RTL', 15: 'GUIDED', 16: 'INITIALISING',
}
GENERIC_MODES = {0: 'MANUAL', 1: 'HOLD', 2: 'GUIDED'}        # tools/fake_robot.py, docs/robot_contract.md


def px4_mode(main, sub=0):
    """PX4 custom_mode from its main / sub mode."""
    return (main << 16) | (sub << 24)


@dataclasses.dataclass(frozen=True)
class Profile:
    name: str                       # 'ArduPilot', 'PX4', 'Generic'
    modes: dict                     # custom_mode -> name; empty = numbers shown as they are
    manual_mode: int = None         # custom_mode of the manual (MANUAL_CONTROL) mode, None if unknown
    hold_mode: int = None
    # RAW_IMU is "raw units" in MAVLink: (m/s^2, deg/s) per unit where verified, None = shown raw
    raw_imu_scale: tuple = None

    def mode_name(self, custom_mode):
        if custom_mode is None:
            return None
        return self.modes.get(custom_mode, str(custom_mode))

    def set_mode_params(self, custom_mode):
        """param1.. of MAV_CMD_DO_SET_MODE for a custom_mode."""
        if self.name == 'PX4':
            return (mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, (custom_mode >> 16) & 0xFF, (custom_mode >> 24) & 0xFF)
        return (mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, custom_mode)


# ArduPilot RAW_IMU: accel in mG (|a| = 1001 at rest on Rover SITL 4.7.3), gyro in mrad/s (its sources)
ARDUPILOT_RAW_IMU_SCALE = (9.80665 / 1000.0, 0.001 * 180.0 / math.pi)
ARDUPILOT_ROVER = Profile('ArduPilot', ARDUPILOT_ROVER_MODES, manual_mode=0, hold_mode=4,
                          raw_imu_scale=ARDUPILOT_RAW_IMU_SCALE)
ARDUPILOT_OTHER = Profile('ArduPilot', {}, raw_imu_scale=ARDUPILOT_RAW_IMU_SCALE)   # mode numbers as they are
# PX4: mode numbers are shown as they are; manual MANUAL (main 1) and hold AUTO.LOITER (main 4, sub 3)
# from the PX4 sources, not checked on a PX4 SITL yet (docs/robot_sim.md)
PX4 = Profile('PX4', {}, manual_mode=px4_mode(1), hold_mode=px4_mode(4, 3))
GENERIC = Profile('Generic', GENERIC_MODES, manual_mode=0, hold_mode=1)

_ROVER_TYPES = (mavlink.MAV_TYPE_GROUND_ROVER, mavlink.MAV_TYPE_SURFACE_BOAT)


def identify(autopilot, mav_type):
    """The Profile of a vehicle from HEARTBEAT.autopilot and .type."""
    if autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
        return ARDUPILOT_ROVER if mav_type in _ROVER_TYPES else ARDUPILOT_OTHER
    if autopilot == mavlink.MAV_AUTOPILOT_PX4:
        return PX4
    return GENERIC


def is_armed(base_mode):
    return bool(base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
