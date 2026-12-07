"""S3.2: robot.control_input: raw joystick input -> mapped, calibrated, safe ControlInput snapshots."""
import json
import os
import shutil
import tempfile
import time
import unittest
import unittest.mock

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

GUID = '0300437f09120000544f000000000000'
TX12 = dict(name='Radiomaster TX12 Joystick', guid=GUID, axes=8, buttons=24, hats=1)
# the recommended TX12 "Rover" layout, as axis indexes for these tests
THR, STR, ARM, MODE, ESTOP, CAM, DM = 1, 3, 4, 5, 6, 7, 2


def mapping(**over):
    from robot.control_input import DeviceMapping
    data = {
        'guid': GUID, 'name': TX12['name'],
        'throttle': {'source': {'kind': 'axis', 'index': THR}},
        'steering': {'source': {'kind': 'axis', 'index': STR}},
        'arm': {'source': {'kind': 'axis_switch', 'index': ARM, 'positions': 3}, 'on': [2]},
        'mode': {'source': {'kind': 'axis_switch', 'index': MODE, 'positions': 3}, 'modes': ['MANUAL', 'HOLD', '']},
        'estop': {'source': {'kind': 'axis_switch', 'index': ESTOP, 'positions': 2}, 'on': [1]},
        'aux': {'camera_swap': {'source': {'kind': 'button', 'index': CAM}, 'on': [1]}},
    }
    data.update(over)
    return DeviceMapping.from_dict(data)


class Rig:
    """A ControlMapper fed by hand (no thread): connect(), set axes / buttons, then snapshot()."""

    def __init__(self, case, mapping_=None, **settings):
        from robot.control_input import ControlMapper, MappingStore
        from robot.settings import JoystickSettings
        self.folder = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, self.folder, True)
        self.store = MappingStore(self.folder)
        if mapping_ is not None:
            self.store.save(mapping_)
        self.mapper = ControlMapper(JoystickSettings(**settings), self.store)
        self.axes = [0.0] * 8
        self.axes[ARM] = -1.0                    # SF up: disarm
        self.axes[MODE] = -1.0                   # SC up: MANUAL
        self.axes[ESTOP] = -1.0                  # SD released
        self.buttons = [False] * 24
        self.hats = [0]

    def info(self):
        from robot.joystick import DeviceInfo
        return DeviceInfo(**TX12)

    def connect(self):
        self.mapper.on_connected(self.info())
        return self.push()

    def push(self, **axes):
        from robot.joystick import JoystickState
        for name, value in axes.items():
            self.axes[globals()[name.upper()]] = value
        self.mapper.on_state(JoystickState(tuple(self.axes), tuple(self.buttons), tuple(self.hats), time.perf_counter()))
        return self.mapper.snapshot()


class SourceTest(WatchdogTestCase):
    def test_every_source_type(self):
        from robot.control_input import Source
        from robot.joystick import JoystickState
        state = JoystickState((0.3, -1.0, 0.02, 0.98), (False, True), (1 | 2,), 0.0)
        self.assertEqual(Source('axis', 0).value(state), 0.3)
        self.assertEqual(Source('button', 1).position(state), 1)
        self.assertEqual(Source('button', 0).position(state), 0)
        self.assertEqual(Source('hat', 0, direction='up').position(state), 1)
        self.assertEqual(Source('hat', 0, direction='down').position(state), 0)
        self.assertEqual(Source('hat', 0, direction='right').position(state), 1)
        self.assertEqual(Source('axis_switch', 1, positions=3).position(state), 0)
        self.assertEqual(Source('axis_switch', 2, positions=3).position(state), 1)
        self.assertEqual(Source('axis_switch', 3, positions=3).position(state), 2)
        self.assertEqual(Source('axis_switch', 3, positions=2).position(state), 1)
        self.assertEqual(Source('axis_switch', 1, positions=2).position(state), 0)
        self.assertIsNone(Source('axis', 9).value(state))                  # not on this device

    def test_switch_positions_with_noise(self):
        from robot.control_input import Source
        from robot.joystick import JoystickState
        three = Source('axis_switch', 0, positions=3)
        for value, position in ((-1.0, 0), (-0.97, 0), (-0.03, 1), (0.04, 1), (0.96, 2), (1.0, 2)):
            self.assertEqual(three.position(JoystickState((value,), (), (), 0.0)), position, value)
        learned = Source('axis_switch', 0, positions=3, thresholds=[-0.75, -0.25])     # e.g. -1 / -0.5 / 0
        self.assertEqual([learned.position(JoystickState((v,), (), (), 0.0)) for v in (-0.98, -0.52, 0.03)],
                         [0, 1, 2])


class AnalogMathTest(WatchdogTestCase):
    def test_calibration_invert_dead_zone_expo_scale(self):
        from robot.control_input import AnalogMap, Source, shape
        m = AnalogMap(Source('axis', 0))
        cal = (-0.8, 0.1, 0.9)                                    # min, center, max
        self.assertEqual(shape(0.9, m, cal, 0.05, 0.0, 1.0), 1.0)
        self.assertEqual(shape(-0.8, m, cal, 0.05, 0.0, 1.0), -1.0)
        self.assertEqual(shape(1.5, m, cal, 0.05, 0.0, 1.0), 1.0)                 # clamped
        self.assertEqual(shape(0.13, m, cal, 0.05, 0.0, 1.0), 0.0)                # (0.03/0.8) inside 0.05
        self.assertAlmostEqual(shape(0.5, m, cal, 0.05, 0.0, 1.0), (0.5 - 0.05) / 0.95)
        n = (0.5 - 0.05) / 0.95
        self.assertAlmostEqual(shape(0.5, m, cal, 0.05, 0.5, 1.0), 0.5 * n + 0.5 * n ** 3)
        self.assertAlmostEqual(shape(0.5, m, cal, 0.05, 0.0, 0.6), 0.6 * n)
        inv = AnalogMap(Source('axis', 0), invert=True)
        self.assertAlmostEqual(shape(0.5, inv, cal, 0.05, 0.0, 1.0), -n)
        own = AnalogMap(Source('axis', 0), dead_zone=0.2, expo=0.0, scale=0.5)    # per function overrides
        self.assertAlmostEqual(shape(0.5, own, cal, 0.05, 0.9, 1.0), 0.5 * (0.5 - 0.2) / 0.8)
        self.assertEqual(shape(0.0, m, None, 0.05, 0.0, 1.0), 0.0)                # uncalibrated: -1 / 0 / 1


class ArmTest(WatchdogTestCase):
    def test_arm_and_disarm_requests_only_on_edges(self):
        rig = Rig(self, mapping())
        c = rig.connect()
        self.assertEqual((c.arm_switch, c.arm_switch_needs_reset, c.arm_requests, c.disarm_requests),
                         (False, False, 0, 0))
        c = rig.push(arm=0.0)                                     # SF middle: still disarm
        self.assertEqual((c.arm_switch, c.arm_requests), (False, 0))
        c = rig.push(arm=1.0)                                     # SF down: arm
        self.assertEqual((c.arm_switch, c.arm_requests, c.disarm_requests), (True, 1, 0))
        c = rig.push(arm=0.99)
        self.assertEqual(c.arm_requests, 1)                       # held ON: no second request
        c = rig.push(arm=-1.0)
        self.assertEqual((c.arm_switch, c.arm_requests, c.disarm_requests), (False, 1, 1))
        self.assertEqual([kind for kind, _t in rig.mapper.take_requests()], ['arm', 'disarm'])
        self.assertEqual(rig.mapper.take_requests(), [])

    def test_arm_switch_already_on_at_connect_needs_a_reset(self):
        rig = Rig(self, mapping())
        rig.axes[ARM] = 1.0
        c = rig.connect()
        self.assertEqual((c.arm_switch, c.arm_switch_needs_reset, c.arm_requests), (True, True, 0))
        c = rig.push(arm=1.0)
        self.assertEqual(c.arm_requests, 0)
        c = rig.push(arm=-1.0)                                    # seen OFF: reset done; a disarm is always sent
        self.assertEqual((c.arm_switch_needs_reset, c.arm_requests, c.disarm_requests), (False, 0, 1))
        c = rig.push(arm=1.0)
        self.assertEqual(c.arm_requests, 1)

    def test_already_on_after_a_reconnect_needs_a_reset_too(self):
        rig = Rig(self, mapping())
        rig.connect()
        rig.push(arm=1.0)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        c = rig.connect()
        self.assertEqual((c.arm_switch_needs_reset, c.arm_requests), (True, 1))
        c = rig.push(arm=-1.0)            # the robot may still be armed from before: OFF must disarm it
        self.assertEqual((c.arm_switch_needs_reset, c.arm_requests, c.disarm_requests), (False, 1, 1))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['arm', 'disarm'])


class ThrottleTest(WatchdogTestCase):
    def test_default_no_deadman_throttle_works_after_passing_zero(self):
        from robot.settings import JoystickSettings
        self.assertFalse(JoystickSettings().deadman_required)
        rig = Rig(self, mapping())
        rig.connect()
        rig.push(arm=1.0)
        c = rig.push(thr=0.6, str=-0.4)
        self.assertIsNone(c.deadman)                              # not mapped
        self.assertAlmostEqual(c.throttle, (0.6 - 0.05) / 0.95)
        self.assertAlmostEqual(c.steering, -(0.4 - 0.05) / 0.95)
        self.assertIsNone(c.throttle_blocked)

    def test_stick_forward_at_connect_waits_for_zero(self):
        rig = Rig(self, mapping())
        rig.axes[THR] = 0.8
        c = rig.connect()
        self.assertEqual((c.throttle, c.throttle_blocked), (0.0, 'чекаю газ 0 після підключення'))
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual(c.throttle, 0.0)
        self.assertGreater(c.steering, 0.4)                       # steering is never held
        rig.push(thr=0.03)                                        # within the dead zone once
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)
        self.assertIsNone(c.throttle_blocked)

    def test_estop_latches_and_then_needs_zero(self):
        rig = Rig(self, mapping())
        rig.connect()
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)
        c = rig.push(estop=1.0)
        self.assertEqual((c.estop, c.throttle), (True, 0.0))
        c = rig.push(estop=-1.0)                                  # released: still latched
        self.assertEqual((c.estop, c.throttle), (True, 0.0))
        self.assertFalse(rig.mapper.reset_estop() is False)       # released: may be reset (stage 4)
        c = rig.push()
        self.assertEqual((c.estop, c.throttle, c.throttle_blocked), (False, 0.0, 'чекаю газ 0 після аварійної зупинки'))
        rig.push(thr=0.0)
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)

    def test_estop_cannot_be_reset_while_pressed(self):
        rig = Rig(self, mapping())
        rig.connect()
        rig.push(estop=1.0)
        self.assertFalse(rig.mapper.reset_estop())
        self.assertTrue(rig.push().estop)

    def test_optional_deadman_forces_throttle_zero(self):
        dm = {'source': {'kind': 'button', 'index': 0}, 'on': [1]}
        rig = Rig(self, mapping(deadman=dm), deadman_required=True)
        rig.connect()
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.deadman, c.throttle, c.throttle_blocked), (False, 0.0, 'dead-man відпущено'))
        self.assertGreater(c.steering, 0.4)
        rig.buttons[0] = True
        c = rig.push(thr=0.5)                                     # pressed with the stick forward: wait for zero
        self.assertEqual((c.deadman, c.throttle, c.throttle_blocked), (True, 0.0, 'чекаю газ 0 після dead-man'))
        rig.push(thr=0.0)
        self.assertGreater(rig.push(thr=0.5).throttle, 0.4)

    def test_deadman_mapped_but_not_required_is_shown_only(self):
        dm = {'source': {'kind': 'button', 'index': 0}, 'on': [1]}
        rig = Rig(self, mapping(deadman=dm))
        rig.connect()
        c = rig.push(thr=0.5)
        self.assertEqual(c.deadman, False)
        self.assertGreater(c.throttle, 0.4)

    def test_deadman_required_but_not_mapped_blocks_throttle(self):
        rig = Rig(self, mapping(), deadman_required=True)
        rig.connect()
        c = rig.push(thr=0.5)
        self.assertEqual((c.throttle, c.throttle_blocked), (0.0, 'dead-man не призначено'))


class ModeAuxTest(WatchdogTestCase):
    def test_mode_positions_and_aux(self):
        rig = Rig(self, mapping())
        c = rig.connect()
        self.assertEqual((c.mode_position, c.mode_name), (0, 'MANUAL'))
        c = rig.push(mode=0.0)
        self.assertEqual((c.mode_position, c.mode_name), (1, 'HOLD'))
        c = rig.push(mode=1.0)
        self.assertEqual((c.mode_position, c.mode_name), (2, None))           # spare
        self.assertEqual(c.aux, {'camera_swap': False})
        rig.axes[CAM] = 0.0
        rig.buttons[CAM] = True
        self.assertEqual(rig.push().aux, {'camera_swap': True})

    def test_unmapped_device_gives_neutral_output(self):
        rig = Rig(self)
        c = rig.connect()
        self.assertEqual((c.connected, c.throttle, c.steering, c.mode_position, c.estop, c.throttle_blocked),
                         (True, 0.0, 0.0, None, False, 'пульт не налаштовано'))


class DisconnectTest(WatchdogTestCase):
    def live(self, **settings):
        from robot.control_input import ControlMapper, MappingStore
        from robot.joystick import FakeJoystickSource, JoystickPoller
        from robot.settings import JoystickSettings
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        store = MappingStore(folder)
        store.save(mapping())
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (MODE, 0.0), (ESTOP, -1.0)):
            fake.set_axis(GUID, index, value)
        js = JoystickSettings(joystick_rescan_s=0.1, **settings)
        poller = JoystickPoller(lambda: fake, js)
        mapper = ControlMapper(js, store)
        mapper.attach(poller)
        poller.start()
        self.addCleanup(poller.close)
        self.assertTrue(wait_for(lambda: mapper.snapshot().connected, 1))
        return fake, mapper

    def drive(self, fake, mapper):
        fake.set_axis(GUID, THR, 0.0)
        self.assertTrue(wait_for(lambda: mapper.snapshot().throttle_blocked is None, 1))
        fake.set_axis(GUID, THR, 0.7)
        fake.set_axis(GUID, STR, 0.7)
        self.assertTrue(wait_for(lambda: mapper.snapshot().throttle > 0.6, 1))

    def test_stalled_device_goes_neutral_within_half_a_second(self):
        fake, mapper = self.live()
        self.drive(fake, mapper)
        t0 = time.perf_counter()
        fake.fail_reads = True
        self.assertTrue(wait_for(lambda: not mapper.snapshot().connected, 1, step=0.01))
        self.assertLessEqual(time.perf_counter() - t0, 0.5 + 0.05)
        c = mapper.snapshot()
        self.assertEqual((c.throttle, c.steering, c.deadman), (0.0, 0.0, False))
        self.assertGreaterEqual(c.age_s, 0.45)

    def test_snapshot_itself_goes_neutral_when_the_data_is_old(self):
        # even if the poll thread hung, the consumer's snapshot turns neutral by age
        from robot.control_input import ControlMapper
        fake, mapper = self.live()
        self.drive(fake, mapper)
        c = mapper.snapshot(now=time.perf_counter() + 0.6)
        self.assertEqual((c.connected, c.throttle, c.steering), (False, 0.0, 0.0))
        self.assertIsInstance(mapper, ControlMapper)

    def test_unplug_and_plug_restores_the_mapping(self):
        fake, mapper = self.live()
        self.drive(fake, mapper)
        t0 = time.perf_counter()
        fake.unplug(GUID)
        self.assertTrue(wait_for(lambda: not mapper.snapshot().connected, 1, step=0.01))
        self.assertLess(time.perf_counter() - t0, 0.2)
        self.assertEqual(mapper.snapshot().throttle, 0.0)
        fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (MODE, 0.0), (ESTOP, -1.0), (THR, 0.7)):
            fake.set_axis(GUID, index, value)
        self.assertTrue(wait_for(lambda: mapper.snapshot().connected, 1))
        c = mapper.snapshot()
        self.assertEqual((c.mode_name, c.device, c.throttle), ('HOLD', TX12['name'], 0.0))   # stick left forward
        self.assertEqual(c.throttle_blocked, 'чекаю газ 0 після підключення')


class MappingFileTest(WatchdogTestCase):
    def test_round_trip(self):
        from robot.control_input import DeviceMapping, MappingStore
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        store = MappingStore(folder)
        m = mapping(calibration={str(THR): [-0.9, 0.02, 0.95]})
        m.throttle.invert = True
        m.throttle.expo = 0.3
        path = store.save(m)
        self.assertEqual(os.path.basename(path), 'joystick_{}.json'.format(GUID))
        loaded = store.load(GUID)
        self.assertEqual(loaded.to_dict(), m.to_dict())
        self.assertIsInstance(loaded, DeviceMapping)
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        self.assertEqual((data['version'], data['throttle']['invert']), (1, True))

    def test_older_or_partial_file_loads(self):
        from robot.control_input import MappingStore
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, 'joystick_{}.json'.format(GUID)), 'w', encoding='utf-8') as f:
            json.dump({'guid': GUID, 'throttle': {'source': {'kind': 'axis', 'index': 1}}, 'future_key': 1,
                       'steering': {'source': {'kind': 'axis', 'index': 0}, 'unknown': True}}, f)
        m = MappingStore(folder).load(GUID)
        self.assertEqual((m.throttle.source.index, m.steering.source.index, m.arm, m.estop, m.aux, m.calibration),
                         (1, 0, None, None, {}, {}))
        self.assertIsNone(m.throttle.dead_zone)                  # = the setting

    def test_broken_file_is_logged_and_ignored(self):
        from robot.control_input import MappingStore
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, 'joystick_{}.json'.format(GUID)), 'w', encoding='utf-8') as f:
            f.write('{not json')
        with self.assertLogs('robot.control_input', 'WARNING'):
            self.assertIsNone(MappingStore(folder).load(GUID))
        bad = {'guid': GUID, 'throttle': {'source': {'kind': 'laser', 'index': 1}}}
        with open(os.path.join(folder, 'joystick_{}.json'.format(GUID)), 'w', encoding='utf-8') as f:
            json.dump(bad, f)
        with self.assertLogs('robot.control_input', 'WARNING'):
            self.assertIsNone(MappingStore(folder).load(GUID))

    def test_settings(self):
        from robot.settings import JoystickSettings, default_robot_settings_dir
        s = JoystickSettings().validate()
        self.assertEqual((s.joystick_poll_hz, s.joystick_disconnect_s, s.joystick_device, s.dead_zone, s.expo,
                          s.deadman_required, s.throttle_scale, s.steering_scale),
                         (100.0, 0.5, '', 0.05, 0.0, False, 1.0, 1.0))
        self.assertTrue(default_robot_settings_dir().startswith(tempfile.gettempdir()))      # tests: never the user's
        with unittest.mock.patch.dict(os.environ, {'FRAMEGUARD_ROBOT_SETTINGS_DIR': '', 'APPDATA': 'X:\AppData'}):
            self.assertEqual(default_robot_settings_dir(), os.path.join('X:\AppData', 'CVVideoChangeDetection', 'robot'))
        self.assertEqual(JoystickSettings(joystick_mapping_dir='D:\m').mapping_dir(), 'D:\m')
        for bad in (dict(dead_zone=0.6), dict(expo=1.5), dict(throttle_scale=0), dict(steering_scale=1.2)):
            with self.assertRaises(ValueError):
                JoystickSettings(**bad).validate()


if __name__ == '__main__':
    unittest.main()
