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
        c = rig.push(thr=0.5, str=0.0)
        self.assertEqual(c.throttle, 0.0)
        c = rig.push(str=0.5)
        self.assertGreater(c.steering, 0.4)                       # steering was centred at connect: free
        rig.push(thr=0.03)                                        # within the dead zone once
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)
        self.assertIsNone(c.throttle_blocked)

    def test_steering_deflected_at_connect_waits_for_zero(self):
        # S4.0: steering alone turns a skid-steer robot in place, so it passes through zero too
        rig = Rig(self, mapping())
        rig.axes[STR] = 0.8
        c = rig.connect()
        self.assertEqual((c.steering, c.steering_blocked), (0.0, 'чекаю кермо 0 після підключення'))
        c = rig.push(thr=0.0, str=-0.7)                           # throttle passes zero, steering does not
        self.assertEqual((c.throttle_blocked, c.steering, c.steering_blocked),
                         (None, 0.0, 'чекаю кермо 0 після підключення'))
        rig.push(str=0.04)
        c = rig.push(str=-0.7)
        self.assertLess(c.steering, -0.6)
        self.assertIsNone(c.steering_blocked)

    def test_steering_waits_for_zero_after_a_reconnect_and_a_new_mapping(self):
        rig = Rig(self, mapping())
        rig.connect()
        self.assertGreater(rig.push(str=0.5).steering, 0.4)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        c = rig.connect()                                         # plugged back with the stick deflected
        self.assertEqual((c.steering, c.steering_blocked), (0.0, 'чекаю кермо 0 після підключення'))
        rig.push(str=0.0)
        self.assertGreater(rig.push(str=0.5).steering, 0.4)
        rig.mapper.set_mapping(mapping())                          # learn / calibrate: same reset
        c = rig.push(str=0.5)
        self.assertEqual((c.steering, c.steering_blocked), (0.0, 'чекаю кермо 0 після підключення'))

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


SD, SA = 1, 0                     # the user's TX12: estop = SD button 1, camera swap = SA button 0
ESTOP_ON, STEER_HOLD = 'аварійна зупинка', 'чекаю кермо 0 після аварійної зупинки'
THR_HOLD = 'чекаю газ 0 після аварійної зупинки'


def buttons_mapping(estop_mode=None, camera_mode=None):
    """mapping() with SD / SA as momentary buttons, as on the user's TX12 (button_mode None = the default)."""
    estop = {'source': {'kind': 'button', 'index': SD}, 'on': [1]}
    camera = {'source': {'kind': 'button', 'index': SA}, 'on': [1]}
    if estop_mode:
        estop['button_mode'] = estop_mode
    if camera_mode:
        camera['button_mode'] = camera_mode
    return mapping(estop=estop, aux={'camera_swap': camera})


def press(rig, button, reads=3):
    """Press a momentary button (held for `reads` reads), then release it: (ControlInput while held, after)."""
    rig.buttons[button] = True
    for _ in range(reads):
        held = rig.push()
    rig.buttons[button] = False
    return held, rig.push()


class EstopToggleTest(WatchdogTestCase):
    def moving(self, rig):
        rig.connect()
        rig.push(thr=0.0)
        c = rig.push(thr=0.5, str=0.5)
        self.assertGreater(c.throttle, 0.4)
        self.assertGreater(c.steering, 0.4)

    def test_estop_toggles_on_press_edges_only(self):
        rig = Rig(self, buttons_mapping())
        self.moving(rig)
        held, released = press(rig, SD)
        for c in (held, released):                                # on at the press edge; release changes nothing
            self.assertEqual((c.estop, c.throttle, c.steering, c.throttle_blocked, c.steering_blocked),
                             (True, 0.0, 0.0, ESTOP_ON, ESTOP_ON))
        c = rig.push(thr=1.0, str=-1.0)                           # sticks moved while estop ON
        self.assertEqual((c.estop, c.throttle, c.steering), (True, 0.0, 0.0))
        held, released = press(rig, SD)                           # second press: off
        self.assertEqual((held.estop, released.estop), (False, False))

    def test_after_estop_off_both_sticks_must_pass_zero(self):
        rig = Rig(self, buttons_mapping())
        self.moving(rig)
        press(rig, SD)
        _held, c = press(rig, SD)                                 # off with both sticks still deflected
        self.assertEqual((c.estop, c.throttle, c.steering, c.throttle_blocked, c.steering_blocked),
                         (False, 0.0, 0.0, THR_HOLD, STEER_HOLD))
        rig.push(str=0.0)                                         # steering passes zero; throttle still held
        c = rig.push(str=0.5)
        self.assertGreater(c.steering, 0.4)
        self.assertEqual((c.throttle, c.throttle_blocked, c.steering_blocked), (0.0, THR_HOLD, None))
        rig.push(thr=0.02)
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)
        self.assertIsNone(c.throttle_blocked)

    def test_estop_disarms_and_arm_needs_a_fresh_switch_edge(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        c = rig.push(arm=1.0)
        self.assertEqual((c.arm_requests, c.disarm_requests), (1, 0))
        held, _ = press(rig, SD)                                  # estop ON: a disarm request
        self.assertEqual((held.disarm_requests, held.arm_switch_needs_reset), (1, True))
        rig.push(arm=-1.0)                                        # ON -> OFF always disarms
        c = rig.push(arm=1.0)                                     # OFF -> ON while estop ON: no arm
        self.assertEqual((c.arm_requests, c.arm_switch_needs_reset), (1, True))
        _held, c = press(rig, SD)                                 # estop OFF with SF still ON: no arm
        self.assertEqual((c.estop, c.arm_switch, c.arm_switch_needs_reset, c.arm_requests), (False, True, True, 1))
        c = rig.push(arm=1.0)
        self.assertEqual(c.arm_requests, 1)
        rig.push(arm=-1.0)
        c = rig.push(arm=1.0)                                     # the fresh OFF -> ON edge
        self.assertEqual((c.arm_switch_needs_reset, c.arm_requests), (False, 2))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()],
                         ['arm', 'disarm', 'disarm', 'estop_off', 'disarm', 'arm'])

    def test_estop_off_with_arm_switch_off_then_on_arms(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        press(rig, SD)
        _held, c = press(rig, SD)
        self.assertEqual((c.arm_switch, c.arm_switch_needs_reset), (False, False))
        self.assertEqual(rig.push(arm=1.0).arm_requests, 1)

    def test_estop_kept_across_a_reconnect(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        press(rig, SD)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        c = rig.mapper.snapshot()
        self.assertEqual((c.connected, c.estop), (False, True))
        rig.buttons[SD] = True                                    # reconnect with SD held: no toggle
        c = rig.connect()
        self.assertEqual((c.estop, c.throttle_blocked), (True, ESTOP_ON))
        rig.buttons[SD] = False
        self.assertTrue(rig.push().estop)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        self.assertTrue(rig.connect().estop)                     # released at reconnect: still ON
        _held, c = press(rig, SD)
        self.assertFalse(c.estop)

    def test_estop_cleared_when_the_new_mapping_has_no_estop(self):
        # review: a toggled-ON estop must not stay ON for good when nothing can toggle it off any more
        rig = Rig(self, buttons_mapping())
        self.moving(rig)
        press(rig, SD)
        unmapped = buttons_mapping()
        unmapped.estop = None
        with self.assertLogs('robot.control_input', 'WARNING'):
            rig.mapper.set_mapping(unmapped)
            c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.estop, c.throttle, c.steering, c.steering_blocked), (False, 0.0, 0.0, STEER_HOLD))

    def test_latching_switch_estop_defaults_to_hold(self):
        # review: an S3 file with estop on a latching switch (axis_switch) keeps "switch ON = stopped"
        m = mapping()
        self.assertEqual((m.estop.source.kind, m.button_mode('estop')), ('axis_switch', 'hold'))
        self.assertEqual(buttons_mapping().button_mode('estop'), 'toggle')
        rig = Rig(self, m)
        rig.connect()
        self.assertTrue(rig.push(estop=1.0).estop)
        self.assertTrue(rig.push(estop=1.0).estop)
        self.assertFalse(rig.push(estop=-1.0).estop)

    def test_hold_mode_estop_follows_the_switch(self):
        rig = Rig(self, buttons_mapping(estop_mode='hold'))
        self.moving(rig)
        held, released = press(rig, SD)
        self.assertEqual((held.estop, held.throttle, held.steering), (True, 0.0, 0.0))
        self.assertEqual((released.estop, released.throttle, released.throttle_blocked), (False, 0.0, THR_HOLD))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['disarm', 'estop_off'])


class SoftwareEstopTest(WatchdogTestCase):
    """S4.3: the console's Space key toggles the estop exactly like SD (ControlMapper.toggle_estop)."""

    def moving(self, rig):
        rig.connect()
        rig.push(thr=0.0, str=0.0)
        c = rig.push(thr=0.5, str=0.5)
        self.assertGreater(c.throttle, 0.4)

    def test_key_and_sd_share_one_toggle(self):
        rig = Rig(self, buttons_mapping())
        self.moving(rig)
        rig.mapper.take_requests()
        c = rig.mapper.toggle_estop()
        self.assertEqual((c.estop, c.throttle, c.steering, c.throttle_blocked), (True, 0.0, 0.0, ESTOP_ON))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['disarm'])
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.estop, c.throttle, c.steering), (True, 0.0, 0.0))
        self.assertEqual(rig.mapper.take_requests(), [])                  # no second disarm from the read
        _held, c = press(rig, SD)                                         # SD turns the key's estop off
        self.assertEqual((c.estop, c.throttle_blocked, c.steering_blocked), (False, THR_HOLD, STEER_HOLD))
        press(rig, SD)                                                    # SD on, the key turns it off
        c = rig.mapper.toggle_estop()
        self.assertFalse(c.estop)
        self.assertFalse(rig.push().estop)

    def test_key_works_while_the_joystick_is_unplugged(self):
        rig = Rig(self, buttons_mapping())
        self.moving(rig)
        rig.mapper.take_requests()
        rig.mapper.on_disconnected(rig.info(), 'removed')
        rig.mapper.toggle_estop()
        c = rig.mapper.snapshot()
        self.assertEqual((c.connected, c.estop), (False, True))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['disarm'])
        c = rig.connect()
        self.assertTrue(c.estop)
        self.assertTrue(c.arm_switch_needs_reset)

    def test_key_with_a_latching_switch_estop(self):
        rig = Rig(self, mapping())                                        # estop = a hold-mode axis switch
        self.moving(rig)
        self.assertTrue(rig.mapper.toggle_estop().estop)
        self.assertTrue(rig.push(thr=0.5).estop)                           # the switch (off) does not clear it
        self.assertFalse(rig.mapper.toggle_estop().estop)
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.estop, c.throttle, c.throttle_blocked), (False, 0.0, THR_HOLD))

    def test_key_before_the_mapping_loads_is_cleared_by_sd(self):
        # review: a key latch set with no mapping yet must not stay on for good once a toggle SD exists
        rig = Rig(self, buttons_mapping())
        self.assertTrue(rig.mapper.toggle_estop().estop)
        c = rig.connect()
        self.assertTrue(c.estop)
        _held, c = press(rig, SD)
        self.assertFalse(c.estop)
        _held, c = press(rig, SD)
        self.assertTrue(c.estop)
        self.assertFalse(rig.mapper.toggle_estop().estop)

    def test_key_estop_survives_a_missing_control_and_a_hold_mode_mapping(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        self.assertTrue(rig.mapper.toggle_estop().estop)
        missing = buttons_mapping()
        missing.estop.source.index = 99                              # the device has no button 99
        rig.mapper.set_mapping(missing)
        self.assertTrue(rig.push().estop)
        rig.mapper.set_mapping(mapping())                            # a hold-mode axis switch, released
        self.assertTrue(rig.push().estop)
        self.assertFalse(rig.mapper.toggle_estop().estop)

    def test_key_cannot_clear_a_held_switch(self):
        rig = Rig(self, mapping())
        rig.connect()
        self.assertTrue(rig.push(estop=1.0).estop)                    # hold-mode switch ON
        self.assertTrue(rig.mapper.toggle_estop().estop)              # still ON: the switch holds it
        self.assertFalse(rig.push(estop=-1.0).estop)                  # released: off, no hidden latch

    def test_snapshot_and_requests_are_taken_together(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        rig.mapper.take_requests()
        rig.mapper.toggle_estop()
        c, requests = rig.mapper.snapshot_and_requests()
        self.assertTrue(c.estop)
        self.assertEqual([k for k, _t in requests], ['disarm'])
        self.assertEqual(rig.mapper.take_requests(), [])

    def test_key_off_without_a_mapping_says_unmapped(self):
        rig = Rig(self)                                                # no mapping file
        rig.connect()
        rig.mapper.toggle_estop()
        c = rig.mapper.toggle_estop()
        self.assertEqual((c.estop, c.throttle_blocked, c.steering_blocked),
                         (False, 'пульт не налаштовано', 'пульт не налаштовано'))

    def test_key_without_a_mapping(self):
        from robot.control_input import ControlMapper
        mapper = ControlMapper()
        self.assertTrue(mapper.toggle_estop().estop)
        self.assertTrue(mapper.snapshot().estop)
        self.assertFalse(mapper.toggle_estop().estop)


class CameraToggleTest(WatchdogTestCase):
    def test_camera_swap_flips_once_per_press(self):
        rig = Rig(self, buttons_mapping())
        c = rig.connect()
        self.assertFalse(c.camera_swapped)
        held, released = press(rig, SA, reads=5)
        self.assertEqual((held.camera_swapped, released.camera_swapped), (True, True))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['camera_swap_request'])
        held, released = press(rig, SA)
        self.assertEqual((held.camera_swapped, released.camera_swapped), (False, False))
        self.assertEqual(len(rig.mapper.take_requests()), 1)
        self.assertEqual(released.estop, False)                   # SA is not SD

    def test_camera_swap_not_flipped_by_a_reconnect(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        press(rig, SA)
        rig.mapper.take_requests()
        rig.buttons[SA] = True                                    # unplugged and back with SA held
        rig.mapper.on_disconnected(rig.info(), 'removed')
        self.assertTrue(rig.mapper.snapshot().camera_swapped)
        c = rig.connect()
        rig.buttons[SA] = False
        c = rig.push()
        self.assertTrue(c.camera_swapped)
        self.assertEqual(rig.mapper.take_requests(), [])

    def test_hold_mode_camera_follows_the_button(self):
        rig = Rig(self, buttons_mapping(camera_mode='hold'))
        rig.connect()
        held, released = press(rig, SA)
        self.assertEqual((held.camera_swapped, released.camera_swapped), (True, False))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['camera_swap_request'] * 2)


class ModeAuxTest(WatchdogTestCase):
    def test_aux(self):
        rig = Rig(self, mapping())
        c = rig.connect()
        self.assertEqual(c.aux, {'camera_swap': False})
        rig.axes[CAM] = 0.0
        rig.buttons[CAM] = True
        self.assertEqual(rig.push().aux, {'camera_swap': True})

    def test_unmapped_device_gives_neutral_output(self):
        rig = Rig(self)
        c = rig.connect()
        self.assertEqual((c.connected, c.throttle, c.steering, c.estop, c.throttle_blocked),
                         (True, 0.0, 0.0, False, 'пульт не налаштовано'))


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
        self.assertEqual((c.device, c.throttle), (TX12['name'], 0.0))   # stick left forward
        self.assertEqual(c.throttle_blocked, 'чекаю газ 0 після підключення')


class OperatorSourceTest(WatchdogTestCase):
    """S4.6.1: every request names the physical control (or the key) it came from, for the journal."""

    def test_requests_name_their_control(self):
        m = buttons_mapping()
        m.arm.label, m.aux['camera_swap'].label = 'SF', 'SA'
        rig = Rig(self, m)
        rig.connect()
        rig.push(arm=1.0)
        press(rig, SA)
        rig.push(arm=-1.0)
        self.assertEqual([(r[0], r.source) for r in rig.mapper.take_requests()],
                         [('arm', 'Пульт: SF'), ('camera_swap_request', 'Пульт: SA'), ('disarm', 'Пульт: SF')])

    def test_unlabelled_control_is_named_by_its_axis_or_button(self):
        rig = Rig(self, buttons_mapping())                  # an S3 / S4 file: no labels
        rig.connect()
        rig.push(arm=1.0)
        press(rig, SA)
        self.assertEqual([r.source for r in rig.mapper.take_requests()], ['Пульт: A4', 'Пульт: B0'])
        c = rig.push()
        self.assertEqual((c.labels['arm'], c.labels['camera_swap']), ('A4', 'B0'))

    def test_key_request_names_the_key(self):
        m = buttons_mapping()
        m.estop.label = 'SD'
        rig = Rig(self, m)
        rig.connect()
        rig.mapper.toggle_estop(source='Клавіатура: Пробіл')
        press(rig, SD)
        self.assertEqual([(r[0], r.source, r.note) for r in rig.mapper.take_requests()],
                         [('disarm', 'Клавіатура: Пробіл', 'аварійна зупинка увімкнена'),
                          ('estop_off', 'Пульт: SD', 'аварійна зупинка вимкнена')])

    def test_labels_round_trip_and_short_names(self):
        from robot.control_input import DeviceMapping, Source
        m = buttons_mapping()
        m.arm.label = 'SF'
        self.assertEqual(DeviceMapping.from_dict(m.to_dict()).arm.label, 'SF')
        self.assertEqual([Source('axis', 5).short(), Source('button', 1).short(),
                          Source('axis_switch', 7, positions=3).short(), Source('hat', 0, direction='up').short()],
                         ['A5', 'B1', 'A7', 'H0 up'])

    def test_estop_cleared_by_the_program_is_not_the_operator(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        press(rig, SD)
        rig.mapper.take_requests()
        unmapped = buttons_mapping()
        unmapped.estop = None
        with self.assertLogs('robot.control_input', 'WARNING'):
            rig.mapper.set_mapping(unmapped)
            rig.push()
        self.assertEqual([(r[0], r.source, r.note) for r in rig.mapper.take_requests() if r[0] != 'note'],
                         [('estop_off', 'Програма', 'аварійну зупинку знято: у мапінгу немає її контролу')])

    def test_requests_unpack_as_kind_and_time(self):
        import copy
        import pickle
        from robot.control_input import Request
        r2 = pickle.loads(pickle.dumps(Request('stop', 3.0, 'Клавіатура: Пробіл', 'СТОП')))
        self.assertEqual((r2, r2.source, r2.note, copy.copy(r2).source), (('stop', 3.0), 'Клавіатура: Пробіл',
                                                                           'СТОП', 'Клавіатура: Пробіл'))
        r = Request('arm', 1.5, 'Пульт: SF')
        kind, t = r
        self.assertEqual((kind, t, r.source, r), ('arm', 1.5, 'Пульт: SF', ('arm', 1.5)))
        self.assertIsNone(Request('disarm', 2.0).source)


class SettleTest(WatchdogTestCase):
    """S4.6.1: a slider is journaled once it stayed put for 0.5 s and moved >= 5 % since the last record."""

    def test_first_settle_then_only_real_changes(self):
        from robot.control_input import Settle
        s = Settle(stable_s=0.5, min_change=0.05)
        self.assertIsNone(s.update(0.40, 0.0))
        self.assertIsNone(s.update(0.40, 0.4))
        self.assertEqual(s.update(0.40, 0.5), 0.40)              # the first settled value
        self.assertIsNone(s.update(0.40, 1.5))                   # one record per settle
        self.assertIsNone(s.update(0.43, 2.0))                   # a 3 % change: never
        self.assertIsNone(s.update(0.43, 3.0))
        for t, v in ((3.1, 0.5), (3.2, 0.6), (3.3, 0.7)):         # moving: nothing
            self.assertIsNone(s.update(v, t))
        self.assertIsNone(s.update(0.7, 3.7))
        self.assertEqual(s.update(0.7, 3.8), 0.7)
        self.assertIsNone(s.update(0.7, 5.0))

    def test_small_jitter_does_not_restart_the_wait(self):
        from robot.control_input import Settle
        s = Settle(stable_s=0.5, min_change=0.05)
        s.update(0.2, 0.0)
        self.assertEqual(s.update(0.2, 0.5), 0.2)
        s.update(0.6, 1.0)
        self.assertIsNone(s.update(0.601, 1.3))                  # 1 TX12 step of noise
        self.assertEqual(s.update(0.6, 1.5), 0.6)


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

    def test_s3_mapping_file_without_button_mode_loads_with_toggle_defaults(self):
        # the user's TX12 file as saved by S3 (no button_mode anywhere)
        from robot.control_input import MappingStore
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        src = {'direction': None, 'positions': None, 'thresholds': None}
        data = {
            'guid': GUID, 'name': TX12['name'],
            'throttle': {'source': dict(src, kind='axis', index=1), 'invert': False, 'dead_zone': None, 'expo': None,
                         'scale': None},
            'steering': {'source': dict(src, kind='axis', index=3), 'invert': False, 'dead_zone': None, 'expo': None,
                         'scale': None},
            'arm': {'source': dict(src, kind='axis_switch', index=5, positions=2, thresholds=[-0.5]), 'on': [0],
                    'modes': None},
            'deadman': None,
            'mode': {'source': dict(src, kind='axis_switch', index=6, positions=3, thresholds=[-0.5, 0.5]),
                     'on': [0, 1, 2], 'modes': ['', 'HOLD', 'MANUAL']},
            'estop': {'source': dict(src, kind='button', index=1), 'on': [1], 'modes': None},
            'aux': {'camera_swap': {'source': dict(src, kind='button', index=0), 'on': [1], 'modes': None}},
            'calibration': {'1': [-1.0, 0.0, 1.0]}, 'version': 1}
        with open(os.path.join(folder, 'joystick_{}.json'.format(GUID)), 'w', encoding='utf-8') as f:
            json.dump(data, f)
        m = MappingStore(folder).load(GUID)
        self.assertEqual((m.button_mode('estop'), m.button_mode('camera_swap')), ('toggle', 'toggle'))
        saved = m.to_dict()                                       # written out explicitly from now on
        self.assertEqual((saved['estop']['button_mode'], saved['aux']['camera_swap']['button_mode']),
                         ('toggle', 'toggle'))
        m.estop.button_mode = 'hold'
        MappingStore(folder).save(m)
        self.assertEqual(MappingStore(folder).load(GUID).button_mode('estop'), 'hold')

    def test_old_mode_switch_is_ignored_with_one_note_and_dropped_on_save(self):
        # S4.6.2: no mode function any more (MANUAL is set by the program on ARM)
        from robot.control_input import MappingStore
        m = mapping()                                               # has a 'mode' entry
        self.assertEqual(m.ignored, ['mode'])
        self.assertFalse(hasattr(m, 'mode'))
        self.assertNotIn('mode', m.to_dict())
        self.assertNotIn('ignored', m.to_dict())
        self.assertNotIn('modes', m.to_dict()['arm'])
        rig = Rig(self)
        old = m.to_dict()
        old['mode'] = {'source': {'kind': 'axis_switch', 'index': MODE, 'positions': 3},
                       'modes': ['MANUAL', 'HOLD', '']}              # the file as S3..S4.6.1 wrote it
        with open(rig.store.path(GUID), 'w', encoding='utf-8') as f:
            json.dump(old, f)
        rig.connect()
        notes = [r for r in rig.mapper.take_requests() if r[0] == 'note']
        self.assertEqual(len(notes), 1)
        self.assertIn('РЕЖИМ', notes[0].note)
        self.assertIn('joy_probe --learn', notes[0].note)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        rig.connect()                                               # a reconnect: not again
        self.assertEqual([r for r in rig.mapper.take_requests() if r[0] == 'note'], [])
        MappingStore(rig.folder).save(MappingStore(rig.folder).load(GUID))
        self.assertEqual(MappingStore(rig.folder).load(GUID).ignored, [])

    def test_bad_button_mode_is_rejected(self):
        from robot.control_input import DeviceMapping
        with self.assertRaises(ValueError):
            DeviceMapping.from_dict({'guid': GUID, 'estop': {'source': {'kind': 'button', 'index': 1},
                                                             'button_mode': 'latch'}})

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
