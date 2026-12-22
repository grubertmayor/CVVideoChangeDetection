"""S6.8.5: arming for rc_override robots — --arm auto | software | autopilot | force (teleop, stand test)."""
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for
from tests.test_robot_link import wait_for
from tests.test_stand_test import Script, ScriptedLink


def tank():
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('tank', (ChannelMap(1, 'left'), ChannelMap(3, 'right')), verified=True, source='user')


class PlanArmTest(WatchdogTestCase):
    def test_choose_plan_takes_the_arm_mode(self):
        from robot.rc_override import choose_plan
        config = config_for(sets.scaled2(mask=5))
        self.assertEqual(choose_plan('auto', config, tank()).arm, 'software')                 # the S6.7.3 rule
        for mode in ('software', 'autopilot', 'force'):
            self.assertEqual(choose_plan('auto', config, tank(), rc_arm=mode).arm, mode)
        self.assertEqual(choose_plan('auto', config_for(sets.scaled2(mask=5, BRD_SAFETY_DEFLT=1)), tank()).arm,
                         'autopilot')
        self.assertEqual(choose_plan('manual_control', config, tank(), rc_arm='force').method, 'manual_control')
        with self.assertRaises(ValueError):
            choose_plan('auto', config, tank(), rc_arm='maybe')

    def test_settings(self):
        from robot.settings import RC_ARM_MODES, TELEOP_TOOLTIPS, TeleopSettings
        self.assertEqual(RC_ARM_MODES, ('auto', 'software', 'autopilot', 'force'))
        self.assertEqual(TeleopSettings().rc_arm, 'auto')
        self.assertTrue(TELEOP_TOOLTIPS['rc_arm'].startswith('NEW.'))
        with self.assertRaises(ValueError):
            TeleopSettings(rc_arm='always').validate()


class TeleopArmModeTest(WatchdogTestCase):
    def _teleop(self, plan):
        from robot import profiles
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control, journal = StubControl(), StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings())
        teleop.set_plan(plan)
        teleop.start()
        self.addCleanup(teleop.close)
        return teleop, link, control, journal

    def arms(self, link):
        return [p[:2] for _t, p in [(c[0], c[1]) for c in link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM)]]

    def test_force_arms_with_the_magic_and_lists_the_problems(self):
        from robot.rc_override import ControlPlan
        teleop, link, control, journal = self._teleop(ControlPlan('rc_override', tank(), arm='force'))
        for fn in link.listeners.get('statustext', []):
            fn(2, 'PreArm: 3D Accel calibration needed', (1, 1))
        control.request('arm')
        self.assertTrue(wait_for(lambda: self.arms(link), 1))
        self.assertEqual(self.arms(link)[0], (1, 21196))
        self.assertTrue(any(t.startswith('Примусовий ARM') and '3D Accel' in t for t in journal.texts()))
        control.request('disarm')
        self.assertTrue(wait_for(lambda: len(self.arms(link)) == 2, 1))
        self.assertEqual(self.arms(link)[1], (0, 21196))

    def test_autopilot_arms_without_the_magic(self):
        from robot.rc_override import ControlPlan
        teleop, link, control, journal = self._teleop(ControlPlan('rc_override', tank(), arm='autopilot'))
        control.request('arm')
        self.assertTrue(wait_for(lambda: self.arms(link), 1))
        self.assertEqual(self.arms(link)[0], (1,))


class TeleopForceAckTest(WatchdogTestCase):
    def test_force_needs_tak_once_per_robot(self):
        from robot.rc_override import RcMappingStore
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        config = config_for(sets.scaled2(mask=5))                    # safe audit: no link-loss prompt
        RcMappingStore(rig.folder).save(config.key, tank())
        args = teleop.parse_args(rig.argv('--no-tailscale', '--arm', 'force'))
        self.assertEqual(args.rc_arm, 'force')
        tool = teleop.TeleopTool(args, write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool._on_vehicle_config(config)
        plan = tool.teleop._plan_now()
        self.assertEqual((plan.method, plan.arm), ('rc_override', 'force'))
        self.assertTrue(plan.ack_needed)
        self.assertIn('примусовий ARM', tool._line[0])
        for key in 'так\r':
            tool._type(key)
        self.assertTrue(wait_for(lambda: tool.teleop._plan_now().ack_needed is None, 2), rig.text())
        tool2 = teleop.TeleopTool(args, write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool2.link.close)
        tool2._on_vehicle_config(config)
        self.assertIsNone(tool2.teleop._plan_now().ack_needed)               # remembered for this robot


class StandArmTest(WatchdogTestCase):
    def test_stand_test_uses_the_mode(self):
        from robot.stand_wizard import StandTest
        from tests.test_stand_check import direct_mapping
        link = ScriptedLink()
        said = []
        mapping = StandTest(link, config_for(sets.passthrough4()), Script(['так', 'вв', 'нн', 'вн', 'нв']),
                            said.append, pulse_s=0.05, mapping=direct_mapping(), arm='force').run()
        self.assertTrue(mapping.verified)
        self.assertEqual(said.count('Примусовий ARM (21196): перевірки автопілота обійдено'), 4)
        arms = [p[:2] for _t, c, p in link.commands if c == link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM]
        self.assertEqual(arms, [(1, 21196), (0, 21196)] * 4)

    def test_robot_setup_arm_option(self):
        from tools import robot_setup
        args = robot_setup.parse_args(['udp_client', 'h', '1', '--arm', 'autopilot'])
        self.assertEqual(args.rc_arm, 'autopilot')
        self.assertEqual(robot_setup.parse_args(['udp_client', 'h', '1']).rc_arm, 'auto')
        self.assertEqual(robot_setup.main(['udp_client', 'h', '1', '--arm', 'x'], ask=input, say=lambda t: None),
                         robot_setup.EXIT_SETUP)

    def test_robot_setup_force_asks_first(self):
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot('--outputs', 'passthrough')
        self.addCleanup(robot.stop)
        said = []
        answers = ['ні']
        code = robot_setup.main(['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', tempfile.mkdtemp(),
                                 '--arm', 'force', '--pulse', '0.3'], ask=lambda q: answers.pop(0),
                                say=said.append)
        self.assertEqual(code, robot_setup.EXIT_NOT_DONE)
        self.assertTrue(any('21196' in t for t in said), said)
        self.assertFalse(robot.armed)
        time.sleep(0.1)


class ManualControlIgnoresRcArmTest(WatchdogTestCase):
    def test_teleop_stand_key_starts_on_a_manual_control_robot(self):
        # --arm is for RC override robots only: a manual_control robot keeps its own ARM rule, no «так» asked
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale', '--arm', 'force')), write=rig.write,
                                 joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool.link.send = lambda msg: True
        tool.stand_pulse_s = 0.05
        config = config_for(sets.classic_skid())
        tool._on_vehicle_config(config)
        self.assertEqual(tool.teleop._plan_now().method, 'manual_control')
        tool._stand_key()
        self.assertIsNotNone(tool._stand, rig.text())
        self.assertNotEqual(tool._stand.arm, 'force')
        tool._stand._aborted.set()

    def test_robot_setup_force_is_not_used_on_a_manual_control_robot(self):
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot()                                         # MANUAL_CONTROL robot
        self.addCleanup(robot.stop)
        said, asked, answers = [], [], ['так', 'так', 'так']
        code = robot_setup.main(['udp_client', '127.0.0.1', str(robot.port), '--pulse', '0.3', '--arm', 'force',
                                 '--mapping-dir', tempfile.mkdtemp()],
                                ask=lambda q: asked.append(q) or answers.pop(0), say=said.append)
        self.assertEqual(code, robot_setup.EXIT_OK, said)
        self.assertFalse(any('21196' in t for t in asked + said), (asked, said))
