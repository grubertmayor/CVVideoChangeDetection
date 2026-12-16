"""S8.6: fake_robot's user-function outputs follow what ArduPilot 4.7.3 SITL did (tools/sim/aux_link_loss_probe.py,
docs/robot_aux.md): DO_SET_SERVO takes any output over, an unconfigured relay is FAILED, --aux-ack-fail drops ACKs;
check_output refuses a busy servo output."""
from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_robot_link import wait_for


class FakeRobotAuxTest(WatchdogTestCase):
    def link_to(self, *args):
        from robot.link import MavLink
        from robot.settings import LinkSettings
        from tests.robot_helpers import start_robot
        robot = start_robot(*args)
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port, command_timeout_s=0.3,
                                    command_attempts=3))
        self.addCleanup(link.close)
        link.start()
        self.assertTrue(wait_for(lambda: link.status().target is not None, 5))
        return robot, link

    def test_servo_takes_any_output_over_and_relays(self):
        from robot.aux_outputs import MAV_CMD_DO_SET_RELAY, MAV_CMD_DO_SET_SERVO
        from robot.mavlink_v2 import mavlink
        robot, link = self.link_to('--outputs', 'passthrough', '--param', 'RELAY1_FUNCTION=1',
                                   '--param', 'RELAY1_PIN=13')
        self.assertEqual(link.command(MAV_CMD_DO_SET_SERVO, 1, 1700).result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertTrue(wait_for(lambda: robot.servo_out[1] == 1700, 2))     # a wheel output, as on SITL
        self.assertEqual(link.command(MAV_CMD_DO_SET_SERVO, 10, 1800).result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertTrue(wait_for(lambda: robot.servo_out[10] == 1800, 2))
        self.assertEqual(link.command(MAV_CMD_DO_SET_RELAY, 0, 1).result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertEqual(robot.relays[0], 1)
        self.assertEqual(link.command(MAV_CMD_DO_SET_RELAY, 5, 1).result, mavlink.MAV_RESULT_FAILED)

    def test_aux_ack_fail_needs_a_retry(self):
        from robot.aux_outputs import MAV_CMD_DO_SET_RELAY
        from robot.link import CommandTimeout
        from robot.mavlink_v2 import mavlink
        robot, link = self.link_to('--outputs', 'passthrough', '--param', 'RELAY1_FUNCTION=1',
                                   '--param', 'RELAY1_PIN=13', '--aux-ack-fail', '2')
        self.assertEqual(link.command(MAV_CMD_DO_SET_RELAY, 0, 1).result, mavlink.MAV_RESULT_ACCEPTED)   # 3rd try
        robot2, link2 = self.link_to('--outputs', 'passthrough', '--aux-ack-fail', '5')
        with self.assertRaises(CommandTimeout):
            link2.command(MAV_CMD_DO_SET_RELAY, 0, 1)


class BusyServoTest(WatchdogTestCase):
    def test_busy_servo_output_refused(self):
        from robot.aux_outputs import check_output, parse_output
        params = dict(sets.passthrough4(), SERVO11_FUNCTION=33, SERVO12_FUNCTION=0)
        with self.assertRaises(ValueError) as caught:
            check_output(parse_output('pan', ['servo', '11', '1000', '2000']), None, params)
        self.assertIn('SERVO11_FUNCTION 33', str(caught.exception))
        self.assertIn('перехоплює будь-який вихід до перезавантаження', str(caught.exception))
        self.assertEqual(check_output(parse_output('pan', ['servo', '12', '1000', '2000']), None, params), [])


class LinkLossReviewTest(WatchdogTestCase):
    """Review S8.5-S8.7."""

    def test_audit_never_drops_a_wheel(self):
        from robot import vehicle_config as vc
        from robot.aux_outputs import audit_channels, parse_output
        from robot.link_loss_audit import audit_config
        from robot.rc_override import ChannelMap, RcMapping
        params = {'SERVO1_FUNCTION': 51, 'SERVO3_FUNCTION': 53, 'SERVO9_FUNCTION': 59}
        config = vc.VehicleConfig('k', 'ArduPilot', params, (), vc.classify(params))
        drive = RcMapping('direct', (ChannelMap(3, 'throttle'), ChannelMap(1, 'steering')), source='user')
        lamps = {'лампа': parse_output('лампа', ['rc', '9', '1100', '1900']),
                 'x': parse_output('x', ['rc', '1', '1100', '1900'])}                 # a wheel, by a hand edit
        self.assertEqual(audit_channels(lamps, drive), {9})
        self.assertEqual(audit_channels(lamps, None), set())                         # drive unknown: nothing left out
        self.assertNotIn('RC9 (вихід 9', audit_config(config, {9}).text)
        self.assertIn('RC1 (вихід 1', audit_config(config, {9}).text)
        everything = audit_config(config, {1, 3, 9})
        self.assertEqual(everything.level, 'critical')                               # never «safe» by exclusion
        self.assertIn('RC1 (вихід 1', everything.text)

    def test_override_disabled_and_relay_switch(self):
        from robot.aux_outputs import link_loss, parse_output
        lamp = parse_output('лампа', ['rc', '9', '1100', '1900'])
        code, text = link_loss(lamp, {'RC_OVERRIDE_TIME': 0})
        self.assertEqual(code, 'unknown')
        self.assertIn('RC_OVERRIDE_TIME 0: автопілот ігнорує RC override програми', text)
        relay = parse_output('сирена', ['relay', '0'])
        self.assertEqual(link_loss(relay, {})[0], 'hold')
        code, text = link_loss(relay, {'RC10_OPTION': 28})
        self.assertEqual(code, 'receiver')
        self.assertIn('як перемикач RC10 (RC10_OPTION 28)', text)
        self.assertEqual(link_loss(parse_output('x', ['relay', '1']), {'RC10_OPTION': 28})[0], 'hold')

    def test_teleop_sends_no_busy_output_unless_special(self):
        import dataclasses
        import shutil
        import tempfile
        from robot.aux_outputs import AuxOutputStore, parse_output
        from tests.test_unverified_arm import ToolTest, config_for
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        config = config_for(dict(sets.scaled2(mask=5), SERVO10_FUNCTION=73, SERVO11_FUNCTION=33))
        store = AuxOutputStore(folder)
        store.save(config.key, parse_output('pan', ['servo', '10', '1000', '2000']))         # a hand edit / old file
        store.save(config.key, dataclasses.replace(parse_output('tilt', ['servo', '11', '1000', '2000']),
                                                   special=True))                           # --allow-special
        tool, _rig = ToolTest.tool(self, folder)
        tool._on_vehicle_config(config)
        self.assertEqual(tool.teleop.aux.summary(), (1, 1))                 # tilt only
        self.assertTrue(tool.teleop.aux.status_text().startswith('tilt '), tool.teleop.aux.status_text())
        self.assertTrue(any(e.text.startswith('Функцію pan не надсилаю: вихід 10: мотор') for e in
                            tool.journal.entries()))
