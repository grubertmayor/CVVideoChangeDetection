"""S12 B5: a low or critical battery is a warning only, never a block of our program.

The autopilot may have its own protection (BATT_FS_LOW_ACT, BATT_FS_CRT_ACT, BATT_ARM_VOLT, BATT_ARM_MAH, and the
second battery): the audit says what the robot will do and offers «only warn» with «так»; missing parameters are no
error and no block."""
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_battery_watch import snap
from tests.test_robot_link import wait_for

ARM_DISARM = 400                     # MAV_CMD_COMPONENT_ARM_DISARM


class OurProgramTests(WatchdogTestCase):
    def test_low_and_critical_battery_change_nothing_in_arm_sticks_or_functions(self):
        from robot import profiles
        from robot.rc_override import ControlPlan
        from robot.settings import TeleopSettings, TelemetrySettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        for cell, level in ((3.45, 'low'), (3.2, 'critical')):
            with self.subTest(level):
                link = StubLink(profiles.ARDUPILOT_ROVER)
                telemetry = StubTelemetry()
                telemetry.settings = TelemetrySettings(battery_hold_s=0.2)
                telemetry.snap = snap(cell)
                control = StubControl()
                journal = StubJournal()
                teleop = Teleop(link, telemetry, journal, control, TeleopSettings(control_rate_hz=25))
                teleop.set_plan(ControlPlan('manual_control'), robot='sysid1-aa')
                aux_seen = []
                original = teleop.aux.update
                teleop.aux.update = lambda c, armed: (aux_seen.append(armed), original(c, armed))[1]
                teleop.start()
                self.addCleanup(teleop.close)
                self.assertTrue(wait_for(lambda: teleop.status().battery_level == level, 3))
                control.request('arm')
                self.assertTrue(wait_for(lambda: (ARM_DISARM, (1,)) in link.cmds(), 2), link.cmds())
                link.armed = True
                control.set(throttle=0.5)
                self.assertTrue(wait_for(lambda: getattr(link.manual()[-1], 'z', 0) == 500, 2))
                status = teleop.status()
                self.assertIsNone(status.output_note)
                self.assertIsNone(status.arm_blocked)
                self.assertTrue(status.sending)
                self.assertIn(True, aux_seen)                         # the functions see the ARM
                self.assertEqual(link.cmds(), [(ARM_DISARM, (1,))])         # no DISARM, nothing else


class AuditTests(WatchdogTestCase):
    def config(self, **params):
        from robot import vehicle_config as vc
        values = dict(sets.classic_skid(), FS_ACTION=0, RC_FS_TIMEOUT=0.7)
        values.update(params)
        return vc.VehicleConfig('sysid1-aa', 'ArduRover 4.7.3', values, (), vc.classify(values))

    def test_the_autopilots_own_battery_protection_is_told_and_offered_as_warn_only(self):
        from robot import link_loss_audit as la
        audit = la.audit_config(self.config(BATT_FS_LOW_ACT=2, BATT_LOW_VOLT=10.5, BATT_FS_CRT_ACT=5,
                                            BATT_CRT_VOLT=9.9, BATT_ARM_VOLT=11.0, BATT_ARM_MAH=0,
                                            BATT2_MONITOR=4, BATT2_FS_LOW_ACT=1, BATT2_LOW_MAH=500))
        self.assertEqual(audit.level, 'safe')                         # the link-loss verdict is not changed
        self.assertIn('низький заряд → HOLD', audit.text)
        self.assertIn('критичний заряд → DISARM', audit.text)
        self.assertIn('ARM заборонено нижче 11 В', audit.text)
        self.assertIn('батарея 2: низький заряд → RTL', audit.text)
        changes = {c.name: (c.old, c.new) for c in audit.fix}
        self.assertEqual(changes, {'BATT_FS_LOW_ACT': (2, 0), 'BATT_FS_CRT_ACT': (5, 0), 'BATT_ARM_VOLT': (11.0, 0),
                                   'BATT2_FS_LOW_ACT': (1, 0)})
        self.assertEqual(audit.link_fix, ())

    def test_an_action_without_a_threshold_does_nothing_and_needs_no_change(self):
        from robot import link_loss_audit as la
        audit = la.audit_config(self.config(BATT_FS_LOW_ACT=2, BATT_LOW_VOLT=0, BATT_LOW_MAH=0))
        self.assertEqual(audit.fix, ())
        self.assertIn('лише попереджає', audit.text)

    def test_missing_parameters_are_no_error_and_no_block(self):
        from robot import link_loss_audit as la
        audit = la.audit_config(self.config())
        self.assertEqual((audit.level, audit.fix), ('safe', ()))
        self.assertNotIn('Батарея', audit.text)

    def test_the_parameters_are_read_only_for_a_monitored_battery_and_never_again_on_a_reconnect(self):
        import tempfile
        from robot import vehicle_config as vc
        from robot.link import LinkState
        from tests.test_teleop import StubJournal
        from tests.test_vehicle_config import ParamLink
        params = dict(sets.classic_skid(), BATT_MONITOR=4, BATT_FS_LOW_ACT=2, BATT_LOW_VOLT=10.5, BATT2_MONITOR=0)
        link = ParamLink(params)
        self.addCleanup(link.close)
        watch = vc.VehicleConfigWatch(link, StubJournal(), cache=vc.ConfigCache(tempfile.mkdtemp()),
                                      reader_factory=lambda lk: vc.ParamReader(lk, timeout_s=0.15, attempts=2))
        got = []
        watch.subscribe(got.append)
        watch.start()
        self.addCleanup(watch.close)
        self.assertTrue(wait_for(lambda: got, 10))
        self.assertEqual((got[0].params['BATT_FS_LOW_ACT'], got[0].partial), (2, False))
        self.assertIn('BATT_ARM_VOLT', link.requests)                 # monitored: its details asked
        self.assertNotIn('BATT2_FS_LOW_ACT', link.requests)           # not monitored: never asked
        first = len(link.requests)
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self.assertTrue(wait_for(lambda: len(got) >= 2, 10))
        self.assertFalse([n for n in link.requests[first:] if n.startswith('BATT')])

    def test_a_cache_without_the_battery_or_with_an_old_one_is_read_again(self):
        """Review 2026-12-24: a robot cached before S12 B5 (no BATT_*) or whose battery failsafe was changed
        elsewhere: the battery is read at the next program start, so the audit tells it."""
        import tempfile
        from robot import vehicle_config as vc
        from tests.test_teleop import StubJournal
        from tests.test_vehicle_config import ParamLink
        params = dict(sets.classic_skid(), BATT_MONITOR=4, BATT_FS_LOW_ACT=2, BATT_FS_CRT_ACT=5, BATT_LOW_VOLT=10.5,
                      BATT_CRT_VOLT=9.9, BATT2_MONITOR=0)
        folder = tempfile.mkdtemp()

        def start(robot_params):
            link = ParamLink(robot_params)
            self.addCleanup(link.close)
            watch = vc.VehicleConfigWatch(link, StubJournal(), cache=vc.ConfigCache(folder),
                                          reader_factory=lambda lk: vc.ParamReader(lk, timeout_s=0.15, attempts=2))
            got = []
            watch.subscribe(got.append)
            watch.start()
            self.addCleanup(watch.close)
            self.assertTrue(wait_for(lambda: got, 10))
            watch.close()
            return got[0]
        first = start(params)
        cache = vc.ConfigCache(folder)
        entry = cache.load(first.key)
        old = {n: v for n, v in entry['params'].items() if not n.startswith('BATT')}
        cache.save(first.key, old, entry.get('firmware'))
        again = start(params)
        self.assertEqual(again.params.get('BATT_FS_CRT_ACT'), 5)
        changed = dict(params, BATT_FS_CRT_ACT=0)                      # changed in Mission Planner meanwhile
        third = start(changed)
        self.assertEqual(third.params.get('BATT_FS_CRT_ACT'), 0)

    def test_the_rearm_offer_writes_only_the_link_loss_change(self):
        from robot import link_loss_audit as la
        audit = la.audit_config(self.config(FS_ACTION=2, BATT_FS_LOW_ACT=2, BATT_LOW_VOLT=10.5))
        self.assertEqual(audit.level, 'rearm')
        self.assertEqual([c.name for c in audit.link_fix], ['FS_ACTION'])
        self.assertEqual([c.name for c in audit.fix], ['FS_ACTION', 'BATT_FS_LOW_ACT'])
        _ = time
