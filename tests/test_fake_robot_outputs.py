"""S6.7.7: fake_robot --outputs passthrough|rover (ArduPilot-like parameters, stock link-loss behaviour) and
--prearm-fail; read by robot.vehicle_config like a real robot."""
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_robot_link import wait_for


class OutputsTest(WatchdogTestCase):
    def connect(self, *robot_args):
        from robot import vehicle_config as vc
        from robot.link import MavLink
        from robot.settings import LinkSettings
        robot = start_robot(*robot_args)
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port))
        import tempfile
        configs = []
        watch = vc.VehicleConfigWatch(link, cache=vc.ConfigCache(tempfile.mkdtemp()))
        watch.subscribe(configs.append)
        link.start()
        watch.start()
        self.addCleanup(link.close)
        self.addCleanup(watch.close)
        self.assertTrue(wait_for(lambda: configs and 'повторю' not in configs[-1].outputs.reason, 10))
        return robot, link, configs[-1]

    def override(self, link, pwms):
        from robot import rc_override
        link.send(rc_override.override_message(1, 1, pwms))

    def test_passthrough_follows_disarmed_and_holds_after_loss(self):
        from robot import link_loss_audit as la
        robot, link, config = self.connect('--outputs', 'passthrough')
        self.assertEqual(config.firmware, 'ArduRover 4.7.3')
        self.assertTrue(config.key.startswith('sysid1-'))
        self.assertEqual(config.outputs.method, 'rc_override')
        self.assertEqual(config.outputs.rc_channels, (1, 3))
        audit = la.audit_config(config)
        self.assertEqual((audit.level, audit.unbounded), ('critical', True))
        for _ in range(10):
            self.override(link, {1: 1700, 3: 1700})
            time.sleep(0.04)
        self.assertTrue(wait_for(lambda: robot.speed > 0.3, 2))
        self.assertFalse(robot.armed)                                       # pass-through needs no ARM
        self.assertEqual(robot.servo_out[1], 1700)
        time.sleep(1.5)                                                     # stock: the last value is held
        self.assertEqual(robot.servo_out[1], 1700)
        self.assertGreater(robot.speed, 0.3)
        self.override(link, {1: 1500, 3: 1500})
        self.assertTrue(wait_for(lambda: abs(robot.speed) < 0.05, 2))

    def test_scaled_with_mask_goes_to_trim(self):
        robot, link, _config = self.connect('--outputs', 'passthrough', '--param', 'SERVO1_FUNCTION=140',
                                            '--param', 'SERVO3_FUNCTION=142', '--param', 'SERVO_RC_FS_MSK=5')
        for _ in range(5):
            self.override(link, {1: 1700, 3: 1700})
            time.sleep(0.04)
        self.assertTrue(wait_for(lambda: robot.servo_out[1] == 1683, 1))   # (1700 - 1530) / 370 * 400: RC1_DZ 30
        t0 = time.perf_counter()
        self.assertTrue(wait_for(lambda: robot.servo_out[1] == 1500, 3))
        self.assertGreater(time.perf_counter() - t0, 0.7)                  # RC_FS_TIMEOUT 1 s

    def test_rover_outputs_and_prearm_fail(self):
        from robot.mavlink_v2 import mavlink
        robot, link, config = self.connect('--outputs', 'rover', '--prearm-fail',
                                           '3D Accel calibration needed;Battery 1 unhealthy')
        self.assertEqual(config.outputs.method, 'manual_control')
        texts = []
        link.subscribe('statustext', lambda sev, text, key: texts.append(text))
        ack = link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_FAILED)
        self.assertTrue(wait_for(lambda: 'PreArm: Battery 1 unhealthy' in texts, 2), texts)
        self.assertIn('PreArm: 3D Accel calibration needed', texts)
        self.assertFalse(robot.armed)
        ack = link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1, 21196)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertTrue(robot.armed)
        self.assertEqual(link.status().target.profile.name, 'ArduPilot')

    def test_param_set_is_applied_and_echoed(self):
        from robot import link_loss_audit as la
        robot, link, config = self.connect('--outputs', 'passthrough')
        audit = la.audit_config(config)
        results = la.apply_fix(link, audit.fix, lambda: 'так', None)
        self.assertEqual({c.name: back for c, back in results},
                         {'SERVO1_FUNCTION': 140.0, 'SERVO3_FUNCTION': 142.0, 'SERVO_RC_FS_MSK': 5.0})
        self.assertEqual(robot.params['SERVO_RC_FS_MSK'], 5.0)

    def test_overrides_count_as_rc_input_while_armed(self):
        from robot.mavlink_v2 import mavlink
        robot, link, _config = self.connect('--outputs', 'passthrough')
        self.assertEqual(link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1).result, mavlink.MAV_RESULT_ACCEPTED)
        for _ in range(50):                                     # 2 s of overrides, RC_FS_TIMEOUT 1 s
            self.override(link, {1: 1600, 3: 1600})
            time.sleep(0.04)
        self.assertEqual((robot.armed, robot.mode, robot.failsafe), (True, 0, None))
        self.assertTrue(wait_for(lambda: robot.mode == 1, 3))     # the cut: radio failsafe -> HOLD (FS_ACTION 2)

    def test_scaled_without_dz_parameter_falls_back_to_the_input(self):
        robot, link, _config = self.connect('--outputs', 'passthrough', '--param', 'SERVO1_FUNCTION=140')
        del robot.params['RC1_DZ']                          # a parameter set without RCn_DZ
        for _ in range(5):
            self.override(link, {1: 1700, 3: 1700})
            time.sleep(0.04)
        self.assertTrue(wait_for(lambda: robot.servo_out[1] == 1700, 1))
