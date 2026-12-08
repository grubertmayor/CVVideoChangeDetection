"""S3.3: robot.joystick_learn (learn / calibrate logic) and tools/joy_probe (console) on the fake backend."""
import json
import os
import random
import shutil
import tempfile
import threading
import time
import unittest
import unittest.mock

from tests import WatchdogTestCase

GUID = '0300437f09120000544f000000000000'
TX12 = dict(name='Radiomaster TX12 Joystick', guid=GUID, axes=8, buttons=24, hats=0)


def states(axes_list, buttons=None):
    from robot.joystick import JoystickState
    return [JoystickState(tuple(a), tuple(buttons or [False] * 4), (), 0.0) for a in axes_list]


def noisy(rng, base, n, noise=0.03):
    return [[v + rng.uniform(-noise, noise) for v in base] for _ in range(n)]


class LearnLogicTest(WatchdogTestCase):
    def test_picks_the_moved_axis_despite_noise_elsewhere(self):
        from robot.joystick_learn import noise_levels, pick_control
        rng = random.Random(1)
        base = [0.0, 0.0, 0.48, 0.0]
        rest = states(noisy(rng, base, 30))
        moved_axes = noisy(rng, base, 40, noise=0.08)              # other axes noisier while moving
        for i, row in enumerate(moved_axes):
            row[1] = min(1.0, i / 20)                              # the throttle stick goes forward
        pick = pick_control(rest, states(moved_axes))
        self.assertEqual((pick.source.kind, pick.source.index), ('axis', 1))
        self.assertGreater(pick.change, 0.9)
        self.assertLess(max(noise_levels(rest)), 0.061)            # +-0.03 around a value: <= 0.06 from the median

    def test_nothing_moved_is_none_and_excluded_controls_are_skipped(self):
        from robot.joystick_learn import pick_control
        rng = random.Random(2)
        rest = states(noisy(rng, [0.0] * 4, 30))
        self.assertIsNone(pick_control(rest, states(noisy(rng, [0.0] * 4, 30, noise=0.05))))
        moved = noisy(rng, [0.0] * 4, 30)
        for row in moved:
            row[0], row[2] = 1.0, 0.5
        self.assertEqual(pick_control(rest, states(moved), exclude={'axis 0'}).source.index, 2)

    def test_button_is_picked(self):
        from robot.joystick_learn import pick_control
        rest = states([[0.0] * 4] * 10)
        moved = states([[0.0] * 4] * 5, buttons=[False, False, True, False])
        self.assertEqual(pick_control(rest, moved).source.describe(), 'button 2')

    def test_three_and_two_position_switches_from_axis_values(self):
        from robot.joystick_learn import Pick, learn_switch
        from robot.control_input import Source
        rng = random.Random(3)
        rest = states([[-1.0]])[0]
        values = [-1 + rng.uniform(-0.01, 0.01) for _ in range(10)] + [0.3, 0.6] + \
                 [rng.uniform(-0.01, 0.01) for _ in range(10)] + [1 + rng.uniform(-0.01, 0.0) for _ in range(10)]
        sw = learn_switch(Pick(Source('axis', 0), 2.0, values), final_state=states([[1.0]])[0], rest_state=rest)
        self.assertEqual((sw.source.kind, sw.source.positions, sw.on), ('axis_switch', 3, [2]))
        self.assertEqual([round(t, 1) for t in sw.source.thresholds], [-0.5, 0.5])
        two = [-1.0] * 5 + [1.0] * 5
        estop = learn_switch(Pick(Source('axis', 0), 2.0, two), final_state=rest, rest_state=rest)   # went back
        self.assertEqual((estop.source.positions, estop.on), (3, [1, 2]))           # end to end: middle kept
        mode = learn_switch(Pick(Source('axis', 0), 2.0, values), rest_state=rest, modes=['MANUAL', 'HOLD', ''])
        self.assertEqual(mode.modes, ['MANUAL', 'HOLD', ''])
        # MANUAL is the position the switch was left in, whichever end of the axis that is (TX12: up = +1)
        up = learn_switch(Pick(Source('axis', 0), 2.0, values), final_state=states([[1.0]])[0], rest_state=rest,
                          modes=['MANUAL', 'HOLD', ''])
        self.assertEqual(up.modes, ['', 'HOLD', 'MANUAL'])
        # a real 2-position switch as MODE: both ends get a mode (the made-up middle stays spare)
        two_mode = learn_switch(Pick(Source('axis', 0), 2.0, [-1.0] * 5 + [1.0] * 5),
                                final_state=states([[1.0]])[0], rest_state=rest, modes=['MANUAL', 'HOLD', ''])
        self.assertEqual(two_mode.modes, ['HOLD', '', 'MANUAL'])
        # a 3-position switch flicked past its middle looks like 2 end positions: the middle (exactly 0.0
        # on the TX12) must not count as ON (arm = down = -1 only)
        flick = [1.0] * 5 + [-1.0] * 5
        arm = learn_switch(Pick(Source('axis', 0), 2.0, flick), final_state=states([[-1.0]])[0],
                           rest_state=states([[1.0]])[0])
        self.assertEqual(arm.on, [0])
        self.assertEqual([arm.source.position(st) for st in states([[-1.0], [0.0], [1.0]])], [0, 1, 2])
        with self.assertRaises(ValueError):                         # a stick sweep is not a switch
            learn_switch(Pick(Source('axis', 0), 2.0, [i / 50 for i in range(-50, 51)]), rest_state=rest)

    def test_calibrate(self):
        from robot.joystick_learn import calibrate
        rest = states([[0.02, 0.48, 0.0]] * 10)
        moved = states([[-0.93, 0.48, 0.0], [0.97, 0.48, 0.0], [0.1, 0.48, 0.0]])
        self.assertEqual(calibrate(rest, moved), {'0': [-0.93, 0.02, 0.97]})
        self.assertEqual(calibrate(rest, []), {})                  # nothing arrived while moving
        self.assertEqual(calibrate([], moved), {})


class ProbeCase(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        from robot.joystick import FakeJoystickSource
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((4, -1.0), (5, -1.0), (6, -1.0), (7, -1.0)):
            self.fake.set_axis(GUID, index, value)

    def run_probe(self, *argv, answers=(), on_line=None):
        from tools import joy_probe
        lines, answers = [], list(answers)

        def out(line):
            lines.append(line)
            if on_line:
                on_line(line)

        def ask(prompt):
            lines.append(prompt)
            return answers.pop(0) if answers else ''
        code = joy_probe.main(list(argv) + ['--mapping-dir', self.folder], out=out, ask=ask,
                              source_factory=lambda: self.fake)
        return code, lines


class ProbeTest(ProbeCase):
    def test_list(self):
        code, lines = self.run_probe('--list')
        self.assertEqual(code, 0)
        text = '\n'.join(lines)
        self.assertIn('Radiomaster TX12 Joystick', text)
        self.assertIn(GUID, text)
        self.assertRegex(text, r'Radiomaster TX12 Joystick +' + GUID + r' +8 +24 +0')

    def test_live_view_shows_raw_and_mapped_lines(self):
        from robot.control_input import DeviceMapping, MappingStore
        MappingStore(self.folder).save(DeviceMapping.from_dict({
            'guid': GUID, 'throttle': {'source': {'kind': 'axis', 'index': 1}},
            'steering': {'source': {'kind': 'axis', 'index': 0}},
            'arm': {'source': {'kind': 'axis_switch', 'index': 4, 'positions': 3}, 'on': [2]},
            'mode': {'source': {'kind': 'axis_switch', 'index': 5, 'positions': 3}, 'modes': ['MANUAL', 'HOLD', '']},
            'estop': {'source': {'kind': 'axis_switch', 'index': 6, 'positions': 2}, 'on': [1]}}))
        self.fake.set_axis(GUID, 4, 1.0)                           # SF already in ARM at start
        self.fake.set_axis(GUID, 5, 0.0)

        def move():
            time.sleep(0.5)
            self.fake.set_axis(GUID, 1, 0.42 * 0.95 + 0.05)        # -> THR +0.42 after the dead zone
            self.fake.set_axis(GUID, 3, 0.5)
        threading.Thread(target=move, daemon=True).start()
        code, lines = self.run_probe('--seconds', '1.2')
        self.assertEqual(code, 0)
        text = '\n'.join(lines)
        self.assertIn('THR +0.00 STR +0.00 ARM on(reset needed) MODE 1(HOLD) ESTOP off  conn yes', text)
        self.assertRegex(text, r'THR \+0\.00 .*throttle: чекаю газ 0 після підключення|THR \+0\.42')
        self.assertNotIn(' DM ', text)                             # no dead-man mapped
        self.assertIn('mapping: ' + os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), text)
        self.assertRegex(text, r'A1 \[[ #|-]+\] [+-]\d\.\d\d')       # raw axis bars with values
        self.assertIn('connected: Radiomaster TX12 Joystick', text)

    def test_control_line_shows_camera_and_steering_block(self):
        from robot.control_input import ControlInput
        from tools.joy_probe import control_line
        c = ControlInput(connected=True, aux={'camera_swap': True}, camera_swapped=True, estop=True,
                         throttle_blocked='аварійна зупинка', steering_blocked='аварійна зупинка')
        line = control_line(c)
        self.assertIn('ESTOP ON  conn yes  CAM swapped', line)
        self.assertNotIn('camera_swap', line)
        self.assertIn('throttle: аварійна зупинка  steering: аварійна зупинка', line)
        self.assertIn('CAM main', control_line(ControlInput(aux={'camera_swap': False})))
        self.assertNotIn('CAM', control_line(ControlInput()))     # not mapped

    def test_disconnect_and_reconnect_are_printed(self):
        def replug():
            time.sleep(0.4)
            self.fake.unplug(GUID)
            time.sleep(0.4)
            self.fake.plug(**TX12)
        threading.Thread(target=replug, daemon=True).start()
        code, lines = self.run_probe('--seconds', '1.8')
        events = [line for line in lines if 'connected:' in line]
        self.assertEqual([e.split()[1] for e in events], ['connected:', 'disconnected:', 'connected:'], events)
        self.assertRegex(events[1], r'^\d\d:\d\d:\d\d\.\d{3} disconnected: Radiomaster TX12 Joystick \(removed\)')

    def test_learn_end_to_end_saves_the_mapping(self):
        # the "user" reacts to each prompt by moving the asked control on the fake TX12
        moves = {
            'ГАЗ': [(1, 0.9), (1, 0.0)],                            # right stick vertical (axis 1)
            'КЕРМО': [(0, -0.8), (0, 0.0)],                         # left stick horizontal (axis 0)
            'ОЗБРОЄННЯ': [(4, 0.0), (4, 1.0)],                      # SF: middle, then down (= ARM) and left
            'РЕЖИМ': [(5, 0.0), (5, 1.0), (5, -1.0)],               # SC: all three positions
            'АВАРІЙНА': [(6, 1.0), (6, -1.0)],                      # SD: pressed and released
            'зміна камери': [(7, 1.0), (7, -1.0)],                  # SA
        }

        def on_line(line):
            for key, steps in moves.items():
                if line.startswith('Рухніть') and key in line:
                    def play(steps=steps):
                        time.sleep(0.15)
                        for index, value in steps:
                            self.fake.set_axis(GUID, index, value)
                            time.sleep(0.25)
                    threading.Thread(target=play, daemon=True).start()
        code, lines = self.run_probe('--learn', '--learn-seconds', '1.2', '--rest-seconds', '0.4',
                                     answers=['т'] * 6 + ['т'], on_line=on_line)
        text = '\n'.join(lines)
        self.assertEqual(code, 0, text)
        self.assertIn('рекомендовано: правий стік вперед / назад', text)
        self.assertNotIn('DEAD-MAN', text)                          # only with --with-deadman
        with open(os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), encoding='utf-8') as f:
            saved = json.load(f)
        self.assertEqual(saved['throttle']['source'], {'kind': 'axis', 'index': 1, 'direction': None,
                                                       'positions': None, 'thresholds': None})
        self.assertEqual(saved['steering']['source']['index'], 0)
        self.assertEqual((saved['arm']['source']['kind'], saved['arm']['source']['positions'], saved['arm']['on']),
                         ('axis_switch', 3, [2]))
        self.assertEqual((saved['mode']['source']['positions'], saved['mode']['modes']), (3, ['MANUAL', 'HOLD', '']))
        self.assertEqual((saved['estop']['source']['positions'], saved['estop']['on']), (3, [1, 2]))
        self.assertEqual(saved['aux']['camera_swap']['source']['index'], 7)
        self.assertIsNone(saved['deadman'])

    def test_relearn_keeps_the_button_mode_set_in_the_file(self):
        # review: --learn replaced the entry and dropped a user's "button_mode": "hold"
        from robot.control_input import DeviceMapping, MappingStore
        store = MappingStore(self.folder)
        store.save(DeviceMapping.from_dict({'guid': GUID, 'estop': {
            'source': {'kind': 'button', 'index': 1}, 'button_mode': 'hold'}}))

        def on_line(line):
            if line.startswith('Рухніть') and 'АВАРІЙНА' in line:
                def play():
                    time.sleep(0.15)
                    self.fake.set_button(GUID, 1, True)
                    time.sleep(0.25)
                    self.fake.set_button(GUID, 1, False)
                threading.Thread(target=play, daemon=True).start()
        # nothing else is moved: the other functions are skipped after 3 silent attempts (no question)
        code, lines = self.run_probe('--learn', '--learn-seconds', '0.4', '--rest-seconds', '0.2',
                                     answers=['т', 'т'], on_line=on_line)
        self.assertEqual(code, 0, '\n'.join(lines))
        m = store.load(GUID)
        self.assertEqual((m.estop.source.kind, m.estop.source.index, m.button_mode('estop')), ('button', 1, 'hold'))

    def test_calibrate_stores_per_axis(self):
        def on_line(line):
            if line.startswith('Рухайте'):
                def play():
                    time.sleep(0.1)
                    for value in (-0.95, 0.96, 0.0):
                        self.fake.set_axis(GUID, 1, value)
                        self.fake.set_axis(GUID, 0, -value)
                        time.sleep(0.2)
                threading.Thread(target=play, daemon=True).start()
        self.fake.set_axis(GUID, 1, 0.01)
        code, lines = self.run_probe('--calibrate', '--learn-seconds', '1.0', '--rest-seconds', '0.3',
                                     answers=['т'], on_line=on_line)
        self.assertEqual(code, 0, '\n'.join(lines))
        with open(os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), encoding='utf-8') as f:
            calibration = json.load(f)['calibration']
        self.assertEqual(calibration['1'], [-0.95, 0.01, 0.96])
        self.assertEqual(calibration['0'], [-0.96, 0.0, 0.95])

    def test_device_gone_before_the_live_view_starts(self):
        from robot.control_input import DeviceMapping, MappingStore
        from robot.joystick import JoystickPoller
        MappingStore(self.folder).save(DeviceMapping.from_dict({'guid': GUID,
                                                                'throttle': {'source': {'kind': 'axis', 'index': 1}}}))
        with unittest.mock.patch.object(JoystickPoller, 'device', property(lambda poller: None)):
            code, lines = self.run_probe('--seconds', '0.3')
        self.assertEqual(code, 0, lines)
        self.assertIn('mapping: (пульт відключився)', '\n'.join(lines))

    def test_no_device(self):
        self.fake.unplug(GUID)
        code, lines = self.run_probe('--seconds', '0.5')
        self.assertEqual(code, 2)
        self.assertIn('пульт не знайдено', '\n'.join(lines))


if __name__ == '__main__':
    unittest.main()

