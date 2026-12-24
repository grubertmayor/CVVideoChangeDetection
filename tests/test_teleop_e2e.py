"""S4.4: teleop end to end: fake joystick -> JoystickPoller -> ControlMapper -> Teleop -> MavLink -> fake_robot.

The user's TX12 layout: SA camera as a momentary button (toggle), SF arm on an axis (down = ON); no mode
switch (S4.6.2) and no estop (S4.6.3: DISARM is the stop).
"""
import multiprocessing
import os
import time

from tests import WatchdogTestCase
from tests.test_control_input import ARM, ESTOP, GUID, MODE, REV, SD, STR, THR, TX12, buttons_mapping
from tests.test_robot_link import wait_for
from tools.fake_robot import MODE_MANUAL

DISARM_RETRY_TEXT = 'DISARM повторюю: робот ще озброєний'

SF_UP, SF_DOWN = -1.0, 1.0


def burn():
    """One busy core (a spawned process): the detector's load, outside the teleop process."""
    x = 0
    while True:
        for i in range(20000):
            x += i * i


def stop_processes(procs):
    for proc in procs:
        proc.terminate()
    for proc in procs:
        proc.join(5)
SC_TOP, SC_MIDDLE = -1.0, 0.0


class Rig:
    def __init__(self, case, *robot_args, sf=SF_UP, sc=SC_TOP, cpu_load=False, mapping_=None, **teleop_settings):
        import shutil
        import tempfile
        from robot.control_input import ControlMapper, MappingStore
        from robot.joystick import FakeJoystickSource, JoystickPoller
        from robot.journal import Journal
        from robot.link import MavLink
        from robot.settings import JoystickSettings, LinkSettings, TeleopSettings
        from robot.telemetry import Telemetry
        from robot.teleop import Teleop
        from tests.robot_helpers import start_robot
        self.case = case
        folder = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, folder, True)
        store = MappingStore(folder)
        store.save(mapping_ or buttons_mapping())
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, sf), (MODE, sc), (ESTOP, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        self.robot = start_robot('--prearm-seconds', '0', *robot_args)
        case.addCleanup(self.robot.stop)
        self.link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=self.robot.port)).start()
        case.addCleanup(self.link.close)
        case.assertTrue(wait_for(lambda: self.link.status().target is not None, 3))
        self.telemetry = Telemetry(self.link)
        case.addCleanup(self.telemetry.close)
        self.journal = Journal(self.link)
        case.addCleanup(self.journal.close)
        case.assertTrue(wait_for(lambda: any(t.startswith('Стан:') for t in self.texts()), 3))
        js = JoystickSettings(joystick_rescan_s=0.1)
        self.poller = JoystickPoller(lambda: self.fake, js)
        self.mapper = ControlMapper(js, store)
        self.mapper.attach(self.poller)
        self.poller.start()
        case.addCleanup(self.poller.close)
        case.assertTrue(wait_for(lambda: self.mapper.snapshot().connected, 2))
        self.load = []
        if cpu_load:
            # the detector in its own process (docs/robot-control-plan.md, stage 7): every core busy
            ctx = multiprocessing.get_context('spawn')
            self.load = [ctx.Process(target=burn, daemon=True) for _ in range(os.cpu_count() or 2)]
            for proc in self.load:
                proc.start()
            case.addCleanup(stop_processes, self.load)
        self.teleop = Teleop(self.link, self.telemetry, self.journal, self.mapper,
                             TeleopSettings(**teleop_settings)).start()
        case.addCleanup(self.teleop.close)
        case.assertTrue(wait_for(lambda: self.teleop.status().sending, 2))

    def texts(self):
        return [e.text for e in self.journal.entries()]

    def entries(self, prefix):
        return [e for e in self.journal.entries() if e.text.startswith(prefix)]

    def axis(self, index, value):
        self.fake.set_axis(GUID, index, value)

    def press(self, button):
        self.fake.set_button(GUID, button, True)
        time.sleep(0.05)
        self.fake.set_button(GUID, button, False)
        time.sleep(0.03)

    def arm(self):
        self.axis(ARM, SF_UP)
        time.sleep(0.05)
        self.axis(ARM, SF_DOWN)
        self.case.assertTrue(wait_for(lambda: self.robot.armed, 3), self.texts())

    def drive(self, thr=0.6, steer=0.0):
        self.axis(THR, thr)
        self.axis(STR, steer)


# --- rate -------------------------------------------------------------------------------------------
class RateTest(WatchdogTestCase):
    def measure(self, rig):
        n0 = rig.robot.rx_counts.get('MANUAL_CONTROL', 0)
        t0 = time.perf_counter()
        time.sleep(10.0)
        n = rig.robot.rx_counts.get('MANUAL_CONTROL', 0) - n0
        dt = time.perf_counter() - t0
        st = rig.teleop.status()
        print('\nteleop 10 s{}: robot received {:.1f}/s, sender {:.1f} Hz, p50 {:.1f} ms, p95 {:.1f} ms, '
              'max {:.1f} ms, skipped {}'.format(' with {} CPU load processes'.format(len(rig.load))
                                                 if rig.load else '', n / dt, st.rate_hz,
                                                 st.interval_p50_s * 1e3, st.interval_p95_s * 1e3,
                                                 st.interval_max_s * 1e3, st.skipped_slots))
        return n / dt, st

    # the default rate (S12 T2: 40 Hz, was 25), +-10 %; p95 within one period + 5 ms (was 45 ms at 25 Hz)
    def test_25_hz_for_10_s(self):
        from robot.settings import TeleopSettings
        rate = TeleopSettings.control_rate_hz
        rig = Rig(self)
        received, st = self.measure(rig)
        self.assertAlmostEqual(received, rate, delta=0.1 * rate)
        self.assertAlmostEqual(st.rate_hz, rate, delta=0.1 * rate)
        self.assertLess(st.interval_p95_s, 1.0 / rate + 0.005)

    def test_25_hz_with_cpu_load_processes(self):
        from robot.settings import TeleopSettings
        rate = TeleopSettings.control_rate_hz
        rig = Rig(self, cpu_load=True)
        received, st = self.measure(rig)
        self.assertAlmostEqual(received, rate, delta=0.1 * rate)
        self.assertAlmostEqual(st.rate_hz, rate, delta=0.1 * rate)
        self.assertLess(st.interval_p95_s, 0.080)


# --- fields reach the robot -------------------------------------------------------------------------
class DriveTest(WatchdogTestCase):
    def test_forward_and_right_turn(self):
        rig = Rig(self)
        rig.arm()
        rig.drive(thr=0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.4, 3))
        self.assertGreater(rig.robot.manual_x, 500)                   # Generic: x = throttle
        self.assertEqual(rig.robot.manual_y, 0)
        rig.drive(thr=-0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed < -0.4, 3))  # reverse
        rig.drive(thr=0.0, steer=0.6)
        self.assertTrue(wait_for(lambda: rig.robot.yaw_rate > 0.5, 3))   # right = clockwise, in place
        self.assertGreater(rig.robot.manual_y, 500)
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 3))
        rig.drive(thr=0.0, steer=-0.6)
        self.assertTrue(wait_for(lambda: rig.robot.yaw_rate < -0.5, 3))


# --- arm ------------------------------------------------------------------------------------------
class ArmTest(WatchdogTestCase):
    def test_arm_only_with_neutral_sticks(self):
        rig = Rig(self)
        rig.drive(thr=0.5)                     # stick forward (the output is 0: blocked until an ARM, S4.6.3)
        time.sleep(0.1)
        rig.axis(ARM, SF_DOWN)
        self.assertTrue(wait_for(lambda: rig.entries('Арм відхилено: газ не в нулі'), 2), rig.texts())
        time.sleep(0.3)
        self.assertFalse(rig.robot.armed)
        rig.drive(thr=0.0)                                            # sticks centred, SF still down: nothing
        time.sleep(0.4)
        self.assertFalse(rig.robot.armed)
        rig.arm()                                                     # a fresh OFF -> ON edge

    def test_steering_not_centred_rejects_arm(self):
        rig = Rig(self)
        rig.drive(thr=0.0, steer=0.5)
        time.sleep(0.1)
        rig.axis(ARM, SF_DOWN)
        self.assertTrue(wait_for(lambda: rig.entries('Арм відхилено: кермо не в нулі'), 2), rig.texts())
        self.assertFalse(rig.robot.armed)

    def test_denied_by_the_robot_paired_with_its_statustext(self):
        rig = Rig(self, '--prearm-seconds', '60')
        rig.axis(ARM, SF_DOWN)
        self.assertTrue(wait_for(lambda: rig.entries('ARM відхилено автопілотом (DENIED)'), 3), rig.texts())
        entry = rig.entries('ARM відхилено автопілотом (DENIED)')[0]
        self.assertTrue(wait_for(lambda: any('PreArm: initialising' in r for r in entry.related), 2), entry)
        self.assertFalse(rig.robot.armed)

    def test_sf_down_at_start_does_not_arm(self):
        rig = Rig(self, sf=SF_DOWN)
        time.sleep(0.5)
        self.assertFalse(rig.robot.armed)
        self.assertEqual(rig.entries('ARM'), [])                # not even tried
        rig.arm()


# --- DISARM is the stop (S4.6.3) ------------------------------------------------------------------
class DisarmTest(WatchdogTestCase):
    def moving(self, *robot_args, **settings):
        rig = Rig(self, *robot_args, **settings)
        rig.arm()
        rig.drive(thr=0.8)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.6, 3))
        return rig

    def test_sf_disarm_while_driving_stops_and_needs_a_fresh_arm(self):
        rig = self.moving()
        t0 = time.perf_counter()
        rig.axis(ARM, SF_UP)
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1, step=0.005))
        t_neutral = time.perf_counter() - t0
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 2), rig.texts())
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 2))
        print('\nSF disarm: neutral at the robot {:.0f} ms after SF up, stopped {:.2f} s after'.format(
            t_neutral * 1e3, time.perf_counter() - t0))
        self.assertLess(t_neutral, 0.2)
        self.assertEqual(rig.robot.mode, 0)                            # no mode change
        rig.drive(thr=0.9, steer=0.5)                                  # sticks moved while disarmed
        time.sleep(0.5)
        self.assertEqual((rig.robot.manual_x, rig.robot.manual_y), (0, 0))
        rig.axis(ARM, SF_DOWN)                                         # fresh edge, sticks not at zero
        self.assertTrue(wait_for(lambda: rig.entries('Арм відхилено'), 2), rig.texts())
        self.assertFalse(rig.robot.armed)
        rig.drive(thr=0.0, steer=0.0)
        rig.arm()
        rig.drive(thr=0.5)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.3, 3))
        self.assertTrue(rig.entries('DISARM прийнято (нашою командою)'), rig.texts())

    def test_disarm_on_the_move_where_a_normal_disarm_is_denied(self):
        rig = self.moving('--deny-disarm-moving')
        rig.axis(ARM, SF_UP)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 2), rig.texts())
        self.assertFalse(rig.entries('DISARM відхилено'), rig.texts())
        self.assertFalse(any('примус' in t for t in rig.texts()), rig.texts())

    def test_disarm_while_turning_in_place(self):
        rig = Rig(self, '--deny-disarm-moving')
        rig.arm()
        rig.drive(thr=0.0, steer=0.8)
        self.assertTrue(wait_for(lambda: abs(rig.robot.yaw_rate) > 0.5, 3))
        rig.axis(ARM, SF_UP)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 2), rig.texts())
        self.assertTrue(wait_for(lambda: rig.robot.manual_y == 0, 1))

    def test_software_stop_while_driving(self):
        rig = self.moving('--deny-disarm-moving')
        t0 = time.perf_counter()
        rig.mapper.software_stop(source='Клавіатура: Пробіл')
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1, step=0.005))
        self.assertLess(time.perf_counter() - t0, 0.2)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 2), rig.texts())
        self.assertTrue(rig.entries('Клавіатура: Пробіл → СТОП'), rig.texts())
        rig.drive(thr=0.0)                                             # SF still down: no driving
        time.sleep(0.2)
        rig.drive(thr=0.6)
        time.sleep(0.4)
        self.assertEqual((rig.robot.armed, rig.robot.manual_x), (False, 0))
        rig.drive(thr=0.0)
        rig.arm()                                                      # SF up -> down
        rig.drive(thr=0.5)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.3, 3))


# --- S11 A1: DISARM intent survives a 5 s outage (fake_robot, both directions) ----------------------
class ArmingDuringOutageTest(WatchdogTestCase):
    def armed_rig(self):
        """Arm on a live link, then drop both directions for 5 s before touching the switch."""
        from robot.link import LinkState
        rig = Rig(self)
        rig.arm()
        rig.robot.outage(5)
        self.assertTrue(wait_for(lambda: rig.link.state == LinkState.LOST, 4), rig.texts())
        return rig

    def counts(self, rig):
        return dict(rig.robot.arm_disarm_counts)

    def toggles(self, rig, final_up):
        for i in range(100):
            up = (i % 2 == 0) if final_up else (i % 2 == 1)
            rig.axis(ARM, SF_UP if up else SF_DOWN)
            time.sleep(0.01)
        rig.axis(ARM, SF_UP if final_up else SF_DOWN)   # the final position is what matters

    def test_armed_disarm_during_outage_is_sent_after_reconnect(self):
        rig = self.armed_rig()
        rig.axis(ARM, SF_UP)
        time.sleep(5.3)                                  # the robot is silent both ways for 5 s
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3), rig.texts())
        c = self.counts(rig)
        self.assertEqual(c['ARM'], 1)                    # only the initial ARM
        self.assertGreaterEqual(c['DISARM'], 1)
        self.assertLessEqual(c['DISARM'], 4)             # retries <=1/s, not a burst
        self.assertTrue(wait_for(lambda: DISARM_RETRY_TEXT in rig.texts(), 2), rig.texts())

    def test_100_toggles_ending_disarm_one_disarm_not_a_burst(self):
        rig = self.armed_rig()
        self.toggles(rig, final_up=True)
        time.sleep(5.3)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3), rig.texts())
        c = self.counts(rig)
        self.assertEqual(c['ARM'], 1)
        self.assertGreaterEqual(c['DISARM'], 1)
        self.assertLessEqual(c['DISARM'], 4)

    def test_100_toggles_ending_arm_zero_commands_robot_stays_armed(self):
        rig = self.armed_rig()
        self.toggles(rig, final_up=False)
        time.sleep(5.3)
        time.sleep(1.0)
        self.assertTrue(rig.robot.armed)
        c = self.counts(rig)
        self.assertEqual(c['ARM'], 1)
        self.assertEqual(c['DISARM'], 0)

    def test_disarm_then_arm_during_outage_zero_commands_after(self):
        rig = self.armed_rig()
        rig.axis(ARM, SF_UP)
        time.sleep(0.2)
        rig.axis(ARM, SF_DOWN)
        time.sleep(5.3)
        time.sleep(1.0)
        self.assertTrue(rig.robot.armed)
        c = self.counts(rig)
        self.assertEqual(c['ARM'], 1)
        self.assertEqual(c['DISARM'], 0)

    def test_disarmed_arm_during_outage_never_sent_later(self):
        rig = Rig(self, sf=SF_UP)
        rig.robot.outage(5)
        from robot.link import LinkState
        self.assertTrue(wait_for(lambda: rig.link.state == LinkState.LOST, 4), rig.texts())
        rig.axis(ARM, SF_DOWN)
        time.sleep(5.3)
        time.sleep(1.0)
        self.assertFalse(rig.robot.armed)
        c = self.counts(rig)
        self.assertEqual(c['ARM'], 0)
        self.assertEqual(c['DISARM'], 0)
        rig.axis(ARM, SF_UP)
        time.sleep(0.1)
        rig.axis(ARM, SF_DOWN)                           # a fresh ARM edge with a live link
        self.assertTrue(wait_for(lambda: rig.robot.armed, 3), rig.texts())
        self.assertEqual(self.counts(rig)['ARM'], 1)


# --- reverse (S4.6.4) ------------------------------------------------------------------------------
class ReverseTest(WatchdogTestCase):
    """fake_robot (Generic): right stick up drives towards the rear camera; left stick right turns its view
    right, i.e. clockwise from above (yaw rate > 0), pivoting and driving."""

    def rig(self, rule='camera'):
        from tests.test_control_input import reverse_mapping
        rig = Rig(self, mapping_=reverse_mapping(), reverse_steering=rule)
        rig.arm()
        return rig

    def test_camera_rule_on_fake_robot(self):
        rig = self.rig()
        rig.axis(REV, 1.0)                                             # SB down at standstill
        self.assertTrue(wait_for(lambda: rig.teleop.status().reverse, 1))
        self.assertTrue(rig.entries('Пульт: SB → РЕВЕРС увімкнено'), rig.texts())
        rig.drive(thr=0.0, steer=0.6)                                  # pivot right
        self.assertTrue(wait_for(lambda: rig.robot.yaw_rate > 0.3, 2))
        rig.drive(thr=0.0, steer=0.0)
        time.sleep(0.3)
        rig.drive(thr=0.6, steer=0.0)                                  # towards the rear camera
        self.assertTrue(wait_for(lambda: rig.robot.speed < -0.3, 3))
        rig.drive(thr=0.6, steer=0.6)                                  # driving, stick right
        self.assertTrue(wait_for(lambda: rig.robot.yaw_rate > 0.3, 2))
        rig.drive(thr=0.6, steer=-0.6)
        self.assertTrue(wait_for(lambda: rig.robot.yaw_rate < -0.3, 2))

    def test_mirror_rule_on_fake_robot(self):
        rig = self.rig('mirror')
        rig.axis(REV, 1.0)
        self.assertTrue(wait_for(lambda: rig.teleop.status().reverse, 1))
        rig.drive(thr=0.6, steer=0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed < -0.3 and rig.robot.yaw_rate < -0.3, 3))

    def test_toggle_while_driving_waits_for_neutral(self):
        rig = self.rig()
        rig.drive(thr=0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.3, 3))
        rig.axis(REV, 1.0)
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1))
        self.assertTrue(rig.entries('Пульт: SB → реверс зміниться, коли стіки будуть у центрі'), rig.texts())
        self.assertFalse(rig.teleop.status().reverse)
        time.sleep(0.3)
        self.assertEqual(rig.robot.manual_x, 0)
        rig.drive(thr=0.0)
        self.assertTrue(wait_for(lambda: rig.teleop.status().reverse, 1))
        rig.drive(thr=0.6)
        self.assertTrue(wait_for(lambda: rig.robot.manual_x < -300, 1))


# --- joystick lost --------------------------------------------------------------------------------
class JoystickLostTest(WatchdogTestCase):
    def test_unplug_while_driving(self):
        rig = Rig(self)
        rig.arm()
        rig.drive(thr=0.8)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.6, 3))
        t0 = time.perf_counter()
        rig.fake.unplug(GUID)
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1, step=0.005))
        t_neutral = time.perf_counter() - t0
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 3))
        t_stop = time.perf_counter() - t0
        # S9.0 (was: silence after neutral_on_loss_s, then the robot's control-timeout failsafe): the robot may be
        # armed, so the neutral goes on at the normal rate and its failsafe never fires
        time.sleep(1.0)
        self.assertIsNotNone(rig.robot.last_manual)
        t_last = rig.robot.last_manual - t0
        t_now = time.perf_counter() - t0
        print('\nunplug: neutral at the robot {:.0f} ms, stopped {:.2f} s, last MANUAL_CONTROL {:.2f} s of {:.2f} s, '
              'failsafe "{}"'.format(t_neutral * 1e3, t_stop, t_last, t_now, rig.robot.failsafe))
        self.assertLess(t_neutral, 0.15)
        self.assertGreater(t_last, t_now - 0.1)                        # still sending, never silent
        self.assertNotEqual(rig.robot.failsafe, 'Control timeout: motors neutral')
        self.assertEqual(rig.robot.manual_x, 0)
        self.assertTrue(rig.robot.armed)
        self.assertEqual(rig.robot.mode, MODE_MANUAL)                  # S5: and no mode change


# --- modes ----------------------------------------------------------------------------------------
class ModeTest(WatchdogTestCase):
    def test_arm_from_hold_sets_manual_first(self):
        # S4.6.2: no mode switch; the program sets MANUAL on every ARM
        rig = Rig(self)
        rig.robot._set_mode(1, time.perf_counter())                   # HOLD
        self.assertTrue(wait_for(lambda: rig.link.status().custom_mode == 1, 3))     # its HEARTBEAT (1 Hz)
        rig.arm()
        self.assertEqual(rig.robot.mode, 0)
        self.assertTrue(wait_for(lambda: rig.entries('Режим HOLD → MANUAL (нашою командою)'), 3), rig.texts())
        rig.drive(thr=0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.4, 3))

    def test_failsafe_mode_change_is_not_ours(self):
        rig = Rig(self)
        rig.arm()
        self.assertTrue(wait_for(lambda: rig.entries('Озброєно (нашою командою)'), 3), rig.texts())
        rig.robot._set_mode(1, time.perf_counter())                   # another GCS / the autopilot itself
        self.assertTrue(wait_for(lambda: rig.entries('Режим MANUAL → HOLD (змінено не нами)'), 3), rig.texts())
        self.assertTrue(wait_for(lambda: rig.entries('Режим HOLD змінено не нами; щоб їхати'), 3), rig.texts())
        time.sleep(0.5)
        self.assertEqual(rig.robot.mode, 1)                            # not switched back by teleop


# --- battery (S5.3) ---------------------------------------------------------------------------------
class BatteryTest(WatchdogTestCase):
    """fake_robot's battery sags 0.8 V at full throttle: warnings in the journal and the status, with the 3 s
    hold and the hysteresis; the robot is never told to do anything about it."""

    def battery_entries(self, rig):
        return [(e.level, e.text) for e in rig.journal.entries() if e.text.startswith('Батарея')]

    def test_sag_under_full_throttle_warns_low_then_recovers(self):
        rig = Rig(self, '--battery-start-v', '11.2')        # 3.73 V per cell at rest, 33 %
        rig.arm()
        for _ in range(2):                                   # short bursts: sag below 3.5 V for < 3 s
            rig.drive(thr=1.0)
            time.sleep(2.0)
            rig.drive(thr=0.0)
            time.sleep(1.5)
        self.assertEqual(self.battery_entries(rig), [])
        rig.drive(thr=1.0)                                   # 10.4 V = 3.47 V per cell, held
        self.assertTrue(wait_for(lambda: self.battery_entries(rig), 6), rig.texts())
        level, text = self.battery_entries(rig)[0]
        self.assertEqual(level, 'ПОПЕРЕДЖЕННЯ')
        self.assertTrue(text.startswith('Батарея низька: 10.'), text)
        self.assertIn('(3S оцінка, 3.4', text)
        self.assertIn(', 33 %', text)
        st = rig.teleop.status()
        self.assertEqual(st.battery_level, 'low')
        self.assertTrue(st.battery_warning.startswith('БАТАРЕЯ НИЗЬКА: 10.'), st.battery_warning)
        self.assertTrue(rig.robot.armed)                    # warnings only
        self.assertEqual(rig.robot.mode, MODE_MANUAL)
        self.assertGreater(rig.robot.speed, 0.6)            # still driving
        rig.drive(thr=0.0)
        self.assertTrue(wait_for(lambda: len(self.battery_entries(rig)) == 2, 6), rig.texts())
        level, text = self.battery_entries(rig)[1]
        self.assertEqual(level, 'ІНФО')
        self.assertTrue(text.startswith('Батарея: заряд відновився: 11.'), text)
        self.assertIsNone(rig.teleop.status().battery_warning)

    def test_draining_battery_ends_critical_and_the_robot_keeps_driving(self):
        # 12.6 V at rest falling 0.2 V/s from fake_robot's boot: remaining <= 20 % after 8.4 s, <= 10 % after 10.5 s
        rig = Rig(self, '--battery-drain', '0.2')
        rig.arm()
        self.assertEqual(self.battery_entries(rig), [])     # still ok when driving starts
        rig.drive(thr=0.5)
        self.assertTrue(wait_for(lambda: any(level == 'КРИТИЧНО' for level, _t in self.battery_entries(rig)), 20),
                        rig.texts())
        self.assertEqual([level for level, _t in self.battery_entries(rig)], ['ПОПЕРЕДЖЕННЯ', 'КРИТИЧНО'])
        self.assertEqual(rig.teleop.status().battery_level, 'critical')
        self.assertTrue(rig.robot.armed)
        self.assertEqual(rig.robot.mode, MODE_MANUAL)
        self.assertGreater(rig.robot.speed, 0.3)


# --- close ----------------------------------------------------------------------------------------
class CloseTest(WatchdogTestCase):
    def test_close_while_driving_does_not_disarm(self):
        rig = Rig(self)
        rig.arm()
        rig.drive(thr=0.8)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.6, 3))
        t0 = time.perf_counter()
        rig.teleop.close()
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1))
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 3))
        print('\nclose while driving: stopped {:.2f} s after close()'.format(time.perf_counter() - t0))
        self.assertTrue(rig.robot.armed)

