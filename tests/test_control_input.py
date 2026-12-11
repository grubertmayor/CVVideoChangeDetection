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

    def __init__(self, case, mapping_=None, block_at_start=False, **settings):
        from robot.control_input import ControlMapper, MappingStore
        from robot.settings import JoystickSettings
        self.folder = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, self.folder, True)
        self.store = MappingStore(self.folder)
        if mapping_ is not None:
            self.store.save(mapping_)
        self.mapper = ControlMapper(JoystickSettings(**settings), self.store, block_at_start)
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

    def push(self, t=None, **axes):
        from robot.joystick import JoystickState
        for name, value in axes.items():
            self.axes[globals()[name.upper()]] = value
        self.mapper.on_state(JoystickState(tuple(self.axes), tuple(self.buttons), tuple(self.hats),
                                           time.perf_counter() if t is None else t))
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


SD, SA = 1, 0                     # the user's TX12: SD button 1 (spare since S4.6.3), camera swap = SA button 0


def buttons_mapping(camera_mode=None):
    """mapping() with SA as a momentary button, as on the user's TX12 (button_mode None = the default)."""
    camera = {'source': {'kind': 'button', 'index': SA}, 'on': [1]}
    if camera_mode:
        camera['button_mode'] = camera_mode
    return mapping(aux={'camera_swap': camera})


def press(rig, button, reads=3):
    """Press a momentary button (held for `reads` reads), then release it: (ControlInput while held, after)."""
    rig.buttons[button] = True
    for _ in range(reads):
        held = rig.push()
    rig.buttons[button] = False
    return held, rig.push()


DISARMED = 'роззброєно перемикачем ARM'
STOPPED = 'СТОП: щоб їхати, перемикач ARM: DISARM → ARM'
THR_HOLD, STEER_HOLD = 'чекаю газ 0 після ARM', 'чекаю кермо 0 після ARM'
START = 'старт: щоб їхати, перемикач ARM: DISARM → ARM'


class DisarmBlockTest(WatchdogTestCase):
    """S4.6.3: DISARM is the stop: SF to DISARM blocks throttle AND steering at once, until a fresh ARM edge
    with both sticks through zero."""

    def driving(self, rig):
        rig.connect()
        rig.push(arm=1.0)                                         # ARM edge (sticks centred)
        c = rig.push(thr=0.5, str=0.5)
        self.assertGreater(c.throttle, 0.4)
        self.assertGreater(c.steering, 0.4)
        rig.mapper.take_requests()

    def test_disarm_edge_blocks_both_sticks_at_once(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        c = rig.push(arm=-1.0)                                    # SF up while driving
        self.assertEqual((c.throttle, c.steering, c.throttle_blocked, c.steering_blocked),
                         (0.0, 0.0, DISARMED, DISARMED))
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['disarm'])
        c = rig.push(thr=1.0, str=-1.0)                           # sticks moved while disarmed
        self.assertEqual((c.throttle, c.steering), (0.0, 0.0))
        c = rig.push(arm=0.0)                                     # SF middle: still disarmed
        self.assertEqual((c.throttle, c.steering), (0.0, 0.0))

    def test_rearm_needs_a_fresh_edge_and_sticks_through_zero(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.push(arm=-1.0)
        c = rig.push(arm=1.0)                                     # fresh edge with both sticks still deflected
        self.assertEqual((c.arm_requests, c.throttle, c.steering, c.throttle_blocked, c.steering_blocked),
                         (2, 0.0, 0.0, THR_HOLD, STEER_HOLD))      # teleop rejects this ARM (sticks not at 0)
        rig.push(str=0.0)
        c = rig.push(str=0.5)
        self.assertGreater(c.steering, 0.4)
        self.assertEqual((c.throttle, c.throttle_blocked, c.steering_blocked), (0.0, THR_HOLD, None))
        rig.push(thr=0.02)
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)
        self.assertIsNone(c.throttle_blocked)

    def test_rearm_with_centred_sticks_drives_at_once(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.push(arm=-1.0, thr=0.0, str=0.0)
        c = rig.push(arm=1.0)
        self.assertEqual((c.throttle_blocked, c.steering_blocked), (None, None))
        self.assertGreater(rig.push(thr=0.5).throttle, 0.4)

    def test_block_survives_a_reconnect(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.push(arm=-1.0)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        c = rig.connect()
        rig.push(thr=0.0, str=0.0)
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.throttle, c.steering, c.throttle_blocked), (0.0, 0.0, DISARMED))

    def test_blocked_at_start_until_the_first_arm_edge(self):
        # review: the robot may still be armed from the last session (q does not disarm): no driving before
        # an ARM edge, with SF up or down at start
        for sf in (-1.0, 1.0):
            with self.subTest(sf=sf):
                rig = Rig(self, buttons_mapping(), block_at_start=True)
                rig.axes[ARM] = sf
                rig.connect()
                rig.push(thr=0.0, str=0.0)
                c = rig.push(thr=0.5, str=0.5)
                self.assertEqual((c.throttle, c.steering, c.throttle_blocked, c.steering_blocked),
                                 (0.0, 0.0, START, START))
                rig.push(arm=-1.0, thr=0.0, str=0.0)
                rig.push(arm=1.0)
                self.assertGreater(rig.push(thr=0.5).throttle, 0.4)

    def test_a_reconnect_does_not_block_a_driving_robot(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        rig.connect()                                             # SF still down: needs a reset, not blocked
        rig.push(thr=0.0, str=0.0)
        c = rig.push(thr=0.5)
        self.assertGreater(c.throttle, 0.4)

    def test_no_usable_arm_control_lifts_the_block(self):
        # review: nothing could ever lift a STOP without an arm control; the sticks still pass zero first
        m = buttons_mapping()
        m.arm = None
        rig = Rig(self, m)
        rig.connect()
        rig.mapper.software_stop()
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.throttle, c.steering, c.throttle_blocked, c.arm_unusable),
                         (0.0, 0.0, THR_HOLD, True))
        rig.push(thr=0.0, str=0.0)
        self.assertGreater(rig.push(thr=0.5).throttle, 0.4)


REV = MODE                        # the reverse switch in these tests (the user's SB: found in S4.6.6)
PENDING = 'реверс зміниться, коли стіки будуть у центрі'


def reverse_mapping(button=False):
    """buttons_mapping() plus reverse: a 3-position switch, down = reverse (SB), or a toggle button (SD)."""
    m = buttons_mapping()
    raw = m.to_dict()
    raw['aux']['reverse'] = ({'source': {'kind': 'button', 'index': SD}, 'on': [1], 'label': 'SD'} if button else
                             {'source': {'kind': 'axis_switch', 'index': REV, 'positions': 3}, 'on': [2],
                              'label': 'SB'})
    from robot.control_input import DeviceMapping
    return DeviceMapping.from_dict(raw)


class ReverseTest(WatchdogTestCase):
    """S4.6.4: the reverse switch; a change applies only with throttle AND steering in the dead zone."""

    def armed(self, mapping_=None):
        rig = Rig(self, mapping_ or reverse_mapping())
        rig.connect()
        rig.push(arm=1.0)
        rig.mapper.take_requests()
        return rig

    def requests(self, rig):
        return [(r[0], r.source, r.note) for r in rig.mapper.take_requests()]

    def test_switch_with_centred_sticks_applies_at_once(self):
        rig = self.armed()
        c = rig.push(rev=1.0)
        self.assertEqual((c.reverse, c.reverse_pending), (True, False))
        self.assertEqual(self.requests(rig), [('reverse', 'Пульт: SB', 'РЕВЕРС увімкнено')])
        c = rig.push(thr=0.5, str=0.3)
        self.assertGreater(c.throttle, 0.4)                       # the stick value: teleop applies the rule
        self.assertEqual((c.throttle_blocked, c.steering_blocked), (None, None))
        rig.push(thr=0.0, str=0.0)
        c = rig.push(rev=0.0)                                     # SB middle = normal
        self.assertFalse(c.reverse)
        self.assertEqual(self.requests(rig), [('reverse', 'Пульт: SB', 'реверс вимкнено')])

    def test_change_while_driving_waits_for_centred_sticks_with_neutral(self):
        rig = self.armed()
        rig.push(thr=0.5, str=0.3)
        c = rig.push(rev=1.0)
        self.assertEqual((c.reverse, c.reverse_pending, c.throttle, c.steering, c.throttle_blocked,
                          c.steering_blocked), (False, True, 0.0, 0.0, PENDING, PENDING))
        self.assertEqual(self.requests(rig), [('note', 'Пульт: SB', PENDING)])
        c = rig.push(thr=0.0)                                     # steering still off centre
        self.assertEqual((c.reverse, c.reverse_pending), (False, True))
        self.assertEqual(self.requests(rig), [])                  # one note per wait
        c = rig.push(str=0.02)                                    # inside the dead zone
        self.assertEqual((c.reverse, c.reverse_pending, c.throttle_blocked), (True, False, None))
        self.assertEqual(self.requests(rig), [('reverse', 'Пульт: SB', 'РЕВЕРС увімкнено')])
        self.assertGreater(rig.push(thr=0.5).throttle, 0.4)

    def test_switched_back_before_centring_cancels(self):
        rig = self.armed()
        rig.push(thr=0.5)
        rig.push(rev=1.0)
        rig.mapper.take_requests()
        c = rig.push(rev=-1.0)
        self.assertEqual((c.reverse, c.reverse_pending, c.throttle_blocked), (False, False, None))
        self.assertGreater(c.throttle, 0.4)
        self.assertEqual(self.requests(rig), [('note', 'Пульт: SB', 'реверс не змінено')])

    def test_button_toggles(self):
        rig = self.armed(reverse_mapping(button=True))
        self.assertEqual(rig.mapper.mapping.button_mode('reverse'), 'toggle')
        press(rig, SD)
        self.assertTrue(rig.push().reverse)
        press(rig, SD)
        self.assertFalse(rig.push().reverse)
        self.assertEqual([r.note for r in rig.mapper.take_requests()], ['РЕВЕРС увімкнено', 'реверс вимкнено'])

    def test_kept_across_a_reconnect_and_not_tied_to_arm(self):
        rig = self.armed()
        rig.push(rev=1.0)
        rig.push(arm=-1.0)                                        # DISARM: reverse stays
        self.assertTrue(rig.push().reverse)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        self.assertTrue(rig.connect().reverse)
        self.assertEqual(rig.mapper.snapshot().camera_swapped, False)    # no camera action

    def test_unmapped_is_normal(self):
        rig = self.armed(buttons_mapping())
        c = rig.push(rev=1.0)
        self.assertEqual((c.reverse, c.reverse_pending), (False, False))

    def test_kept_by_a_mapping_without_reverse_and_while_unmapped(self):
        # review: a mapping without the function must not switch REVERSE off behind the operator's back
        rig = self.armed()
        rig.push(rev=1.0)
        rig.mapper.take_requests()
        rig.mapper.set_mapping(buttons_mapping())
        rig.push(thr=0.0, str=0.0)
        self.assertTrue(rig.push().reverse)
        self.assertEqual([r for r in rig.mapper.take_requests() if r[0] == 'reverse'], [])
        rig.mapper.set_mapping(None)
        self.assertTrue(rig.push().reverse)


S1 = ESTOP                        # the smoothing slider in these tests (the user's S1 axis: found in S4.6.6)


def smoothing_mapping():
    m = buttons_mapping()
    raw = m.to_dict()
    raw['smoothing'] = {'source': {'kind': 'axis', 'index': S1}, 'label': 'S1'}
    from robot.control_input import DeviceMapping
    return DeviceMapping.from_dict(raw)


def expo_of(stick, expo, dead_zone=0.05):
    n = (abs(stick) - dead_zone) / (1 - dead_zone)
    return ((1 - expo) * n + expo * n ** 3) * (1 if stick > 0 else -1)


class SmoothingTest(WatchdogTestCase):
    """S4.6.5: expo from the S1 slider: bottom 0 .. top expo_max, times expo_throttle / steering_factor."""

    def armed(self, mapping_=None, **settings):
        rig = Rig(self, mapping_ or smoothing_mapping(), **settings)
        rig.connect()
        rig.push(arm=1.0)
        rig.mapper.take_requests()
        return rig

    def test_slider_sets_the_expo_live(self):
        rig = self.armed()
        for slider, expo in ((-1.0, 0.0), (1.0, 0.8), (0.0, 0.4)):
            with self.subTest(slider=slider):
                c = rig.push(s1=slider, thr=0.5, str=-0.5)
                self.assertAlmostEqual(c.throttle, expo_of(0.5, expo), places=6)
                self.assertAlmostEqual(c.steering, expo_of(-0.5, expo), places=6)
                self.assertAlmostEqual(c.smoothing, (slider + 1) / 2)
                self.assertAlmostEqual(c.expo, expo)

    def test_factors_and_max(self):
        rig = self.armed(expo_max=0.6, expo_throttle_factor=0.5, expo_steering_factor=0.0)
        c = rig.push(s1=1.0, thr=0.5, str=0.5)
        self.assertAlmostEqual(c.throttle, expo_of(0.5, 0.3), places=6)
        self.assertAlmostEqual(c.steering, expo_of(0.5, 0.0), places=6)

    def test_settings_expo_until_the_slider_is_read(self):
        rig = self.armed(buttons_mapping(), expo=0.5)                 # no slider mapped
        c = rig.push(thr=0.5)
        self.assertAlmostEqual(c.throttle, expo_of(0.5, 0.5), places=6)
        self.assertIsNone(c.smoothing)

    def test_journal_once_per_settle(self):
        rig = self.armed()
        t = time.perf_counter()
        notes = []
        for dt, slider in ((0.0, -0.2), (0.3, -0.2), (0.6, -0.2), (0.9, -0.2),       # 40 %, settled at 0.5 s
                           (1.0, -0.18), (1.6, -0.18),                               # +1 %: noise, no record
                           (1.7, 0.4), (1.8, 0.5), (2.0, 0.5), (2.4, 0.5)):          # moved: 75 % after 0.5 s
            rig.push(t=t + dt, s1=slider)
            notes += [(r[0], r.source, r.note) for r in rig.mapper.take_requests()]
        self.assertEqual(notes, [('smoothing', 'Пульт: S1', 'згладжування 40 %'),
                                 ('smoothing', 'Пульт: S1', 'згладжування 75 %')])

    def test_last_settled_value_is_kept_without_the_slider(self):
        rig = self.armed()
        t = time.perf_counter()
        rig.push(t=t, s1=1.0)
        rig.push(t=t + 0.6, s1=1.0)                                   # settled at 100 %
        rig.push(t=t + 0.7, s1=-1.0)                                  # moved, not settled yet
        rig.mapper.set_mapping(buttons_mapping())                    # a mapping without the slider
        c = rig.push(thr=0.0)
        c = rig.push(thr=0.5)
        self.assertAlmostEqual(c.smoothing, 1.0)
        self.assertAlmostEqual(c.throttle, expo_of(0.5, 0.8), places=6)

    def test_small_stable_move_is_kept_without_the_slider(self):
        # review: a stable value below the 5 % journal step is still the one kept when the slider goes
        rig = self.armed()
        t = time.perf_counter()
        for dt, slider in ((0.0, -0.2), (0.6, -0.2), (0.7, -0.12), (1.3, -0.12)):    # 40 %, then 44 %
            rig.push(t=t + dt, s1=slider)
        self.assertEqual([r.note for r in rig.mapper.take_requests()], ['згладжування 40 %'])
        rig.mapper.set_mapping(buttons_mapping())
        self.assertAlmostEqual(rig.push().smoothing, 0.44)

    def test_slider_ignores_dead_zone_and_scale_in_the_file(self):
        from robot.control_input import DeviceMapping
        raw = smoothing_mapping().to_dict()
        raw['smoothing'].update(dead_zone=0.2, scale=0.5)
        rig = self.armed(DeviceMapping.from_dict(raw))
        self.assertAlmostEqual(rig.push(s1=1.0).smoothing, 1.0)
        self.assertAlmostEqual(rig.push(s1=-0.1).smoothing, 0.45)
        self.assertIsNone(Rig(self, buttons_mapping()).connect().expo)     # no slider: no slider expo

    def test_settings_ranges_and_tooltips(self):
        from robot.settings import JOYSTICK_TOOLTIPS, JoystickSettings
        s = JoystickSettings()
        self.assertEqual((s.expo_max, s.expo_throttle_factor, s.expo_steering_factor), (0.8, 1.0, 1.0))
        for name in ('expo_max', 'expo_throttle_factor', 'expo_steering_factor'):
            for bad in (-0.1, 1.1):
                with self.assertRaises(ValueError):
                    JoystickSettings(**{name: bad}).validate()
            self.assertTrue(JOYSTICK_TOOLTIPS[name].startswith('NEW.'))
            self.assertIn('0..1', JOYSTICK_TOOLTIPS[name])


SB = 7                            # the user's SB (3 positions, axis A7): smoothing levels since S4.6.7


def levels_mapping(order=(0, 1, 2), with_reverse_button=True):
    """The final TX12 layout (S4.6.7): reverse = SD (toggle button), smoothing = SB levels (off = order[0])."""
    raw = (reverse_mapping(button=True) if with_reverse_button else buttons_mapping()).to_dict()
    raw['smoothing_switch'] = {'source': {'kind': 'axis_switch', 'index': SB, 'positions': 3},
                               'order': list(order), 'label': 'SB'}
    from robot.control_input import DeviceMapping
    return DeviceMapping.from_dict(raw)


class SmoothingLevelsTest(WatchdogTestCase):
    """S4.6.7: smoothing from the 3-position SB with fixed levels (expo_levels: off / medium / strong)."""

    def armed(self, mapping_=None, **settings):
        rig = Rig(self, mapping_ or levels_mapping(), **settings)
        rig.axes[SB] = -1.0
        rig.connect()
        rig.push(arm=1.0)
        return rig

    def notes(self, rig):
        return [(r[0], r.source, r.note) for r in rig.mapper.take_requests() if r[0] == 'smoothing']

    def test_levels_apply_at_once_and_are_journaled_on_the_edge(self):
        rig = self.armed()
        self.assertEqual(self.notes(rig), [('smoothing', 'Пульт: SB', 'згладжування вимкнено')])   # first read
        for position, level, expo, note in ((0.0, 1, 0.4, 'згладжування середнє (40 %)'),
                                            (1.0, 2, 0.8, 'згладжування сильне (80 %)'),
                                            (-1.0, 0, 0.0, 'згладжування вимкнено')):
            with self.subTest(position=position):
                c = rig.push(sb=position, thr=0.5, str=-0.5)          # the same read: no settle wait
                self.assertEqual((c.smoothing_level, c.smoothing), (level, None))
                self.assertAlmostEqual(c.expo, expo)
                self.assertAlmostEqual(c.throttle, expo_of(0.5, expo), places=6)
                self.assertAlmostEqual(c.steering, expo_of(-0.5, expo), places=6)
                self.assertEqual(self.notes(rig), [('smoothing', 'Пульт: SB', note)])
                rig.push(thr=0.5)
                self.assertEqual(self.notes(rig), [])                 # once per edge

    def test_off_at_the_other_end(self):
        rig = self.armed(levels_mapping(order=(2, 1, 0)))
        self.assertEqual(rig.push(sb=1.0).smoothing_level, 0)
        self.assertEqual(rig.push(sb=-1.0).smoothing_level, 2)

    def test_custom_levels_and_factors(self):
        rig = self.armed(expo_levels=(0.1, 0.3, 1.0), expo_throttle_factor=0.5)
        c = rig.push(sb=1.0, thr=0.5)
        self.assertAlmostEqual(c.expo, 1.0)
        self.assertAlmostEqual(c.throttle, expo_of(0.5, 0.5), places=6)
        self.assertIn('згладжування вимкнено (10 %)', [r.note for r in rig.mapper.take_requests()])

    def test_reconnect_keeps_the_level_and_does_not_journal_it_again(self):
        rig = self.armed()
        rig.push(sb=0.0)
        rig.mapper.take_requests()
        rig.mapper.on_disconnected(rig.info(), 'removed')
        c = rig.connect()
        self.assertEqual(c.smoothing_level, 1)
        self.assertEqual(self.notes(rig), [])
        rig.mapper.set_mapping(buttons_mapping())                      # no smoothing control: the last level stays
        self.assertEqual(rig.push().smoothing_level, 1)
        self.assertAlmostEqual(rig.push().expo, 0.4)

    def test_back_from_the_slider_to_the_same_level_is_journaled(self):
        # review S4.6.7: SB unreadable, the slider took over; SB back at the same level changes the expo again
        raw = levels_mapping().to_dict()
        raw['smoothing'] = {'source': {'kind': 'axis', 'index': S1}}
        raw['smoothing_switch']['source']['index'] = 30           # an axis this device lacks: unreadable
        from robot.control_input import DeviceMapping
        rig = self.armed(levels_mapping())
        rig.push(sb=0.0)
        rig.mapper.take_requests()
        rig.mapper.set_mapping(DeviceMapping.from_dict(raw))
        self.assertIsNone(rig.push(s1=1.0).smoothing_level)        # the slider is in charge
        rig.mapper.set_mapping(levels_mapping())
        self.assertEqual(rig.push().smoothing_level, 1)
        self.assertEqual(self.notes(rig), [('smoothing', 'Пульт: SB', 'згладжування середнє (40 %)')])

    def test_switch_wins_over_a_slider_in_the_same_file(self):
        raw = levels_mapping().to_dict()
        raw['smoothing'] = {'source': {'kind': 'axis', 'index': S1}}
        from robot.control_input import DeviceMapping
        rig = self.armed(DeviceMapping.from_dict(raw))
        c = rig.push(sb=1.0, s1=-1.0)
        self.assertEqual((c.smoothing_level, c.smoothing), (2, None))
        self.assertAlmostEqual(c.expo, 0.8)

    def test_level_text(self):
        from robot.control_input import smoothing_level_text
        self.assertEqual([smoothing_level_text(i, e) for i, e in ((0, 0.0), (1, 0.4), (2, 0.8), (0, 0.1))],
                         ['вимкнено', 'середнє (40 %)', 'сильне (80 %)', 'вимкнено (10 %)'])

    def test_mapping_round_trip_and_bad_order(self):
        from robot.control_input import DeviceMapping
        m = levels_mapping(order=(2, 1, 0))
        again = DeviceMapping.from_dict(m.to_dict())
        self.assertEqual((again.smoothing_switch.order, again.smoothing_switch.label), ([2, 1, 0], 'SB'))
        self.assertEqual(again.labels()['smoothing_switch'], 'SB')
        for order in ([0, 2, 1], [0, 1], [1, 0, 2]):
            raw = m.to_dict()
            raw['smoothing_switch']['order'] = order
            with self.subTest(order=order), self.assertRaises(ValueError):
                DeviceMapping.from_dict(raw)

    def test_settings_range_and_tooltip(self):
        from robot.settings import JOYSTICK_TOOLTIPS, JoystickSettings
        self.assertEqual(tuple(JoystickSettings().expo_levels), (0.0, 0.4, 0.8))
        for bad in ((0.0, 0.4), (0.0, 0.4, 1.1), (-0.1, 0.4, 0.8), (0.0, 0.4, 0.8, 1.0), ('0', 'x', '1'), None):
            with self.subTest(levels=bad), self.assertRaises(ValueError):
                JoystickSettings(expo_levels=bad).validate()
        self.assertTrue(JOYSTICK_TOOLTIPS['expo_levels'].startswith('NEW.'))
        self.assertIn('0..1', JOYSTICK_TOOLTIPS['expo_levels'])
        self.assertIn('SB', JOYSTICK_TOOLTIPS['expo_levels'])


class SdReverseTest(WatchdogTestCase):
    """S4.6.7: reverse on the SD button (toggle): normal at start, a reconnect never flips it."""

    def test_sd_held_at_start_or_reconnect_does_not_flip(self):
        rig = Rig(self, levels_mapping(), block_at_start=True)
        rig.buttons[SD] = True                                     # SD held while the program starts
        c = rig.connect()
        c = rig.push()
        self.assertFalse(c.reverse)
        rig.buttons[SD] = False
        rig.push()
        press(rig, SD)                                            # a real press: REVERSE
        self.assertTrue(rig.push().reverse)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        rig.buttons[SD] = True                                     # held while it comes back
        rig.connect()
        self.assertTrue(rig.push().reverse)
        rig.buttons[SD] = False
        self.assertTrue(rig.push().reverse)
        notes = [(r.source, r.note) for r in rig.mapper.take_requests() if r[0] == 'reverse']
        self.assertEqual(notes, [('Пульт: SD', 'РЕВЕРС увімкнено')])

    def test_every_press_is_journaled_even_while_pending(self):
        rig = Rig(self, levels_mapping())
        rig.connect()
        rig.push(arm=1.0, thr=0.5)
        rig.mapper.take_requests()
        press(rig, SD)                                            # while driving: waits for centred sticks
        press(rig, SD)                                            # pressed again: the change is cancelled
        self.assertEqual([(r.source, r.note) for r in rig.mapper.take_requests()],
                         [('Пульт: SD', PENDING), ('Пульт: SD', 'реверс не змінено')])
        self.assertFalse(rig.push().reverse)

    def test_a_switch_in_hold_mode_still_works(self):
        rig = Rig(self, reverse_mapping())                        # SB-like 3-position switch, hold
        rig.connect()
        self.assertEqual(rig.mapper.mapping.button_mode('reverse'), 'hold')
        self.assertTrue(rig.push(rev=1.0).reverse)
        self.assertFalse(rig.push(rev=0.0).reverse)


class SoftwareStopTest(WatchdogTestCase):
    """S4.6.3: the console's Space key (later the UI STOP button): neutral + DISARM, not latched: driving
    again needs SF DISARM -> ARM."""

    def driving(self, rig):
        rig.connect()
        rig.push(arm=1.0)
        c = rig.push(thr=0.5, str=0.5)
        self.assertGreater(c.throttle, 0.4)
        rig.mapper.take_requests()

    def test_stop_is_neutral_at_once_and_a_stop_request(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        c = rig.mapper.software_stop(source='Клавіатура: Пробіл')
        self.assertEqual((c.throttle, c.steering, c.throttle_blocked, c.steering_blocked, c.arm_switch_needs_reset),
                         (0.0, 0.0, STOPPED, STOPPED, True))
        self.assertEqual([(r[0], r.source, r.note) for r in rig.mapper.take_requests()],
                         [('stop', 'Клавіатура: Пробіл', 'СТОП')])
        c = rig.push(thr=0.5, str=0.5)
        self.assertEqual((c.throttle, c.steering, c.throttle_blocked), (0.0, 0.0, STOPPED))
        self.assertEqual(rig.mapper.take_requests(), [])          # nothing more from the reads

    def test_driving_again_needs_sf_up_then_down(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.mapper.software_stop()
        c = rig.push(arm=1.0, thr=0.0, str=0.0)                    # SF still down: nothing
        self.assertEqual((c.throttle_blocked, c.arm_requests), (STOPPED, 1))
        c = rig.push(arm=-1.0)
        self.assertEqual(c.throttle_blocked, DISARMED)
        c = rig.push(arm=1.0)                                     # the fresh edge
        self.assertEqual((c.arm_requests, c.throttle_blocked), (2, None))
        self.assertGreater(rig.push(thr=0.5).throttle, 0.4)

    def test_stop_with_sf_up_needs_only_the_arm_edge(self):
        rig = Rig(self, buttons_mapping())
        rig.connect()
        c = rig.mapper.software_stop()
        self.assertEqual((c.throttle_blocked, c.arm_switch_needs_reset), (STOPPED, False))
        c = rig.push(arm=1.0)
        self.assertEqual((c.arm_requests, c.throttle_blocked), (1, None))

    def test_works_while_the_joystick_is_unplugged(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        rig.mapper.software_stop()
        self.assertEqual([k for k, _t in rig.mapper.take_requests()], ['stop'])
        rig.axes[ARM] = 1.0                                       # plugged back with SF still down
        c = rig.connect()
        c = rig.push(thr=0.0)
        c = rig.push(thr=0.5)
        self.assertEqual((c.throttle, c.arm_switch_needs_reset), (0.0, True))

    def test_without_a_mapping(self):
        from robot.control_input import ControlMapper
        mapper = ControlMapper()
        c = mapper.software_stop()
        self.assertEqual((c.throttle, c.steering), (0.0, 0.0))
        self.assertEqual([k for k, _t in mapper.take_requests()], ['stop'])

    def test_snapshot_and_requests_are_taken_together(self):
        rig = Rig(self, buttons_mapping())
        self.driving(rig)
        rig.mapper.software_stop()
        c, requests = rig.mapper.snapshot_and_requests()
        self.assertEqual((c.throttle, [k for k, _t in requests]), (0.0, ['stop']))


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
        self.assertEqual((c.connected, c.throttle, c.steering, c.throttle_blocked),
                         (True, 0.0, 0.0, 'пульт не налаштовано'))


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
        mapper = ControlMapper(js, store, block_at_start=False)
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
        rig = Rig(self, buttons_mapping())
        rig.connect()
        rig.mapper.software_stop(source='Клавіатура: Пробіл')
        self.assertEqual([(r[0], r.source, r.note) for r in rig.mapper.take_requests()],
                         [('stop', 'Клавіатура: Пробіл', 'СТОП')])

    def test_labels_round_trip_and_short_names(self):
        from robot.control_input import DeviceMapping, Source
        m = buttons_mapping()
        m.arm.label = 'SF'
        self.assertEqual(DeviceMapping.from_dict(m.to_dict()).arm.label, 'SF')
        self.assertEqual([Source('axis', 5).short(), Source('button', 1).short(),
                          Source('axis_switch', 7, positions=3).short(), Source('hat', 0, direction='up').short()],
                         ['A5', 'B1', 'A7', 'H0 up'])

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
        self.assertEqual((m.throttle.source.index, m.steering.source.index, m.arm, m.aux, m.calibration),
                         (1, 0, None, {}, {}))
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
        self.assertEqual(m.button_mode('camera_swap'), 'toggle')
        self.assertEqual(m.ignored, ['mode', 'estop'])              # S4.6.2 / S4.6.3
        saved = m.to_dict()                                       # written out explicitly from now on
        self.assertEqual(saved['aux']['camera_swap']['button_mode'], 'toggle')
        self.assertNotIn('estop', saved)
        m.aux['camera_swap'].button_mode = 'hold'
        MappingStore(folder).save(m)
        self.assertEqual(MappingStore(folder).load(GUID).button_mode('camera_swap'), 'hold')

    def test_old_mode_switch_is_ignored_with_one_note_and_dropped_on_save(self):
        # S4.6.2: no mode function any more (MANUAL is set by the program on ARM)
        from robot.control_input import MappingStore
        m = mapping()                                               # has 'mode' and 'estop' entries
        self.assertEqual(m.ignored, ['mode', 'estop'])
        self.assertFalse(hasattr(m, 'estop'))                       # S4.6.3: no estop function
        self.assertFalse(hasattr(m, 'mode'))
        self.assertNotIn('mode', m.to_dict())
        self.assertNotIn('ignored', m.to_dict())
        self.assertNotIn('modes', m.to_dict()['arm'])
        rig = Rig(self)
        old = m.to_dict()
        old['mode'] = {'source': {'kind': 'axis_switch', 'index': MODE, 'positions': 3},
                       'modes': ['MANUAL', 'HOLD', '']}              # the file as S3..S4.6.1 wrote it
        old['estop'] = {'source': {'kind': 'button', 'index': 1}, 'on': [1], 'button_mode': 'toggle'}
        with open(rig.store.path(GUID), 'w', encoding='utf-8') as f:
            json.dump(old, f)
        rig.connect()
        notes = [r for r in rig.mapper.take_requests() if r[0] == 'note']
        self.assertEqual(len(notes), 1)
        self.assertIn('РЕЖИМ, АВАРІЙНА ЗУПИНКА', notes[0].note)
        self.assertIn('joy_probe --learn', notes[0].note)
        rig.mapper.on_disconnected(rig.info(), 'removed')
        rig.connect()                                               # a reconnect: not again
        self.assertEqual([r for r in rig.mapper.take_requests() if r[0] == 'note'], [])
        MappingStore(rig.folder).save(MappingStore(rig.folder).load(GUID))
        self.assertEqual(MappingStore(rig.folder).load(GUID).ignored, [])

    def test_bad_button_mode_is_rejected(self):
        from robot.control_input import DeviceMapping
        with self.assertRaises(ValueError):
            DeviceMapping.from_dict({'guid': GUID, 'aux': {'camera_swap': {
                'source': {'kind': 'button', 'index': 1}, 'button_mode': 'latch'}}})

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
