"""Synthetic ArduPilot Rover 4.7.3 parameter sets for the S6.7 tests (robot1 is only one example).

Each set starts from the stock values that matter here (all outputs unassigned, RC 1100/1500/1900, the stock
failsafe) and changes only what makes it that kind of robot.
"""
import os

ROBOT1_PARAM = os.path.join(os.path.dirname(__file__), 'data', 'robot1.param')


def stock(**changes):
    params = {'RC_OVERRIDE_TIME': 3.0, 'RC_FS_TIMEOUT': 1.0, 'FS_THR_ENABLE': 1, 'FS_THR_VALUE': 910,
              'FS_ACTION': 2, 'FS_TIMEOUT': 1.5, 'FS_GCS_ENABLE': 0, 'SERVO_RC_FS_MSK': 0, 'RC_OPTIONS': 32,
              'RC_PROTOCOLS': 1, 'RCMAP_ROLL': 1, 'RCMAP_THROTTLE': 3, 'MAV_GCS_SYSID': 255, 'ARMING_SKIPCHK': 0,
              'ARMING_REQUIRE': 1, 'BRD_SAFETY_DEFLT': 0, 'BRD_SAFETYOPTION': 3, 'BRD_SAFETY_MASK': 0,
              'PILOT_STEER_TYPE': 0, 'MODE_CH': 8}
    for i in range(1, 17):
        params['SERVO{}_FUNCTION'.format(i)] = 0
        params.update({'SERVO{}_MIN'.format(i): 1100, 'SERVO{}_TRIM'.format(i): 1500,
                       'SERVO{}_MAX'.format(i): 1900, 'SERVO{}_REVERSED'.format(i): 0})
        params.update({'RC{}_MIN'.format(i): 1100, 'RC{}_TRIM'.format(i): 1500, 'RC{}_MAX'.format(i): 1900,
                       'RC{}_REVERSED'.format(i): 0, 'RC{}_OPTION'.format(i): 0})
    params.update(changes)
    return params


S5_CONTRACT = dict(RC_OVERRIDE_TIME=0.7, RC_FS_TIMEOUT=0.7, FS_THR_ENABLE=1, FS_ACTION=0, FS_GCS_ENABLE=0,
                   ARMING_SKIPCHK=256)


def classic_skid(**changes):
    """rover-skid SITL with our S5 contract: ThrottleLeft / ThrottleRight."""
    return stock(SERVO1_FUNCTION=73, SERVO3_FUNCTION=74, **dict(S5_CONTRACT, **changes))


def classic_steer(**changes):
    """a car-like rover: GroundSteering + Throttle, S5 contract."""
    return stock(SERVO1_FUNCTION=26, SERVO3_FUNCTION=70, **dict(S5_CONTRACT, **changes))


def passthrough2(**changes):
    """two raw pass-through outputs: RCIN1 on output 1, RCIN3 on output 3 (rover-skid's left / right)."""
    return stock(SERVO1_FUNCTION=51, SERVO3_FUNCTION=53, **changes)


def passthrough4(**changes):
    """like robot1: RCIN1, RCIN3, RCIN5, RCIN6 on outputs 1..4."""
    return stock(SERVO1_FUNCTION=51, SERVO2_FUNCTION=53, SERVO3_FUNCTION=55, SERVO4_FUNCTION=56, **changes)


def scaled2(mask=0, **changes):
    """RCIN1Scaled / RCIN3Scaled on outputs 1 and 3; mask = SERVO_RC_FS_MSK."""
    return stock(SERVO1_FUNCTION=140, SERVO3_FUNCTION=142, SERVO_RC_FS_MSK=mask, **changes)


def rcpassthru(**changes):
    """RCPassThru (function 1) on outputs 1 and 3: they follow RC1 and RC3."""
    return stock(SERVO1_FUNCTION=1, SERVO3_FUNCTION=1, **changes)


def mixed(**changes):
    """rover functions for the motors plus a pass-through auxiliary output (RCIN5 on output 5)."""
    return classic_skid(SERVO5_FUNCTION=55, **changes)


def nothing(**changes):
    return stock(**changes)


def needs_arm(**changes):
    """pass-through, but the safety switch forces the outputs off while disarmed (BRD_SAFETYOPTION bit 3)."""
    return passthrough2(BRD_SAFETYOPTION=3 | 8, **changes)
