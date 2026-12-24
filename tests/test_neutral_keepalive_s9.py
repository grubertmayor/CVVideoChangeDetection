"""S9.0: never go silent while the robot is (or may be) armed.

bucefal2 (2026-12-15, S7 report): after a reconnect the configuration was not ready, the plan became wait / blocked,
teleop sent nothing for 2.7-3.4 s while the robot was armed and its RC failsafe (FS_ACTION 5 = Terminate) disarmed
it. Now the last plan that worked for the same robot uid keeps sending neutral (trim / zero sticks)."""
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from tests.test_teleop import Base, StubControl, StubJournal, StubTelemetry, intervals

RATE_HZ = 25.0               # pinned: these tests check the keep-alive, not the default rate (S12 T2 made it 40)
PERIOD = 1.0 / RATE_HZ
# «no gap > 1 send period» = no send slot missing: a missing slot is a gap of 2 periods (80 ms); a late wake-up on
# Windows under the full suite's load gives single gaps of 60-63 ms (measured), which are not a missing message
MAX_GAP = 2 * PERIOD


def _direct():
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900), ChannelMap(1, 'steering', 1100, 1500, 1900)),
                     verified=True, source='stand_test')


def _rc_plan(arm='autopilot'):
    from robot.rc_override import ControlPlan
    return ControlPlan('rc_override', mapping=_direct(), arm=arm)


def _blocked():
    from robot.rc_override import ControlPlan
    return ControlPlan('blocked', why='мотори: не знайдено; поведінка невідома')


def _chans(msg):
    return msg.chan3_raw, msg.chan1_raw


class KeepNeutralTest(Base):
    def rig(self, *args, **settings):
        settings.setdefault('control_rate_hz', RATE_HZ)
        return super().rig(*args, **settings)

    def _drive(self, plan=None, key='uid-A'):
        self.rig()
        self.link.armed = True
        self.teleop.set_plan(plan or _rc_plan(), robot=key)
        with self.teleop._lock:
            self.teleop._neutral = False                 # ARM granted earlier
            self.teleop._operator_armed = True           # S12 B8: by the operator, in this session
        self.control.set(throttle=0.5)
        self.assertTrue(wait_for(lambda: self.last() is not None and getattr(self.last(), 'chan3_raw', 0) > 1600, 2))

    def _stop_driving(self):
        """S12 B3: the operator's DISARM ends driving (the stub robot stays armed: it may be armed)."""
        from robot.control_input import STOP
        self.control.request(STOP)
        self.assertTrue(wait_for(lambda: not self.teleop.driving(), 1))

    def test_while_driving_a_blocked_reread_keeps_the_plan_in_use(self):
        """S12 B3 (user, 2026-12-23): a re-read that failed never stops a robot that is being driven."""
        self._drive()
        self.teleop.reconfirm()                          # LOST -> CONNECTED
        t0 = time.perf_counter()
        self.teleop.set_plan(_blocked(), robot='uid-A')  # the re-read timed out: «мотори: не знайдено»
        time.sleep(1.0)
        after = [(t, m) for t, m in self.link.sent if t > t0 + 0.03]
        self.assertTrue(all(_chans(m) == (1700, 1500) for _t, m in after), [_chans(m) for _t, m in after][:5])
        self.assertLess(max(intervals([t for t, _m in self.link.sent if t > t0 - 0.2])), MAX_GAP)
        self.assertIn('DISARM', self.teleop.status().deferred)

    def test_armed_reconnect_then_blocked_config_keeps_sending_trim(self):
        self._drive()
        self._stop_driving()                             # S12 B3: not driving, the robot may still be armed
        self.teleop.reconfirm()                          # LOST -> CONNECTED
        t0 = time.perf_counter()
        self.teleop.set_plan(_blocked(), robot='uid-A')  # the re-read timed out: «мотори: не знайдено»
        time.sleep(1.5)
        after = [(t, m) for t, m in self.link.sent if t > t0 + 0.03]
        self.assertGreaterEqual(len(after), int(1.4 / PERIOD))
        self.assertTrue(all(_chans(m) == (1500, 1500) for _t, m in after), [_chans(m) for _t, m in after][:5])
        gaps = intervals([t for t, _m in self.link.sent if t > t0 - 0.2])
        self.assertLess(max(gaps), MAX_GAP, max(gaps))
        st = self.teleop.status()
        self.assertTrue(st.sending)
        self.assertIn('нейтраль', st.output_note)
        notes = [t for t in self.journal.texts() if 'остання робоча схема' in t]
        self.assertEqual(len(notes), 1, self.journal.texts())
        self.assertIn('мотори: не знайдено', notes[0])

    def test_sticks_stay_blocked_and_arm_is_refused(self):
        self._drive()
        self.teleop.set_plan(_blocked(), robot='uid-A')
        self._stop_driving()                             # S12 B3: the blocked plan applies at DISARM
        self.control.set(throttle=0.9)
        time.sleep(0.3)
        self.assertEqual(_chans(self.last()), (1500, 1500))
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: any(t.startswith('Арм відхилено: мотори') for t in self.journal.texts()), 1))

    def test_wait_plan_keeps_neutral_too_manual_control(self):
        from robot import profiles
        from robot.rc_override import ControlPlan, WAIT_CONFIG
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.armed = True
        self.teleop.set_plan(ControlPlan('manual_control'), robot='uid-A')
        self.control.set(throttle=0.5)
        self.assertTrue(wait_for(lambda: self.last() is not None and getattr(self.last(), 'z', 0) == 500, 2))
        self._stop_driving()                             # S12 B3: while driving the wait plan would wait for DISARM
        t0 = time.perf_counter()
        self.teleop.set_plan(WAIT_CONFIG, robot='uid-A')
        time.sleep(0.8)
        after = [m for t, m in self.link.sent if t > t0 + 0.03]
        self.assertTrue(after)
        self.assertTrue(all(m.get_type() == 'MANUAL_CONTROL' and (m.x, m.y, m.z, m.r) == (0, 0, 0, 0) for m in after))
        self.assertLess(max(intervals([t for t, _m in self.link.sent if t > t0 - 0.2])), MAX_GAP)

    def test_first_connect_without_a_working_plan_sends_nothing_and_never_arms(self):
        self.rig()
        self.link.armed = True
        self.teleop.set_plan(_blocked(), robot='uid-A')
        time.sleep(0.1)                                  # a tick before set_plan sends with no plan (as before S9)
        t0 = time.perf_counter()
        self.control.request('arm')
        time.sleep(0.4)
        self.assertEqual(self.link.manual(t0), [])
        self.assertEqual(self.link.cmds(), [])
        self.assertTrue(any(t.startswith('Арм відхилено') for t in self.journal.texts()))

    def test_another_robot_gets_nothing(self):
        self._drive(key='uid-A')
        t0 = time.perf_counter()
        self.teleop.set_plan(_blocked(), robot='uid-B')
        time.sleep(0.4)
        self.assertEqual([m for t, m in self.link.sent if t > t0 + 0.05], [])

    def test_disarmed_robot_keeps_the_old_silence(self):
        self._drive()
        self.link.armed = False
        t0 = time.perf_counter()
        self.teleop.set_plan(_blocked(), robot='uid-A')
        time.sleep(0.4)
        self.assertEqual([m for t, m in self.link.sent if t > t0 + 0.05], [])

    def test_software_arm_keeps_trim_even_with_the_autopilot_disarmed(self):
        # raw RCIN pass-through holds the last PWM forever without a receiver: silence would keep the wheels going
        self._drive(_rc_plan('software'))
        self.link.armed = False
        t0 = time.perf_counter()
        self.teleop.set_plan(_blocked(), robot='uid-A')
        time.sleep(0.4)
        after = [m for t, m in self.link.sent if t > t0 + 0.03]
        self.assertTrue(after)
        self.assertTrue(all(_chans(m) == (1500, 1500) for m in after))


class JoystickLostWhileArmedTest(Base):
    def rig(self, *args, **settings):
        settings.setdefault('control_rate_hz', RATE_HZ)
        return super().rig(*args, **settings)

    def test_unplugged_joystick_keeps_neutral_while_armed(self):
        self.rig(neutral_on_loss_s=0.3)
        self.link.armed = True
        self.control.set(throttle=0.8)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 800, 1))
        t_lost = time.perf_counter()
        self.control.set(connected=False, throttle=0.0)
        time.sleep(1.2)
        after = [(t, m) for t, m in self.link.sent if t > t_lost + 0.03]
        self.assertGreater(after[-1][0] - t_lost, 1.1)                       # not silence after 0.3 s
        self.assertTrue(all(m.x == 0 and m.y == 0 for _t, m in after))
        self.assertLess(max(intervals([t for t, _m in after])), MAX_GAP)
        self.assertIn('пульт', self.teleop.status().output_note)
        self.link.armed = False                                              # disarmed: the old silence again
        time.sleep(0.2)
        t1 = time.perf_counter()
        time.sleep(0.3)
        self.assertEqual(self.link.manual(t1), [])


class Bucefal2ReplicaTest(WatchdogTestCase):
    """fake_robot as bucefal2: pass-through outputs, no receiver, RC failsafe on with FS_ACTION 5 (Terminate = disarm),
    RC_FS_TIMEOUT 1.0. Armed and driving by RC override; then the configuration is blocked for 3 s (S7: 2.7-3.4 s)."""

    def test_blocked_configuration_while_armed_does_not_disarm(self):
        from robot.journal import Journal
        from robot.link import MavLink
        from robot.settings import LinkSettings, TeleopSettings
        from robot.telemetry import Telemetry
        from robot.teleop import Teleop
        from tests.robot_helpers import start_robot
        robot = start_robot('--outputs', 'passthrough', '--prearm-seconds', '0', '--param', 'FS_ACTION=5',
                            '--param', 'RC_FS_TIMEOUT=1.0')
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port)).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().target is not None, 3))
        telemetry = Telemetry(link)
        self.addCleanup(telemetry.close)
        journal = Journal(link)
        self.addCleanup(journal.close)
        control = StubControl()
        teleop = Teleop(link, telemetry, journal, control, TeleopSettings(control_rate_hz=RATE_HZ))
        teleop.set_plan(_rc_plan(), robot='sysid1-fa4e')
        teleop.start()
        self.addCleanup(teleop.close)
        control.request('arm')
        self.assertTrue(wait_for(lambda: robot.armed, 5))
        control.set(throttle=0.5)
        self.assertTrue(wait_for(lambda: robot.rc_in[3] > 1600, 3))
        teleop.reconfirm()
        teleop.set_plan(_blocked(), robot='sysid1-fa4e')
        t0 = time.perf_counter()
        disarmed_at = None
        while time.perf_counter() - t0 < 3.4:
            if not robot.armed and disarmed_at is None:
                disarmed_at = time.perf_counter() - t0
            time.sleep(0.05)
        self.assertIsNone(disarmed_at, 'disarmed {:.2f} s after the block'.format(disarmed_at or 0))
        self.assertGreater(robot.rc_in[3], 1600)        # S12 B3: the operator drives on; the block waits for DISARM
        self.assertEqual(robot.mode, 0)                                      # still MANUAL


class FakeTerminateTest(WatchdogTestCase):
    def test_fake_robot_fs_action_5_disarms_on_silence(self):
        """The replica itself: with nothing sent, FS_ACTION 5 disarms after RC_FS_TIMEOUT (what bucefal2 did)."""
        from tests.robot_helpers import start_robot
        robot = start_robot('--outputs', 'passthrough', '--prearm-seconds', '0', '--param', 'FS_ACTION=5')
        self.addCleanup(robot.stop)
        t0 = time.perf_counter()
        robot._arm(True, t0)
        self.assertTrue(robot.armed)
        self.assertTrue(wait_for(lambda: not robot.armed, 3))
        self.assertGreater(time.perf_counter() - t0, 0.5)
