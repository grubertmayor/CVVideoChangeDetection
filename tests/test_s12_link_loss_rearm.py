"""S12 B4: the robot must not disarm on a link loss; the program never arms or changes the mode by itself.

User's decision of 2026-12-23. A robot with FS_ACTION 0 stops on a link loss, stays armed in MANUAL and obeys the sticks
with the first packets after it, with no command from us. A robot whose own settings would disarm it or change the
mode is told so before the first drive and offered the fix once (never a block). A robot that did disarm or leave
MANUAL gets one clear line; the operator's switch DISARM -> ARM is the one movement that drives again."""
import threading
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_control_input import ARM, GUID, THR
from tests.test_robot_link import wait_for

ROVER = ('--outputs', 'rover')
PASSTHROUGH = ('--outputs', 'passthrough', '--param', 'SERVO1_FUNCTION=140',
               '--param', 'SERVO3_FUNCTION=142', '--param', 'SERVO_RC_FS_MSK=5')


class AuditTests(WatchdogTestCase):
    def config(self, **params):
        from robot import vehicle_config as vc
        values = dict(sets.classic_skid(), RC_FS_TIMEOUT=0.7, FS_THR_ENABLE=1)
        values.update(params)
        return vc.VehicleConfig('sysid1-aa', 'ArduRover 4.7.3', values, (), vc.classify(values))

    def test_a_disarm_or_mode_change_alone_is_a_rearm_warning_not_a_block(self):
        from robot import link_loss_audit as la
        for action, words in ((2, 'HOLD'), (5, 'DISARM')):
            with self.subTest(action):
                audit = la.audit_config(self.config(FS_ACTION=action))
                self.assertEqual(audit.level, 'rearm')
                self.assertIn(words, audit.status_text)
                self.assertIn('новий ARM', audit.status_text)
                self.assertEqual([c.name for c in audit.fix], ['FS_ACTION'])
                self.assertEqual(la.journal_level(audit), la.WARNING)
        self.assertEqual(la.audit_config(self.config(FS_ACTION=0)).level, 'safe')
        self.assertEqual(la.audit_config(self.config(FS_ACTION=2, RC_FS_TIMEOUT=3.0)).level, 'critical')


class RearmOfferTests(WatchdogTestCase):
    def tool(self):
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write,
                                 joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        return tool

    def test_offered_once_and_a_refusal_drives_anyway(self):
        from robot import link_loss_audit as la
        tool = self.tool()
        config = AuditTests.config(self, FS_ACTION=5)
        tool._on_vehicle_config(config)
        self.assertIsNotNone(tool._line)
        self.assertTrue(tool._line[0].startswith(la.REARM_PROMPT[:40]))
        plan = tool.teleop._plan_now()
        self.assertIsNone(plan.ack_needed)                          # not a block
        self.assertIsNone(tool.teleop._question)                    # review 2026-12-24: ARM is not held either
        self.assertFalse(tool._asking[2])
        with tool._lock:
            on_answer = tool._line[1]
            tool._close_locked()
        on_answer('ні')
        self.assertIsNone(tool._line)
        self.assertTrue(any('програма сама не озброює' in e.text for e in tool.journal.entries()))
        tool._replan()
        self.assertIsNone(tool._line)                               # asked once per robot
        self.assertTrue(la.AckStore(tool.args.mapping_dir).acked(config.key + la.REARM_SUFFIX))


class SelfDisarmLineTests(WatchdogTestCase):
    def teleop(self):
        from robot import profiles
        from robot.rc_override import ControlPlan
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control, journal = StubControl(), StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings(control_rate_hz=25))
        teleop.set_plan(ControlPlan('manual_control'), robot='sysid1-aa')
        teleop._arm_label = 'SF'
        teleop.start()
        self.addCleanup(teleop.close)
        link.armed = True
        with teleop._lock:
            teleop._operator_armed = True
        self.assertTrue(wait_for(lambda: teleop._armed_seen is True, 1))
        return teleop, link, journal

    def test_the_autopilots_own_reason_and_the_one_movement(self):
        teleop, link, journal = self.teleop()
        teleop._on_statustext(4, 'Radio Failsafe', (1, 1))
        link.armed = False
        self.assertTrue(wait_for(lambda: any(t.startswith('Робот роззброївся') for t in journal.texts()), 1))
        line = [t for t in journal.texts() if t.startswith('Робот роззброївся')][0]
        self.assertEqual(line, 'Робот роззброївся (автопілот: «Radio Failsafe»): перемкніть SF: DISARM → ARM')
        self.assertEqual(teleop.status().robot_blocked, line)
        self.assertEqual(link.cmds(), [])                            # the program arms nothing by itself

    def test_no_reason_given_names_no_link(self):
        teleop, link, journal = self.teleop()
        link.armed = False
        self.assertTrue(wait_for(lambda: any(t.startswith('Робот роззброївся') for t in journal.texts()), 1))
        line = [t for t in journal.texts() if t.startswith('Робот роззброївся')][0]
        self.assertEqual(line, 'Робот роззброївся: перемкніть SF: DISARM → ARM')


class Session:
    """TeleopTool (as the window runs it) against fake_robot over UDP; the robot's ARM / mode commands counted."""

    def __init__(self, case, robot_args, mapping=False, rearm_answered=True):
        from robot import link_loss_audit as la
        from robot.rc_override import RcMappingStore
        from tests.test_stand_check import direct_mapping
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        from tools import teleop
        self.rig = rig = ToolRig(case, *robot_args)
        self.robot = rig.robot
        self.key = 'sysid1-{:016x}'.format(0xFA4E0000 + self.robot.port)
        if mapping:
            from robot.rc_override import ChannelMap, RcMapping
            RcMappingStore(rig.folder).save(self.key, RcMapping('direct', (
                ChannelMap(3, 'throttle', 1100, 1500, 1900), ChannelMap(1, 'steering', 1100, 1500, 1900)),
                verified=True, source='stand_test'))
        if rearm_answered:
            la.AckStore(rig.folder).ack(self.key + la.REARM_SUFFIX)
        keys = ScriptedKeys([])
        self.tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write, keys=keys,
                                      joystick_factory=lambda: rig.fake, in_place=False)
        thread = threading.Thread(target=self.tool.run, daemon=True)
        thread.start()
        case.addCleanup(thread.join, 8)
        case.addCleanup(keys.script.append, (0, 'q'))
        case.assertTrue(wait_for(lambda: self.tool.vehicle.config() is not None and self.tool._line is None
                                 and self.tool.teleop.status().sending, 10), rig.text())
        self.case = case
        _ = direct_mapping

    def moving(self):
        if self.rig.robot.args.outputs == 'passthrough':
            return self.robot.servo_out[3] > 1600
        return self.robot.manual_x > 0

    def arm_and_drive(self):
        self.rig.fake.set_axis(GUID, THR, 0.0)
        self.rig.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.3)
        self.rig.fake.set_axis(GUID, ARM, 1.0)
        self.case.assertTrue(wait_for(lambda: self.tool.teleop.driving(), 5), self.rig.text())
        self.rig.fake.set_axis(GUID, THR, 0.6)
        self.case.assertTrue(wait_for(self.moving, 3), self.rig.text())

    def counts(self):
        return self.robot.arm_disarm_counts['ARM'], self.robot.mode_commands

    def outage(self, seconds):
        """A total outage; returns the time from the link back to the sticks moving the robot again."""
        self.robot.outage(seconds)
        time.sleep(seconds)
        back = time.perf_counter()
        self.case.assertTrue(wait_for(self.moving, 5), self.rig.text()[-3000:])
        return time.perf_counter() - back


class DriveAfterOutageTests(WatchdogTestCase):
    WATCHDOG_SECONDS = 150

    def check_outages(self, robot_args, outages, mapping=False):
        session = Session(self, robot_args + ('--param', 'FS_ACTION=0'), mapping=mapping)
        session.arm_and_drive()
        before = session.counts()
        for seconds in outages:
            recovery = session.outage(seconds)
            print('outage {} s: sticks again after {:.2f} s'.format(seconds, recovery))
            self.assertLess(recovery, 1.5)
            self.assertEqual(session.counts(), before)               # no ARM, no mode command from us
            self.assertEqual(session.robot.mode, 0)                  # still MANUAL
        if session.robot.args.outputs != 'passthrough':
            self.assertTrue(session.robot.armed)

    def test_manual_control_2_and_5_s(self):
        self.check_outages(ROVER, (2, 5))

    def test_rc_override_2_and_5_s(self):
        self.check_outages(PASSTHROUGH, (2, 5), mapping=True)

    def test_manual_control_60_s(self):
        self.check_outages(ROVER, (60,))

    def test_rc_override_60_s(self):
        self.check_outages(PASSTHROUGH, (60,), mapping=True)

    def test_20_usual_pauses_cost_no_command_and_no_reconnect(self):
        session = Session(self, ROVER + ('--param', 'FS_ACTION=0'))
        session.arm_and_drive()
        before, connects = session.counts(), session.tool.link.status().connects
        for i in range(20):
            recovery = session.outage((1.0, 1.5, 2.0, 2.5)[i % 4])
            self.assertLess(recovery, 1.5)
            time.sleep(0.3)
        self.assertEqual(session.counts(), before)
        self.assertEqual(session.tool.link.status().connects, connects)
        self.assertTrue(session.robot.armed)


class DisarmedDuringOutageTests(WatchdogTestCase):
    def test_a_self_disarm_waits_for_the_switch_then_one_arm(self):
        session = Session(self, ROVER + ('--param', 'FS_ACTION=5'))
        session.arm_and_drive()
        arms, modes = session.counts()
        session.robot.outage(4.0)
        time.sleep(4.0)
        self.assertTrue(wait_for(lambda: any(e.text.startswith('Робот роззброївся')
                                             for e in session.tool.journal.entries()), 3), session.rig.text())
        line = [e.text for e in session.tool.journal.entries() if e.text.startswith('Робот роззброївся')][0]
        self.assertNotIn('зв’язк', line)                         # the autopilot's texts were lost in the outage
        time.sleep(1.0)
        self.assertEqual(session.counts(), (arms, modes))            # nothing until the switch moves
        self.assertFalse(session.robot.armed)
        session.rig.fake.set_axis(GUID, THR, 0.0)
        session.rig.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.3)
        session.rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: session.robot.armed, 3), session.rig.text())
        self.assertEqual(session.counts(), (arms + 1, modes))        # one ARM, still MANUAL: no mode command

    def test_hold_during_an_outage_costs_one_manual_and_one_arm(self):
        session = Session(self, ROVER + ('--param', 'FS_ACTION=2'))
        session.arm_and_drive()
        arms, modes = session.counts()
        session.robot.outage(4.0)
        time.sleep(5.0)
        from tools.fake_robot import MODE_HOLD
        self.assertEqual(session.robot.mode, MODE_HOLD)
        self.assertEqual(session.counts(), (arms, modes))
        session.rig.fake.set_axis(GUID, THR, 0.0)
        session.rig.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.5)
        session.rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: session.robot.armed and session.robot.mode == 0, 4), session.rig.text())
        self.assertEqual(session.counts(), (arms + 1, modes + 1))

    def test_disarm_during_an_outage_is_done_when_the_link_returns(self):
        session = Session(self, ROVER + ('--param', 'FS_ACTION=0'))
        session.arm_and_drive()
        arms, _modes = session.counts()
        session.robot.outage(4.0)
        time.sleep(1.0)
        session.rig.fake.set_axis(GUID, THR, 0.0)
        session.rig.fake.set_axis(GUID, ARM, -1.0)                   # DISARM while nothing gets through
        time.sleep(3.0)
        self.assertTrue(wait_for(lambda: not session.robot.armed, 3), session.rig.text())
        self.assertEqual(session.counts()[0], arms)
