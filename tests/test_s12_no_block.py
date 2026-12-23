"""S12 B3: questions and warnings never stop a robot that is being driven.

While the operator drives (ARM given and not withdrawn, also during a link loss): no hold; a question waits for DISARM
(one journal line, a visible note); a re-read configuration of the same robot that would stop it waits for DISARM too.
Another board uid still applies at once."""
import dataclasses
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from robot.rc_override import ChannelMap, ControlPlan, RcMapping

TANK = RcMapping('tank', (ChannelMap(1, 'left', 1100, 1500, 1900), ChannelMap(3, 'right', 1100, 1500, 1900)))
OTHER = RcMapping('tank', (ChannelMap(2, 'left'), ChannelMap(4, 'right')))
KEY = 'sysid1-00000000000000aa'


class PlanDuringDrivingTests(WatchdogTestCase):
    def teleop(self):
        from robot import profiles
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control = StubControl()
        journal = StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings(control_rate_hz=25))
        teleop.set_plan(ControlPlan('rc_override', TANK, arm='software'), robot=KEY)
        teleop.start()
        self.addCleanup(teleop.close)
        control.request('arm')                                   # software ARM: the operator drives
        self.assertTrue(wait_for(lambda: teleop.status().software_armed, 2))
        control.set(throttle=0.5, steering=0.0)
        self.assertTrue(wait_for(lambda: self.rc(link) and self.rc(link)[-1].chan1_raw == 1700, 1))
        return teleop, link, control, journal

    @staticmethod
    def rc(link, since=0.0):
        return [m for m in link.manual(since) if m.get_type() == 'RC_CHANNELS_OVERRIDE']

    def test_a_reread_that_would_stop_the_robot_waits_for_disarm(self):
        from robot.control_input import STOP
        cases = {'another mapping': ControlPlan('rc_override', OTHER, arm='software'),
                 'failed re-read': ControlPlan('wait', why='параметри робота не прочитано'),
                 'ARM refused': ControlPlan('rc_override', TANK, arm='software', arm_refused='не впізнано')}
        for name, plan in cases.items():
            with self.subTest(name):
                teleop, link, control, journal = self.teleop()
                teleop.set_plan(plan, robot=KEY)
                t = time.perf_counter()
                time.sleep(0.3)
                self.assertTrue(all(m.chan1_raw == 1700 for m in self.rc(link, t)), 'the robot was stopped')
                self.assertTrue(teleop.status().software_armed)
                self.assertIn('DISARM', teleop.status().deferred)
                self.assertTrue(any('оператор керує' in x for x in journal.texts()))
                control.request(STOP)
                self.assertTrue(wait_for(lambda: teleop._plan_now() is plan, 1))
                self.assertIsNone(teleop.status().deferred)

    def test_another_board_applies_at_once(self):
        teleop, link, _control, _journal = self.teleop()
        teleop.set_plan(ControlPlan('rc_override', OTHER, arm='software'), robot='sysid1-00000000000000bb')
        self.assertTrue(wait_for(lambda: self.rc(link)[-1].chan2_raw == 1500, 1))
        self.assertFalse(teleop.status().software_armed)


class QuestionDuringDrivingTests(WatchdogTestCase):
    def tool(self):
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write,
                                 joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        return tool

    def test_a_question_waits_for_disarm_and_never_holds(self):
        from tools import teleop as tool_module
        tool = self.tool()
        with tool.teleop._lock:
            tool.teleop._operator_armed = True                      # the operator drives
        answers = []
        tool._ask(tool_module.OTHER_PROGRAM_PROMPT.format('інша програма'), answers.append)
        self.assertIsNone(tool.teleop._question)                    # no hold: the robot is not stopped
        self.assertIsNone(tool._line)
        self.assertIn('DISARM', tool.teleop.status().deferred)
        self.assertTrue(any('питання відкладено до DISARM' in e.text for e in tool.journal.entries()))
        tool_module.DEFERRED_ASK_AFTER_S, saved = 0.05, tool_module.DEFERRED_ASK_AFTER_S
        self.addCleanup(setattr, tool_module, 'DEFERRED_ASK_AFTER_S', saved)
        tool.teleop._end_drive()                                    # DISARM
        self.assertTrue(wait_for(lambda: tool._line is not None, 2))
        self.assertTrue(tool._line[0].startswith('Цим роботом'[:5]) or 'інша програма' in tool._line[0])
        self.assertEqual(tool.teleop._question, tool_module.QUESTION_HOLD)

    def test_a_quick_rearm_is_not_stopped_by_a_kept_question(self):
        from tools import teleop as tool_module
        tool = self.tool()
        with tool.teleop._lock:
            tool.teleop._operator_armed = True
        tool._ask(tool_module.OTHER_PROGRAM_PROMPT.format('інша програма'), lambda _a: None)
        tool_module.DEFERRED_ASK_AFTER_S, saved = 0.2, tool_module.DEFERRED_ASK_AFTER_S
        self.addCleanup(setattr, tool_module, 'DEFERRED_ASK_AFTER_S', saved)
        tool.teleop._end_drive()
        with tool.teleop._lock:
            tool.teleop._operator_armed = True                      # SF DISARM -> ARM at once
        time.sleep(0.4)
        self.assertIsNone(tool._line)
        self.assertIsNone(tool.teleop._question)

    def test_before_the_first_drive_the_question_holds_as_before(self):
        from tools import teleop as tool_module
        tool = self.tool()
        tool._ask(tool_module.OTHER_PROGRAM_PROMPT.format('інша програма'), lambda _a: None)
        self.assertIsNotNone(tool._line)
        self.assertEqual(tool.teleop._question, tool_module.QUESTION_HOLD)

    def test_the_operators_own_fix_key_is_asked_without_a_hold(self):
        tool = self.tool()
        with tool.teleop._lock:
            tool.teleop._operator_armed = True
        tool._ask('P: записати?', lambda _a: None, replace=True, defer=False)
        self.assertIsNotNone(tool._line)
        self.assertIsNone(tool.teleop._question)


class ArmedAtStartTests(WatchdogTestCase):
    """S12 B8: «driving» means the operator's ARM was accepted in this session; a robot armed before the program started
    (by another program, a transmitter, an earlier session) is not driven by us, so a question opens at once."""

    def test_a_robot_armed_before_the_start_is_not_driven_by_us(self):
        from robot import profiles
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        link.armed = True
        teleop = Teleop(link, StubTelemetry(), StubJournal(), StubControl(), TeleopSettings(control_rate_hz=25))
        self.addCleanup(teleop.close)
        teleop.set_plan(ControlPlan('rc_override', TANK, arm='autopilot'), robot=KEY)
        self.assertFalse(teleop.driving())
        teleop.set_plan(ControlPlan('rc_override', OTHER, arm='autopilot'), robot=KEY)
        self.assertIs(teleop._plan_now().mapping, OTHER)            # nothing waits for DISARM
        self.assertIsNone(teleop.status().deferred)

    def test_the_question_opens_at_once_and_the_sticks_stay_neutral(self):
        from tools import teleop as tool_module
        tool = QuestionDuringDrivingTests.tool(self)
        real = tool.teleop.link.status
        tool.teleop.link.status = lambda: dataclasses.replace(real(), armed=True, vehicle_state_stale=False)
        tool._ask(tool_module.OTHER_PROGRAM_PROMPT.format('інша програма'), lambda _a: None)
        self.assertIsNotNone(tool._line)                            # visible at once
        self.assertEqual(tool.teleop._question, tool_module.QUESTION_HOLD)
        self.assertIsNone(tool.teleop.status().deferred)
