"""S4.1: robot.profiles: a ControlInput's throttle / steering -> MANUAL_CONTROL fields, per profile."""
import math

from tests import WatchdogTestCase


class ManualFieldsTest(WatchdogTestCase):
    def test_ardupilot_rover_throttle_z_steering_y(self):
        from robot.profiles import ARDUPILOT_ROVER, manual_control_fields
        self.assertEqual(manual_control_fields(ARDUPILOT_ROVER, 0.5, -0.25), dict(x=0, y=-250, z=500, r=0))
        self.assertEqual(manual_control_fields(ARDUPILOT_ROVER, 0.0, 0.0), dict(x=0, y=0, z=0, r=0))
        self.assertTrue(ARDUPILOT_ROVER.manual.verified)

    def test_generic_throttle_x_steering_y(self):
        from robot.profiles import GENERIC, manual_control_fields
        self.assertEqual(manual_control_fields(GENERIC, 0.5, 0.75), dict(x=500, y=750, z=0, r=0))
        self.assertEqual(manual_control_fields(GENERIC, -1.0, -1.0), dict(x=-1000, y=-1000, z=0, r=0))
        self.assertTrue(GENERIC.manual.verified)

    def test_px4_from_sources_unverified(self):
        # PX4 MavlinkReceiver: throttle = z / 1000 * 2 - 1 (z 0..1000, 500 neutral), roll = y / 1000
        from robot.profiles import PX4, manual_control_fields
        self.assertFalse(PX4.manual.verified)
        self.assertIn('COM_RC_IN_MODE', PX4.manual.note)
        self.assertEqual(manual_control_fields(PX4, 0.0, 0.0), dict(x=0, y=0, z=500, r=0))
        self.assertEqual(manual_control_fields(PX4, 1.0, 1.0), dict(x=0, y=1000, z=1000, r=0))
        self.assertEqual(manual_control_fields(PX4, -1.0, -0.5), dict(x=0, y=-500, z=0, r=0))

    def test_neutral_per_profile(self):
        from robot.profiles import ARDUPILOT_ROVER, GENERIC, PX4, neutral_fields
        self.assertEqual(neutral_fields(ARDUPILOT_ROVER), dict(x=0, y=0, z=0, r=0))
        self.assertEqual(neutral_fields(GENERIC), dict(x=0, y=0, z=0, r=0))
        self.assertEqual(neutral_fields(PX4), dict(x=0, y=0, z=500, r=0))

    def test_clipping_and_rounding(self):
        from robot.profiles import ARDUPILOT_ROVER, PX4, manual_control_fields
        f = manual_control_fields
        self.assertEqual(f(ARDUPILOT_ROVER, 1.0, -1.0), dict(x=0, y=-1000, z=1000, r=0))
        self.assertEqual(f(ARDUPILOT_ROVER, 1.7, -3.0), dict(x=0, y=-1000, z=1000, r=0))     # clipped at +-1
        self.assertEqual(f(ARDUPILOT_ROVER, 0.9996, -0.9996), dict(x=0, y=-1000, z=1000, r=0))
        self.assertEqual(f(ARDUPILOT_ROVER, 0.0004, -0.0004)['z'], 0)
        self.assertEqual(f(ARDUPILOT_ROVER, 0.1234, 0)['z'], 123)
        self.assertEqual(f(ARDUPILOT_ROVER, 0.0016, 0)['z'], 2)
        self.assertEqual(f(ARDUPILOT_ROVER, -0.0016, 0)['z'], -2)                          # symmetric
        self.assertEqual(f(PX4, 2.0, 0)['z'], 1000)
        self.assertEqual(f(PX4, -2.0, 0)['z'], 0)
        for value in (f(ARDUPILOT_ROVER, 0.33, -0.77), f(PX4, 0.33, -0.77)):
            self.assertTrue(all(type(v) is int for v in value.values()))

    def test_nan_or_none_is_neutral(self):
        from robot.profiles import ARDUPILOT_ROVER, manual_control_fields
        self.assertEqual(manual_control_fields(ARDUPILOT_ROVER, math.nan, None), dict(x=0, y=0, z=0, r=0))
        self.assertEqual(manual_control_fields(ARDUPILOT_ROVER, math.inf, -math.inf), dict(x=0, y=0, z=0, r=0))
        self.assertEqual(manual_control_fields(ARDUPILOT_ROVER, 'abc', object()), dict(x=0, y=0, z=0, r=0))

    def test_scales(self):
        from robot.profiles import ARDUPILOT_ROVER, GENERIC, manual_control_fields
        self.assertEqual(manual_control_fields(ARDUPILOT_ROVER, 1.0, -1.0, throttle_scale=0.5, steering_scale=0.25),
                         dict(x=0, y=-250, z=500, r=0))
        self.assertEqual(manual_control_fields(GENERIC, 0.8, 0.8, throttle_scale=0.5), dict(x=400, y=800, z=0, r=0))
        with self.assertRaises(ValueError):
            manual_control_fields(GENERIC, 0.5, 0.5, throttle_scale=1.5)
        with self.assertRaises(ValueError):
            manual_control_fields(GENERIC, 0.5, 0.5, steering_scale=0)

    def test_unknown_autopilot_has_no_manual_mapping(self):
        from robot.profiles import ARDUPILOT_OTHER, manual_control_fields
        self.assertIsNone(ARDUPILOT_OTHER.manual)
        with self.assertRaises(ValueError):
            manual_control_fields(ARDUPILOT_OTHER, 0.1, 0.1)


class ModeNumbersTest(WatchdogTestCase):
    def test_mode_numbers_by_name(self):
        from robot.profiles import ARDUPILOT_ROVER, GENERIC, PX4, px4_mode
        self.assertEqual((ARDUPILOT_ROVER.mode_number('MANUAL'), ARDUPILOT_ROVER.mode_number('HOLD'),
                          ARDUPILOT_ROVER.mode_number('acro'), ARDUPILOT_ROVER.mode_number('STEERING')), (0, 4, 1, 3))
        self.assertEqual((GENERIC.mode_number('MANUAL'), GENERIC.mode_number('HOLD'), GENERIC.mode_number('GUIDED')),
                         (0, 1, 2))
        self.assertEqual((PX4.mode_number('MANUAL'), PX4.mode_number('HOLD')), (px4_mode(1), px4_mode(4, 3)))
        self.assertIsNone(GENERIC.mode_number('ACRO'))
        self.assertIsNone(ARDUPILOT_ROVER.mode_number(''))
        self.assertIsNone(ARDUPILOT_ROVER.mode_number(None))
