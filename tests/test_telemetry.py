"""S2.2: robot.telemetry, the telemetry model of the target vehicle (read-only)."""
import math
import time
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_robot_link import LinkCase, wait_for


def mav():
    from robot.mavlink_v2 import mavlink
    return mavlink


class FakeLink:
    """Just enough of robot.link.MavLink for Telemetry: events, status, a target 1/1."""

    def __init__(self, profile_name='Generic', state='CONNECTED'):
        from robot import profiles
        from robot.link import Identity, LinkState, LinkStatus
        profile = {'Generic': profiles.GENERIC, 'ArduPilot': profiles.ARDUPILOT_ROVER}[profile_name]
        self.target = Identity(1, 1, 0, 10, 2, profile)
        self.listeners = {'message': [], 'target': []}
        self.state = LinkState[state]
        self.LinkStatus = LinkStatus
        self.LinkState = LinkState

    def subscribe(self, event, fn):
        self.listeners.setdefault(event, []).append(fn)
        return lambda: self.listeners[event].remove(fn)

    def status(self):
        live = self.state in (self.LinkState.CONNECTED, self.LinkState.DEGRADED)
        return self.LinkStatus(state=self.state, state_age_s=1.0, transport='udp_client', address='x:1',
                               target=self.target, armed=False, custom_mode=0, mode_name='MANUAL',
                               vehicle_state_age_s=0.5, vehicle_state_stale=not live)

    def feed(self, msg, age_s=0.0, src=(1, 1)):
        """Deliver a message as if it arrived age_s ago."""
        packer = mav().MAVLink(None, srcSystem=src[0], srcComponent=src[1])
        decoded = mav().MAVLink(None).decode(bytearray(msg.pack(packer)))
        for fn in list(self.listeners['message']):
            fn(decoded, time.perf_counter() - age_s)


def battery_status(voltages_mv, current_ca=420, consumed=550, remaining=76, ext=(0, 0, 0, 0), batt_id=0):
    m = mav()
    volts = list(voltages_mv) + [65535] * (10 - len(voltages_mv))
    return m.MAVLink_battery_status_message(batt_id, 0, 0, 32767, volts, current_ca, consumed, -1, remaining,
                                            0, 0, list(ext), 0, 0)


def sys_status(voltage_mv=11800, current_ca=420, remaining=76):
    return mav().MAVLink_sys_status_message(0, 0, 0, 0, voltage_mv, current_ca, remaining, 0, 0, 0, 0, 0, 0)


def scaled_imu(name='SCALED_IMU', acc=(0, 0, -1000), gyro=(0, 0, 100), t_ms=1000):
    cls = {'SCALED_IMU': 'MAVLink_scaled_imu_message', 'SCALED_IMU2': 'MAVLink_scaled_imu2_message',
           'SCALED_IMU3': 'MAVLink_scaled_imu3_message'}[name]
    return getattr(mav(), cls)(t_ms, *acc, *gyro, 0, 0, 0)


class TelemetryUnitCase(WatchdogTestCase):
    def telemetry(self, profile='Generic', **settings):
        from robot.settings import TelemetrySettings
        from robot.telemetry import Telemetry
        link = FakeLink(profile)
        tel = Telemetry(link, TelemetrySettings(**settings))
        self.addCleanup(tel.close)
        return link, tel


class BatteryTest(TelemetryUnitCase):
    def test_battery_status_three_real_cells(self):
        link, tel = self.telemetry()
        link.feed(battery_status([4100, 4050, 4000]))
        link.feed(sys_status(voltage_mv=12000))
        snap = tel.snapshot()
        self.assertEqual(snap.battery_source, 'BATTERY_STATUS')
        self.assertAlmostEqual(snap.battery_voltage.value, 12.15)
        self.assertEqual(snap.battery_voltage.unit, 'V')
        self.assertAlmostEqual(snap.battery_current.value, 4.2)
        self.assertEqual(snap.battery_remaining.value, 76)
        self.assertEqual(snap.battery_consumed.value, 550)
        self.assertEqual((snap.battery_cells.value, snap.battery_cells_from), (3, 'BATTERY_STATUS'))
        self.assertAlmostEqual(snap.battery_cell_min.value, 4.0)
        self.assertAlmostEqual(snap.battery_cell_avg.value, 4.05)
        self.assertEqual(snap.battery_level, 'ok')
        self.assertFalse(snap.battery_voltage.stale)

    def test_cells_in_voltages_ext_count(self):
        link, tel = self.telemetry()
        link.feed(battery_status([3900] * 10, ext=(3900, 3900, 0, 0)))
        self.assertEqual(tel.snapshot().battery_cells.value, 12)

    def test_pack_voltage_only_is_estimated_or_from_the_setting(self):
        # ArduPilot SITL: voltages[0] = 12600 (the pack), the rest UINT16_MAX
        link, tel = self.telemetry()
        link.feed(battery_status([12600]))
        snap = tel.snapshot()
        self.assertAlmostEqual(snap.battery_voltage.value, 12.6)
        self.assertEqual((snap.battery_cells.value, snap.battery_cells_from), (3, 'estimated'))
        self.assertAlmostEqual(snap.battery_cell_avg.value, 4.2)
        link, tel = self.telemetry(battery_cells=4)
        link.feed(battery_status([12600]))
        snap = tel.snapshot()
        self.assertEqual((snap.battery_cells.value, snap.battery_cells_from), (4, 'setting'))
        self.assertEqual(snap.battery_level, 'critical')           # 3.15 V per cell <= 3.3

    def test_sys_status_fallback(self):
        link, tel = self.telemetry()
        link.feed(sys_status(voltage_mv=11100, current_ca=250, remaining=40))
        snap = tel.snapshot()
        self.assertEqual(snap.battery_source, 'SYS_STATUS')
        self.assertAlmostEqual(snap.battery_voltage.value, 11.1)
        self.assertAlmostEqual(snap.battery_current.value, 2.5)
        self.assertEqual(snap.battery_remaining.value, 40)
        self.assertIsNone(snap.battery_consumed.value)
        self.assertEqual((snap.battery_cells.value, snap.battery_cells_from), (3, 'estimated'))

    def test_stale_battery_status_falls_back_to_fresh_sys_status(self):
        link, tel = self.telemetry()
        link.feed(battery_status([4100, 4100, 4100]), age_s=5.0)        # 1 Hz expected: stale after 3 s
        link.feed(sys_status(voltage_mv=12000))
        self.assertEqual(tel.snapshot().battery_source, 'SYS_STATUS')

    def test_unknown_sentinels_are_none(self):
        m = mav()
        link, tel = self.telemetry()
        link.feed(sys_status(voltage_mv=65535, current_ca=-1, remaining=-1))
        snap = tel.snapshot()
        self.assertIsNone(snap.battery_voltage.value)
        self.assertIsNone(snap.battery_current.value)
        self.assertIsNone(snap.battery_remaining.value)
        self.assertIsNone(snap.battery_cells.value)
        self.assertIsNone(snap.battery_level)
        link.feed(battery_status([], current_ca=-1, consumed=-1, remaining=-1))
        snap = tel.snapshot()
        self.assertEqual(snap.battery_source, 'BATTERY_STATUS')
        self.assertEqual((snap.battery_voltage.value, snap.battery_current.value, snap.battery_consumed.value,
                          snap.battery_remaining.value), (None, None, None, None))

    def test_other_battery_ids_and_other_sources_are_ignored(self):
        link, tel = self.telemetry()
        link.feed(battery_status([3000, 3000, 3000], batt_id=1))
        link.feed(sys_status(voltage_mv=9000), src=(255, 190))
        self.assertIsNone(tel.snapshot().battery_source)

    def test_levels_by_cell_voltage_and_remaining(self):
        cases = [([3600] * 3, 80, 'ok'), ([3500] * 3, 80, 'low'), ([3700, 3700, 3400], 80, 'low'),
                 ([3300] * 3, 80, 'critical'), ([3900] * 3, 15, 'low'), ([3900] * 3, 5, 'critical'),
                 ([3900] * 3, -1, 'ok')]
        for cells, remaining, level in cases:
            link, tel = self.telemetry()
            link.feed(battery_status(cells, remaining=remaining))
            self.assertEqual(tel.snapshot().battery_level, level, (cells, remaining))

    def test_stale_battery_never_says_ok(self):
        link, tel = self.telemetry()
        link.feed(battery_status([4100] * 3), age_s=4.0)
        snap = tel.snapshot()
        self.assertTrue(snap.battery_voltage.stale)
        self.assertGreater(snap.battery_voltage.age_s, 3.9)
        self.assertIsNone(snap.battery_level)
        link.feed(battery_status([4100] * 3))
        link.state = link.LinkState.LOST                                  # fresh, but the link is lost
        snap = tel.snapshot()
        self.assertTrue(snap.battery_voltage.stale)
        self.assertIsNone(snap.battery_level)


class AttitudeImuMotionTest(TelemetryUnitCase):
    def test_attitude_in_degrees_yaw_0_360(self):
        m = mav()
        link, tel = self.telemetry()
        link.feed(m.MAVLink_attitude_message(1000, math.radians(3.1), math.radians(-1.0), math.radians(-90),
                                             math.radians(10), 0.0, math.radians(-20)))
        snap = tel.snapshot()
        self.assertAlmostEqual(snap.roll.value, 3.1, places=3)
        self.assertAlmostEqual(snap.pitch.value, -1.0, places=3)
        self.assertAlmostEqual(snap.yaw.value, 270.0, places=3)
        self.assertAlmostEqual(snap.roll_rate.value, 10.0, places=3)
        self.assertAlmostEqual(snap.yaw_rate.value, -20.0, places=3)
        self.assertEqual((snap.roll.unit, snap.roll_rate.unit, snap.roll.source_msg), ('deg', 'deg/s', 'ATTITUDE'))
        link.feed(m.MAVLink_attitude_message(1100, float('nan'), 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertIsNone(tel.snapshot().roll.value)

    def test_scaled_imu_in_si_units(self):
        link, tel = self.telemetry()
        link.feed(scaled_imu(acc=(100, -200, -1000), gyro=(0, 0, 1000)))
        snap = tel.snapshot()
        self.assertEqual(snap.imu_source, 'SCALED_IMU')
        ax, ay, az = snap.acc.value
        self.assertAlmostEqual(ax, 0.980665, places=5)
        self.assertAlmostEqual(az, -9.80665, places=5)
        self.assertAlmostEqual(snap.gyro.value[2], math.degrees(1.0), places=4)
        self.assertEqual((snap.acc.unit, snap.gyro.unit), ('m/s2', 'deg/s'))
        self.assertAlmostEqual(snap.acc_norm.value, math.sqrt(0.1 ** 2 + 0.2 ** 2 + 1) * 9.80665, places=4)

    def test_imu_priority_and_fallback(self):
        m = mav()
        link, tel = self.telemetry()
        link.feed(m.MAVLink_raw_imu_message(1000, 0, 0, -1000, 0, 0, 0, 0, 0, 0, 0, 0))
        self.assertEqual(tel.snapshot().imu_source, 'RAW_IMU')
        link.feed(scaled_imu('SCALED_IMU2'))
        self.assertEqual(tel.snapshot().imu_source, 'SCALED_IMU2')
        link.feed(scaled_imu('SCALED_IMU'))
        self.assertEqual(tel.snapshot().imu_source, 'SCALED_IMU')
        link.feed(m.MAVLink_highres_imu_message(1000, 0.0, 0.0, -9.8, 0.0, 0.0, 0.1, 0, 0, 0, 0, 0, 0, 0, 0))
        snap = tel.snapshot()
        self.assertEqual(snap.imu_source, 'HIGHRES_IMU')
        self.assertAlmostEqual(snap.gyro.value[2], math.degrees(0.1), places=4)

    def test_all_zero_imu_is_no_sensor(self):
        # ArduPilot SITL sends SCALED_IMU3 with every field 0 (no third IMU)
        link, tel = self.telemetry()
        link.feed(scaled_imu('SCALED_IMU2', acc=(0, 0, -1001)))
        link.feed(scaled_imu('SCALED_IMU3', acc=(0, 0, 0), gyro=(0, 0, 0)))
        self.assertEqual(tel.snapshot().imu_source, 'SCALED_IMU2')

    def test_raw_imu_units(self):
        m = mav()
        raw = m.MAVLink_raw_imu_message(1000, 0, 0, -1001, 0, 0, 1000, 0, 0, 0, 0, 0)
        link, tel = self.telemetry('Generic')                   # unknown scale: raw units
        link.feed(raw)
        snap = tel.snapshot()
        self.assertEqual((snap.acc.unit, snap.acc.value), ('raw', (0, 0, -1001)))
        self.assertIsNone(snap.acc_norm.value)
        link, tel = self.telemetry('ArduPilot')                 # mG / mrad/s, |a| 1001 at rest on SITL
        link.feed(raw)
        snap = tel.snapshot()
        self.assertEqual(snap.acc.unit, 'm/s2')
        self.assertAlmostEqual(snap.acc_norm.value, 9.8165, places=3)
        self.assertAlmostEqual(snap.gyro.value[2], math.degrees(1.0), places=4)

    def test_vfr_hud(self):
        m = mav()
        link, tel = self.telemetry()
        link.feed(m.MAVLink_vfr_hud_message(0.0, 1.8, 355, 30, 584.0, 0.0))
        snap = tel.snapshot()
        self.assertAlmostEqual(snap.ground_speed.value, 1.8, places=5)
        self.assertEqual((snap.heading.value, snap.heading.unit), (355, 'deg'))
        self.assertEqual(snap.ground_speed.source_msg, 'VFR_HUD')

    def test_staleness_per_source_rate(self):
        m = mav()
        link, tel = self.telemetry()
        att = m.MAVLink_attitude_message(1000, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        link.feed(att, age_s=1.0)            # 10 Hz expected: 3 x 0.1 s, at least 1.5 s
        self.assertFalse(tel.snapshot().roll.stale)
        link.feed(att, age_s=1.6)
        self.assertTrue(tel.snapshot().roll.stale)
        link.feed(sys_status(), age_s=2.5)   # 1 Hz expected: 3 s
        self.assertFalse(tel.snapshot().battery_voltage.stale)


class VehicleTest(TelemetryUnitCase):
    def test_state_fields_and_reboot(self):
        m = mav()
        link, tel = self.telemetry()
        reboots = []
        tel.subscribe('reboot', lambda old, new: reboots.append((old, new)))
        link.feed(m.MAVLink_heartbeat_message(10, 0, 0, 0, m.MAV_STATE_STANDBY, 3))
        link.feed(m.MAVLink_system_time_message(0, 600000))
        link.feed(m.MAVLink_attitude_message(600050, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        link.feed(m.MAVLink_attitude_message(599500, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))   # reordered: no reboot
        snap = tel.snapshot()
        self.assertEqual(snap.system_status.value, 'MAV_STATE_STANDBY')
        self.assertAlmostEqual(snap.time_boot.value, 599.5)
        self.assertEqual((snap.armed.value, snap.mode.value, snap.armed.stale), (False, 'MANUAL', False))
        self.assertEqual(reboots, [])
        link.feed(m.MAVLink_system_time_message(0, 1200))
        self.assertEqual(tel.snapshot().reboots, 1)
        self.assertEqual(reboots, [(599.5, 1.2)])

    def test_rates_are_measured(self):
        m = mav()
        link, tel = self.telemetry(stats_window_s=2.0)
        for i in range(20):
            link.feed(m.MAVLink_attitude_message(i, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0), age_s=2.0 - i * 0.1)
        self.assertAlmostEqual(tel.snapshot().rates['ATTITUDE'], 10.0, delta=1.0)


class TelemetrySettingsTest(WatchdogTestCase):
    def test_defaults_and_validation(self):
        from robot.settings import TelemetrySettings
        s = TelemetrySettings().validate()
        self.assertEqual((s.rate_sys_status_hz, s.rate_battery_hz, s.rate_attitude_hz, s.rate_imu_hz,
                          s.rate_vfr_hud_hz), (1.0, 1.0, 10.0, 5.0, 2.0))
        self.assertEqual((s.trim_streams, s.battery_cells, s.battery_cell_low_v, s.battery_cell_crit_v),
                         (False, 0, 3.5, 3.3))
        for bad in (dict(rate_imu_hz=-1), dict(battery_cells=30), dict(battery_cell_crit_v=3.6),
                    dict(stale_factor=0.5)):
            with self.assertRaises(ValueError):
                TelemetrySettings(**bad).validate()


class TelemetryRobotTest(LinkCase):
    """With fake_robot over UDP: the messages it is told to send."""

    def telemetry(self, *robot_args):
        from robot.link import LinkState
        from robot.telemetry import Telemetry
        robot = self.robot(*robot_args)
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED)
        tel = Telemetry(link)
        self.addCleanup(tel.close)
        return robot, link, tel

    def test_battery_status_three_cells_imu_vfr_hud(self):
        _robot, _link, tel = self.telemetry('--rate', 'BATTERY_STATUS=1', '--rate', 'VFR_HUD=2',
                                            '--imu', 'highres', '--initial-speed', '0.8')
        self.assertTrue(wait_for(lambda: tel.snapshot().battery_source == 'BATTERY_STATUS'
                                 and tel.snapshot().ground_speed.known
                                 and tel.snapshot().imu_source == 'HIGHRES_IMU', 3))
        snap = tel.snapshot()
        self.assertEqual((snap.battery_cells.value, snap.battery_cells_from), (3, 'BATTERY_STATUS'))
        self.assertTrue(11.5 < snap.battery_voltage.value < 12.7, snap.battery_voltage)   # sags while driving
        self.assertEqual(snap.battery_level, 'ok')
        self.assertAlmostEqual(snap.acc_norm.value, 9.81, delta=0.3)
        self.assertAlmostEqual(snap.ground_speed.value, 0.8, delta=0.15)
        self.assertIsNotNone(snap.time_boot.value)

    def test_sys_status_only_and_raw_imu(self):
        _robot, _link, tel = self.telemetry('--imu', 'raw', '--no-battery-status')
        self.assertTrue(wait_for(lambda: tel.snapshot().battery_source == 'SYS_STATUS'
                                 and tel.snapshot().imu_source == 'RAW_IMU', 3))
        snap = tel.snapshot()
        self.assertEqual(snap.battery_cells_from, 'estimated')
        self.assertEqual(snap.acc.unit, 'raw')                  # Generic: no verified scale

    def test_sentinels_from_the_robot(self):
        _robot, _link, tel = self.telemetry('--battery-unknown', '--rate', 'BATTERY_STATUS=1')
        self.assertTrue(wait_for(lambda: tel.snapshot().battery_source == 'BATTERY_STATUS', 3))
        time.sleep(1.1)
        snap = tel.snapshot()
        self.assertEqual((snap.battery_voltage.value, snap.battery_current.value, snap.battery_remaining.value),
                         (None, None, None))
        self.assertIsNone(snap.battery_level)

    def test_one_message_stops_others_continue(self):
        _robot, _link, tel = self.telemetry('--stop-message', 'ATTITUDE:1.5')
        self.assertTrue(wait_for(lambda: tel.snapshot().roll.known, 2))
        self.assertFalse(tel.snapshot().roll.stale)
        self.assertTrue(wait_for(lambda: tel.snapshot().roll.stale, 4.5))
        snap = tel.snapshot()
        self.assertGreater(snap.roll.age_s, 1.5)
        self.assertFalse(snap.battery_voltage.stale)            # SYS_STATUS still arrives
        self.assertFalse(snap.acc.stale)

    def test_reboot_is_detected(self):
        _robot, _link, tel = self.telemetry('--reboot-at', '3')
        reboots = []
        tel.subscribe('reboot', lambda old, new: reboots.append((old, new)))
        self.assertTrue(wait_for(lambda: reboots, 6))
        old, new = reboots[0]
        self.assertGreater(old, 2.0)
        self.assertLess(new, 1.0)
        self.assertEqual(tel.snapshot().reboots, 1)


if __name__ == '__main__':
    unittest.main()
