"""S6.7.5: robot.stand_wizard — the stand test: answers -> mapping for N channels, pulses, checks, ARM per S6.7.3."""
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for


class BuildMappingTest(WatchdogTestCase):
    def setUp(self):
        from robot import stand_wizard
        self.st = stand_wizard
        self.ranges = {rc: (1100, 1500, 1900) for rc in range(1, 9)}

    def test_four_wheels_tank_with_one_reversed(self):
        A = self.st.Answer
        mapping, why = self.st.build_mapping([A(1, 'left', 'forward'), A(3, 'left', 'back'), A(5, 'right', 'forward'),
                                              A(6, 'right', 'forward')], self.ranges)
        self.assertEqual(mapping.mixing, 'tank')
        self.assertEqual([(c.rc, c.role, c.reverse) for c in mapping.channels],
                         [(1, 'left', False), (3, 'left', True), (5, 'right', False), (6, 'right', False)])
        self.assertEqual({(c.pwm_min, c.pwm_trim, c.pwm_max) for c in mapping.channels}, {(1100, 1500, 1900)})
        self.assertEqual(why, 'tank: ліві RC1, RC3 (реверс); праві RC5, RC6')
        self.assertFalse(mapping.verified)

    def test_unused_channel_and_odd_numbers(self):
        A = self.st.Answer
        mapping, _ = self.st.build_mapping([A(2, 'right', 'back'), A(4, 'none'), A(7, 'left', 'forward'),
                                            A(8, 'left', 'forward')], self.ranges)
        self.assertEqual([(c.rc, c.role, c.reverse) for c in mapping.channels],
                         [(2, 'right', True), (7, 'left', False), (8, 'left', False)])

    def test_direct(self):
        A = self.st.Answer
        mapping, _ = self.st.build_mapping([A(3, 'both', 'forward'), A(1, 'steer', 'left')], self.ranges)
        self.assertEqual(mapping.mixing, 'direct')
        self.assertEqual([(c.rc, c.role, c.reverse) for c in mapping.channels],
                         [(3, 'throttle', False), (1, 'steering', True)])

    def test_no_mapping(self):
        A = self.st.Answer
        cases = {'nothing': [A(1, 'none'), A(3, 'none')],
                 'mixed': [A(1, 'left', 'forward'), A(3, 'both', 'forward')],
                 'one side only': [A(1, 'left', 'forward'), A(3, 'left', 'forward')],
                 'no direction': [A(1, 'left', None), A(3, 'right', 'forward')],
                 'steering only': [A(1, 'steer', 'right')]}
        for name, answers in cases.items():
            with self.subTest(name):
                mapping, why = self.st.build_mapping(answers, self.ranges)
                self.assertIsNone(mapping)
                self.assertTrue(why)

    def test_candidates(self):
        from robot import vehicle_config as vc
        st = self.st
        self.assertEqual(st.candidate_channels(config_for(vc.load_param_file(sets.ROBOT1_PARAM))), [1, 3, 5, 6])
        # unknown robot: never the mode switch channel or an option channel (robot1-like RC7 arm switch)
        self.assertEqual(st.candidate_channels(config_for(sets.nothing(RC7_OPTION=153, MODE_CH=8))), [1, 2, 3, 4, 5, 6])


class ScriptedLink:
    """A stub link for the stand test: records what is sent / commanded."""

    def __init__(self, profile=None):
        import types
        from robot import profiles
        from robot.link import Identity
        from robot.mavlink_v2 import mavlink
        self.mavlink = mavlink
        profile = profile or profiles.ARDUPILOT_ROVER
        self.target = Identity(1, 1, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, mavlink.MAV_TYPE_GROUND_ROVER, 2, profile)
        self.sent, self.commands = [], []
        self.types = types

    def target_ids(self):
        return 1, 1

    def status(self):
        return self.types.SimpleNamespace(target=self.target)

    def send(self, msg):
        self.sent.append((time.perf_counter(), msg))
        return True

    def command(self, cmd, *params, **kw):
        self.commands.append((time.perf_counter(), cmd, params))
        return self.types.SimpleNamespace(command=cmd, result=self.mavlink.MAV_RESULT_ACCEPTED)

    def rc(self):
        return [(t, {i: getattr(m, 'chan{}_raw'.format(i)) for i in range(1, 9)}) for t, m in self.sent
                if m.get_type() == 'RC_CHANNELS_OVERRIDE']


class Script:
    def __init__(self, answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, question):
        self.asked.append(question)
        return self.answers.pop(0)


class StandTestRunTest(WatchdogTestCase):
    def test_four_channels_software_arm(self):
        from robot import vehicle_config as vc
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        config = config_for(vc.load_param_file(sets.ROBOT1_PARAM))
        said = []
        ask = Script(['так', 'л', 'в', 'л', 'н', 'п', 'в', 'п', 'в', 'так', 'так'])
        mapping = StandTest(link, config, ask, said.append, pulse_s=0.15).run()
        self.assertTrue(mapping.verified)
        self.assertEqual(mapping.source, 'stand_test')
        self.assertEqual([(c.rc, c.role, c.reverse) for c in mapping.channels],
                         [(1, 'left', False), (3, 'left', True), (5, 'right', False), (6, 'right', False)])
        self.assertEqual(link.commands, [])                       # software ARM: the autopilot is never armed
        rc = [v for _t, v in link.rc()]
        self.assertIn({1: 1620, 2: 65535, 3: 1500, 4: 65535, 5: 1500, 6: 1500, 7: 65535, 8: 65535}, rc)   # RC1 pulse
        self.assertIn({1: 1500, 2: 65535, 3: 1620, 4: 65535, 5: 1500, 6: 1500, 7: 65535, 8: 65535}, rc)
        self.assertTrue(all(v[7] == 65535 and v[8] == 65535 for v in rc))           # RC7 / RC8 never touched
        self.assertEqual(rc[-1], {1: 1500, 2: 65535, 3: 1500, 4: 65535, 5: 1500, 6: 1500, 7: 65535, 8: 65535})
        # the check: throttle forward 30 % on every channel (RC3 reversed), steering right: left up, right down
        self.assertIn({1: 1620, 2: 65535, 3: 1380, 4: 65535, 5: 1620, 6: 1620, 7: 65535, 8: 65535}, rc)
        self.assertIn({1: 1620, 2: 65535, 3: 1380, 4: 65535, 5: 1380, 6: 1380, 7: 65535, 8: 65535}, rc)
        self.assertTrue(any('ліві' in q for q in ask.asked))

    def test_failed_check_saves_nothing_and_wheels_must_be_lifted(self):
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        config = config_for(sets.passthrough2())
        self.assertIsNone(StandTest(link, config, Script(['ні']), lambda t: None, pulse_s=0.05).run())
        self.assertEqual(link.sent, [])
        self.assertIsNone(StandTest(link, config, Script(['так', 'л', 'в', 'п', 'в', 'ні']), lambda t: None,
                                    pulse_s=0.05).run())

    def test_autopilot_arm_per_pulse(self):
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        config = config_for(sets.needs_arm())
        mapping = StandTest(link, config, Script(['так', 'л', 'в', 'п', 'в', 'так', 'так']), lambda t: None,
                            pulse_s=0.05).run()
        self.assertTrue(mapping.verified)
        arms = [p for _t, c, p in link.commands if c == link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM]
        self.assertEqual(arms, [(1,), (0, 21196)] * 4)                   # 2 channels + 2 checks

    def test_manual_control_checks_directions_only(self):
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        said = []
        result = StandTest(link, config_for(sets.classic_skid()), Script(['так', 'так', 'так']), said.append,
                           pulse_s=0.05).run()
        self.assertIsNone(result)
        self.assertIn('MANUAL_CONTROL: напрями правильні', said)
        manual = [m for _t, m in link.sent if m.get_type() == 'MANUAL_CONTROL']
        self.assertIn(300, {m.z for m in manual})                        # throttle 30 % on z (ArduPilot)
        self.assertIn(300, {m.y for m in manual})


class TeleopStandKeyTest(WatchdogTestCase):
    def test_s_key_runs_the_test_and_saves_the_mapping(self):
        import tempfile
        from tools import teleop
        from tests.test_robot_link import wait_for
        from tests.test_teleop_tool import ToolRig
        folder = tempfile.mkdtemp()
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--mapping-dir', folder, '--no-tailscale')),
                                 write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        sent = []
        tool.link.send = lambda msg: sent.append(msg) or True
        tool.stand_pulse_s = 0.05
        config = config_for(sets.scaled2(mask=5))                 # safe audit: no risk prompt
        tool._on_vehicle_config(config)
        tool._stand_key()
        self.assertTrue(wait_for(lambda: tool.teleop._plan_now().why == 'перевірка на підставці', 1))
        for answer in ('так', 'л', 'в', 'п', 'н', 'так', 'так', 'ні'):   # S6.8.3: no compensation
            self.assertTrue(wait_for(lambda: tool._line is not None, 3), rig.text())
            for key in answer + '\r':
                tool._type(key)
            time.sleep(0.05)
        self.assertTrue(wait_for(lambda: tool._stand is None, 5), rig.text())
        stored = tool.rc_store.load(config.key)
        self.assertTrue(stored.verified)
        self.assertEqual([(c.rc, c.role, c.reverse) for c in stored.channels], [(1, 'left', False), (3, 'right', True)])
        self.assertTrue(wait_for(lambda: tool.teleop._plan_now().method == 'rc_override', 2))   # replanned after
        self.assertEqual(tool.teleop._plan_now().mapping, stored)
        self.assertTrue(any(m.get_type() == 'RC_CHANNELS_OVERRIDE' and m.chan1_raw == 1620 for m in sent))


class RobotSetupToolTest(WatchdogTestCase):
    def test_manual_control_robot_and_bad_arguments(self):
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot()
        self.addCleanup(robot.stop)
        said, answers = [], ['так', 'так', 'так']
        code = robot_setup.main(['udp_client', '127.0.0.1', str(robot.port), '--pulse', '0.3'],
                                ask=lambda q: answers.pop(0), say=said.append)
        self.assertEqual(code, robot_setup.EXIT_OK, said)
        self.assertTrue(any(t.startswith('Робот: Generic; параметри не читаються; спосіб керування: MANUAL_CONTROL')
                            for t in said), said)
        self.assertTrue(any('30 % на 0.3 с' in t for t in said), said)
        self.assertIn('MANUAL_CONTROL: напрями правильні', said)
        self.assertGreater(robot.rx_counts.get('MANUAL_CONTROL', 0), 0)
        answers = ['так', 'ні']                                   # throttle forward did not go forward
        code = robot_setup.main(['udp_client', '127.0.0.1', str(robot.port), '--pulse', '0.3'],
                                ask=lambda q: answers.pop(0), say=said.append)
        self.assertEqual(code, robot_setup.EXIT_NOT_DONE)
        self.assertEqual(robot_setup.main(['bogus', 'h', '1'], ask=input, say=said.append), robot_setup.EXIT_SETUP)
        self.assertEqual(robot_setup.main(['udp_client', 'h', '1', '--pulse', '9'], ask=input, say=said.append),
                         robot_setup.EXIT_SETUP)
