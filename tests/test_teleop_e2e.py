"""S4.4: teleop end to end: fake joystick -> JoystickPoller -> ControlMapper -> Teleop -> MavLink -> fake_robot.

The user's TX12 layout: SD estop and SA camera as momentary buttons (toggle), SF arm on an axis (down = ON),
SC mode on an axis (top MANUAL, middle HOLD).
"""
import multiprocessing
import os
import time

from tests import WatchdogTestCase
from tests.test_control_input import ARM, ESTOP, GUID, MODE, SD, STR, THR, TX12, buttons_mapping
from tests.test_robot_link import wait_for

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
    def __init__(self, case, *robot_args, sf=SF_UP, sc=SC_TOP, cpu_load=False, **teleop_settings):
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
        store.save(buttons_mapping())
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

    def test_25_hz_for_10_s(self):
        rig = Rig(self)
        received, st = self.measure(rig)
        self.assertAlmostEqual(received, 25.0, delta=2.5)
        self.assertAlmostEqual(st.rate_hz, 25.0, delta=2.5)
        self.assertLess(st.interval_p95_s, 0.045)

    def test_25_hz_with_cpu_load_processes(self):
        rig = Rig(self, cpu_load=True)
        received, st = self.measure(rig)
        self.assertAlmostEqual(received, 25.0, delta=2.5)
        self.assertAlmostEqual(st.rate_hz, 25.0, delta=2.5)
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
        rig.drive(thr=0.0)
        time.sleep(0.1)
        rig.drive(thr=0.5)                                            # throttle passes zero, then forward
        self.assertTrue(wait_for(lambda: rig.mapper.snapshot().throttle > 0.4, 1))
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
        rig.drive(steer=0.0)
        time.sleep(0.1)
        rig.drive(thr=0.0, steer=0.5)
        self.assertTrue(wait_for(lambda: rig.mapper.snapshot().steering > 0.4, 1))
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


# --- estop ----------------------------------------------------------------------------------------
class EstopTest(WatchdogTestCase):
    def moving(self, *robot_args, **settings):
        rig = Rig(self, *robot_args, **settings)
        rig.arm()
        rig.drive(thr=0.8)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.6, 3))
        return rig

    def test_estop_stops_disarms_and_needs_a_fresh_arm(self):
        rig = self.moving()
        t0 = time.perf_counter()
        rig.press(SD)
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1, step=0.005))
        t_neutral = time.perf_counter() - t0
        self.assertTrue(wait_for(lambda: not rig.robot.armed and rig.robot.mode == 1, 2), rig.texts())
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 2))
        print('\nestop: neutral at the robot {:.0f} ms after the SD press, stopped {:.2f} s after'.format(
            t_neutral * 1e3, time.perf_counter() - t0))
        self.assertLess(t_neutral, 0.2)
        rig.drive(thr=0.9)                                            # sticks moved while estop is ON
        time.sleep(0.5)
        self.assertEqual((rig.robot.manual_x, abs(rig.robot.speed) < 0.05), (0, True))
        rig.press(SD)                                                 # estop OFF
        time.sleep(0.3)
        self.assertFalse(rig.robot.armed)                              # SF still down: no arm
        self.assertEqual(rig.robot.manual_x, 0)                        # throttle held until it passes zero
        rig.robot._set_mode(0, time.perf_counter())                   # MANUAL again (SC edge in practice)
        rig.axis(ARM, SF_UP)
        time.sleep(0.1)
        rig.axis(ARM, SF_DOWN)                                         # fresh edge, but throttle not at zero
        self.assertTrue(wait_for(lambda: rig.entries('Арм відхилено'), 2))
        self.assertFalse(rig.robot.armed)
        rig.drive(thr=0.0)
        rig.arm()
        rig.drive(thr=0.5)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.3, 3))

    def test_force_disarm_when_denied_while_moving(self):
        rig = self.moving('--deny-disarm-moving')
        rig.press(SD)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3), rig.texts())
        texts = rig.texts()
        self.assertTrue(wait_for(lambda: any(t.startswith('DISARM (примусово) прийнято')
                                             for t in rig.texts()), 2), texts)
        denied = rig.entries('DISARM відхилено автопілотом (DENIED)')
        self.assertEqual(len(denied), 1, rig.texts())
        self.assertTrue(wait_for(lambda: any('Disarm denied: moving' in r for r in denied[0].related), 2), denied)
        self.assertTrue(rig.entries('Аварійна зупинка: DISARM DENIED — примусове роззброєння'))

    def test_force_disarm_while_turning_in_place(self):
        rig = Rig(self, '--deny-disarm-moving')
        rig.arm()
        rig.drive(thr=0.0, steer=0.8)
        self.assertTrue(wait_for(lambda: abs(rig.robot.yaw_rate) > 0.5, 3))
        rig.press(SD)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3), rig.texts())
        self.assertTrue(wait_for(lambda: rig.entries('DISARM (примусово) прийнято'), 2), rig.texts())

    def test_no_force_when_disabled(self):
        rig = self.moving('--deny-disarm-moving', estop_force_disarm=False)
        rig.press(SD)
        self.assertTrue(wait_for(lambda: rig.entries('DISARM відхилено автопілотом (DENIED)'), 3), rig.texts())
        time.sleep(0.5)
        self.assertFalse(rig.entries('DISARM (примусово)'))
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 3))      # HOLD + neutral still stop it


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
        self.assertTrue(wait_for(lambda: rig.teleop.status().not_sending is not None, 2))
        self.assertIsNotNone(rig.robot.last_manual)
        t_silent = rig.robot.last_manual - t0
        self.assertTrue(wait_for(lambda: abs(rig.robot.speed) < 0.05, 3))
        t_stop = time.perf_counter() - t0
        self.assertTrue(wait_for(lambda: rig.robot.failsafe == 'Failsafe: control timeout', 3), rig.robot.failsafe)
        print('\nunplug: neutral at the robot {:.0f} ms, last MANUAL_CONTROL {:.2f} s, stopped {:.2f} s, '
              'failsafe "{}"'.format(t_neutral * 1e3, t_silent, t_stop, rig.robot.failsafe))
        self.assertLess(t_neutral, 0.15)
        self.assertGreater(t_silent, 0.4)
        self.assertLess(t_silent, 0.65)
        self.assertTrue(rig.robot.armed)                               # the robot's failsafe, not a disarm


# --- modes ----------------------------------------------------------------------------------------
class ModeTest(WatchdogTestCase):
    def test_no_auto_apply_then_edges(self):
        rig = Rig(self, sc=SC_MIDDLE)                                 # SC at HOLD, the robot in MANUAL
        time.sleep(0.5)
        self.assertEqual(rig.robot.mode, 0)
        self.assertTrue(wait_for(lambda: rig.teleop.status().mode_mismatch ==
                                 'режим на пульті HOLD, у робота MANUAL', 2), rig.teleop.status())
        rig.axis(MODE, SC_TOP)                                         # an edge: MANUAL (already)
        time.sleep(0.3)
        rig.axis(MODE, SC_MIDDLE)
        self.assertTrue(wait_for(lambda: rig.robot.mode == 1, 2))
        self.assertTrue(wait_for(lambda: rig.entries('Режим MANUAL → HOLD (нашою командою)'), 3), rig.texts())
        self.assertTrue(wait_for(lambda: rig.teleop.status().mode_mismatch is None, 2))

    def test_failsafe_mode_change_is_not_ours(self):
        rig = Rig(self)
        rig.arm()
        self.assertTrue(wait_for(lambda: rig.entries('Озброєно (нашою командою)'), 3), rig.texts())
        rig.robot._set_mode(1, time.perf_counter())                   # another GCS / the autopilot itself
        self.assertTrue(wait_for(lambda: rig.entries('Режим MANUAL → HOLD (змінено не нами)'), 3), rig.texts())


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

