"""Which autopilot a vehicle runs, from its HEARTBEAT: profile name, mode names, armed flag, and how
its MANUAL_CONTROL fields carry throttle and steering (stage 4).

    fields = manual_control_fields(profile, throttle, steering)    # {'x', 'y', 'z', 'r'}, ints
    profile.mode_number('HOLD')                                     # custom_mode, None if unknown

ManualAxes per profile: the field of throttle and of steering, sign, value at -1 / 0 / +1 (so a field
that is 0..1000 with 500 neutral is expressible), the neutral values of every field. Inputs are clipped
to -1..1, NaN / inf / None are 0, results rounded half away from zero and clipped to the field range.
ArduPilot Rover (z throttle, y steering, -1000..1000) and Generic (x throttle, y steering) were checked
(SITL 4.7.3, tools/fake_robot.py); PX4 is from its sources only (verified False).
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


FIELDS = ('x', 'y', 'z', 'r')          # MANUAL_CONTROL axes, int16


@dataclasses.dataclass(frozen=True)
class ManualAxes:
    """How MANUAL_CONTROL carries throttle and steering (+ = forward / right before `*_sign`)."""
    throttle_field: str
    steering_field: str
    throttle_range: tuple = (-1000, 0, 1000)      # field value at input -1, 0, +1
    steering_range: tuple = (-1000, 0, 1000)
    throttle_sign: int = 1
    steering_sign: int = 1
    neutral: tuple = (('x', 0), ('y', 0), ('z', 0), ('r', 0))   # every field when nothing is commanded
    verified: bool = False                        # checked on the real autopilot / its SITL
    note: str = ''

    def field_value(self, value, axis_range, sign):
        lo, mid, hi = axis_range
        v = _unit(value) * sign
        raw = mid + v * ((hi - mid) if v >= 0 else (mid - lo))
        out = int(math.copysign(math.floor(abs(raw) + 0.5), raw))     # half away from zero
        return max(min(lo, hi), min(max(lo, hi), out))


def _unit(value):
    """-1..1; None, NaN, inf and non-numbers are 0 (never a full deflection from a bad number)."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(-1.0, min(1.0, value))


@dataclasses.dataclass(frozen=True)
class Profile:
    name: str                       # 'ArduPilot', 'PX4', 'Generic'
    modes: dict                     # custom_mode -> name; empty = numbers shown as they are
    manual_mode: int = None         # custom_mode of the manual (MANUAL_CONTROL) mode, None if unknown
    hold_mode: int = None
    # RAW_IMU is "raw units" in MAVLink: (m/s^2, deg/s) per unit where verified, None = shown raw
    raw_imu_scale: tuple = None
    manual: ManualAxes = None       # None: MANUAL_CONTROL mapping unknown (no teleoperation)
    # S4.6.4: steering + turns the robot clockwise at throttle >= 0 but anticlockwise while backing (car-like):
    # measured on ArduPilot Rover 4.7.3 SITL with PILOT_STEER_TYPE 0 (default) and 2; not with 3
    yaw_flips_backing: bool = False

    def mode_number(self, name):
        """custom_mode of a mode name (any case), None if this profile has no such mode."""
        if not name:
            return None
        name = str(name).upper()
        if name == 'MANUAL' and self.manual_mode is not None:
            return self.manual_mode
        if name == 'HOLD' and self.hold_mode is not None:
            return self.hold_mode
        for number, mode in self.modes.items():
            if mode == name:
                return number
        return None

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
# MANUAL_CONTROL on Rover 4.7.3 SITL: throttle z, steering y, both -1000..1000, + forward / right; x, r ignored;
# accepted only from sysid MAV_GCS_SYSID (255)
ARDUPILOT_ROVER_MANUAL = ManualAxes('z', 'y', verified=True,
                                    note='ArduPilot Rover 4.7.3 SITL: z газ, y кермо; лише від sysid MAV_GCS_SYSID')
ARDUPILOT_ROVER = Profile('ArduPilot', ARDUPILOT_ROVER_MODES, manual_mode=0, hold_mode=4,
                          raw_imu_scale=ARDUPILOT_RAW_IMU_SCALE, manual=ARDUPILOT_ROVER_MANUAL,
                          yaw_flips_backing=True)
ARDUPILOT_OTHER = Profile('ArduPilot', {}, raw_imu_scale=ARDUPILOT_RAW_IMU_SCALE)   # mode numbers as they are
# PX4: mode numbers are shown as they are; manual MANUAL (main 1) and hold AUTO.LOITER (main 4, sub 3)
# from the PX4 sources, not checked on a PX4 SITL yet (docs/robot_sim.md)
# PX4 MavlinkReceiver::handle_message_manual_control: pitch = x/1000, roll = y/1000, yaw = r/1000,
# throttle = z/1000*2-1 (z 0..1000, 500 = 0); the rover modules take throttle and roll (steering).
# From the sources, never run. PX4 uses MAVLink manual input only when COM_RC_IN_MODE allows it.
PX4_MANUAL = ManualAxes('z', 'y', throttle_range=(0, 500, 1000),
                        neutral=(('x', 0), ('y', 0), ('z', 500), ('r', 0)), verified=False,
                        note='PX4: з вихідних кодів, не перевірено; потрібен COM_RC_IN_MODE, що дозволяє '
                             'MAVLink (1 = лише MAVLink, 2/3 = RC або MAVLink), інакше MANUAL_CONTROL ігнорується')
PX4 = Profile('PX4', {}, manual_mode=px4_mode(1), hold_mode=px4_mode(4, 3), manual=PX4_MANUAL)
# tools/fake_robot.py, docs/robot_contract.md: throttle x, steering y
GENERIC_MANUAL = ManualAxes('x', 'y', verified=True, note='Generic (fake_robot): x газ, y кермо')
GENERIC = Profile('Generic', GENERIC_MODES, manual_mode=0, hold_mode=1, manual=GENERIC_MANUAL)

_ROVER_TYPES = (mavlink.MAV_TYPE_GROUND_ROVER, mavlink.MAV_TYPE_SURFACE_BOAT)


def identify(autopilot, mav_type):
    """The Profile of a vehicle from HEARTBEAT.autopilot and .type."""
    if autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
        return ARDUPILOT_ROVER if mav_type in _ROVER_TYPES else ARDUPILOT_OTHER
    if autopilot == mavlink.MAV_AUTOPILOT_PX4:
        return PX4
    return GENERIC


REVERSE_RULES = ('camera', 'mirror')
# ArduPilot SITL (S4.6.4): z -20..-65 still turned clockwise (treated as zero throttle), z <= -70 anticlockwise;
# a backing throttle below this is sent as 0, so the yaw sign never depends on which side of that edge it is
BACKING_SNAP = 0.10


def reverse_output(profile, throttle, steering, reverse, rule='camera'):
    """(throttle, steering) to send for stick values (-1..1) with REVERSE on or off (pure, S4.6.4).

    REVERSE: right stick up drives towards where the rear camera looks, so throttle is inverted. Steering:
    - 'camera': left stick right turns the rear camera's view right = clockwise from above, as in normal
      driving, pivoting and moving. Where the autopilot flips the yaw while backing (yaw_flips_backing:
      ArduPilot with PILOT_STEER_TYPE 0 / 2) steering is inverted while the sent throttle is < 0, and a
      backing throttle under BACKING_SNAP is sent as 0; elsewhere (Generic, PX4 unverified) it is unchanged.
    - 'mirror': steering is plainly inverted (the rear view turns left on right stick while moving)."""
    if rule not in REVERSE_RULES:
        raise ValueError('reverse rule must be one of {}, got {!r}'.format(', '.join(REVERSE_RULES), rule))
    if not reverse:
        return throttle, steering
    throttle = -throttle
    if rule == 'mirror':
        return throttle, -steering
    if profile is not None and profile.yaw_flips_backing:
        if -BACKING_SNAP < throttle < 0:
            throttle = 0.0
        if throttle < 0:
            steering = -steering
    return throttle, steering


def neutral_fields(profile):
    """MANUAL_CONTROL fields that command nothing (sticks centred)."""
    if profile.manual is None:
        raise ValueError('profile {} has no MANUAL_CONTROL mapping'.format(profile.name))
    return dict(profile.manual.neutral)


def manual_control_fields(profile, throttle, steering, throttle_scale=1.0, steering_scale=1.0):
    """{'x', 'y', 'z', 'r'} ints for MANUAL_CONTROL from throttle / steering in -1..1 (pure).

    The scales (0 < scale <= 1) limit the commanded maximum; clipping, rounding: see ManualAxes."""
    for name, scale in (('throttle_scale', throttle_scale), ('steering_scale', steering_scale)):
        if not 0 < scale <= 1:
            raise ValueError('{} must be > 0 and <= 1, got {}'.format(name, scale))
    out = neutral_fields(profile)
    m = profile.manual
    out[m.throttle_field] = m.field_value(_unit(throttle) * throttle_scale, m.throttle_range, m.throttle_sign)
    out[m.steering_field] = m.field_value(_unit(steering) * steering_scale, m.steering_range, m.steering_sign)
    return out


def is_armed(base_mode):
    return bool(base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
