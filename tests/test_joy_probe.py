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


def _axis_state(index, value):
    axes = [0.0] * 8
    axes[index] = value
    return states([axes])[0]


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

    def test_slider_is_learned_as_a_continuous_axis(self):
        # S4.6.5 / S4.6.6: S1 moved from the bottom to the top; top = +1 after the invert
        from robot.joystick_learn import Pick, learn_slider
        from robot.control_input import Source
        up = [-1.0 + i * 0.05 for i in range(41)]                      # -1 .. +1, a slider sweep
        m = learn_slider(Pick(Source('axis', 6), 2.0, up), final_state=states([[0, 0, 0, 0, 0, 0, 1.0]])[0])
        self.assertEqual((m.source.kind, m.source.index, m.invert), ('axis', 6, False))
        down = list(reversed(up))                                      # an axis that grows downwards
        m = learn_slider(Pick(Source('axis', 6), 2.0, down), final_state=states([[0, 0, 0, 0, 0, 0, -1.0]])[0])
        self.assertTrue(m.invert)
        with self.assertRaises(ValueError):                            # a switch: 3 positions only
            learn_slider(Pick(Source('axis', 5), 2.0, [-1.0] * 5 + [0.0] * 5 + [1.0] * 5),
                         final_state=states([[0, 0, 0, 0, 0, 1.0]])[0])
        with self.assertRaises(ValueError):
            learn_slider(Pick(Source('button', 1), 1.0, []), final_state=None)
        # review: the direction comes from the sweep's order, not from where it stopped
        back = up + [1.0 - i * 0.05 for i in range(1, 25)]             # up to the top, then 60 % back down
        self.assertFalse(learn_slider(Pick(Source('axis', 6), 2.0, back),
                                      final_state=states([[0, 0, 0, 0, 0, 0, -0.2]])[0]).invert)
        with self.assertRaises(ValueError):                            # only a third of the travel
            learn_slider(Pick(Source('axis', 6), 0.6, [i * 0.05 for i in range(13)]), final_state=None)

    def test_left_in_position_must_differ_from_rest(self):
        # review: SB already down at rest and left down: "ON = every other position" would invert REVERSE
        from robot.joystick_learn import Pick, learn_switch
        from robot.control_input import Source
        values = [1.0] * 5 + [0.0] * 5 + [-1.0] * 5
        down = states([[0, 0, 0, 0, 0, -1.0]])[0]
        with self.assertRaisesRegex(ValueError, 'іншого положення'):
            learn_switch(Pick(Source('axis', 5), 2.0, values), final_state=down, rest_state=down,
                         left_in_position=True)
        m = learn_switch(Pick(Source('axis', 5), 2.0, values), final_state=down,
                         rest_state=states([[0, 0, 0, 0, 0, 1.0]])[0], left_in_position=True)
        self.assertEqual(m.on, [0])

    def test_learn_order_and_radio_names(self):
        from robot.joystick_learn import FUNCTIONS, RADIO_NAMES
        # S4.6.7: the final TX12 layout: reverse = SD (toggle button), smoothing = SB levels
        self.assertEqual([f[0] for f in FUNCTIONS],
                         ['throttle', 'steering', 'arm', 'reverse', 'smoothing_switch', 'camera_swap'])
        self.assertEqual(FUNCTIONS[4][2], 'levels')
        self.assertIn('SD', FUNCTIONS[3][3])
        self.assertIn('SB', FUNCTIONS[4][3])
        self.assertEqual(RADIO_NAMES, {'arm': 'SF', 'reverse': 'SD', 'smoothing_switch': 'SB', 'camera_swap': 'SA'})

    def test_levels_from_the_order_of_the_positions(self):
        from robot.control_input import Source
        from robot.joystick_learn import Pick, learn_levels
        held = lambda *vals: [v for v in vals for _ in range(5)]          # noqa: E731
        rest = states([[-1.0]])[0]
        for values, rest_value, order in ((held(-1.0, 0.0, 1.0), -1.0, [0, 1, 2]),     # off at the top (-1)
                                          (held(1.0, 0.0, -1.0), 1.0, [2, 1, 0]),
                                          (held(-1.0, 1.0, 0.0, -1.0, 0.0, 1.0), 0.0, [0, 1, 2]),   # tries: last 3
                                          (held(0.0, 1.0), -1.0, [0, 1, 2])):          # started at off (rest)
            with self.subTest(values=values[::5]):
                lm = learn_levels(Pick(Source('axis', 7), 2.0, values), rest_state=_axis_state(7, rest_value))
                self.assertEqual((lm.source.kind, lm.source.index, lm.source.positions, lm.order),
                                 ('axis_switch', 7, 3, order))
        for values, why in ((held(-1.0, 1.0, 0.0), 'середнє'),            # ended in the middle
                            (held(0.0, -1.0, 1.0), 'середнє'),            # skipped the middle on the way
                            ([i / 50 for i in range(-50, 51)], 'повзунок'),       # a slider, not a switch
                            (held(-1.0) + [-1 + i / 20 for i in range(1, 20)] + held(0.0) +      # a slider
                             [i / 20 for i in range(1, 20)] + held(1.0), 'повзунок'),       # with pauses
                            (held(-1.0) + [0.0] + held(1.0), 'середнє положення не втримано')):   # flicked
            with self.subTest(bad=values[::5]), self.assertRaisesRegex(ValueError, why):
                learn_levels(Pick(Source('axis', 7), 2.0, values), rest_state=_axis_state(7, values[0]))
        with self.assertRaises(ValueError):                                # a button has no 3 positions
            learn_levels(Pick(Source('button', 1), 1.0, []), rest_state=rest)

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
        with open(os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), 'w', encoding='utf-8') as f:
            json.dump({                                             # an S4.5 file, with the old mode switch
                'guid': GUID, 'throttle': {'source': {'kind': 'axis', 'index': 1}},
                'steering': {'source': {'kind': 'axis', 'index': 0}},
                'arm': {'source': {'kind': 'axis_switch', 'index': 4, 'positions': 3}, 'on': [2]},
                'mode': {'source': {'kind': 'axis_switch', 'index': 5, 'positions': 3},
                         'modes': ['MANUAL', 'HOLD', '']},
                'estop': {'source': {'kind': 'axis_switch', 'index': 6, 'positions': 2}, 'on': [1]}}, f)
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
        self.assertIn('THR +0.00 STR +0.00 ARM on(reset needed) conn yes', text)
        self.assertNotIn('ESTOP', text)                             # S4.6.3: no estop
        self.assertNotIn('MODE', text)                              # S4.6.2: no mode switch
        self.assertIn('функцію РЕЖИМ, АВАРІЙНА ЗУПИНКА більше не використовується', text)    # the old file's entry
        self.assertRegex(text, r'THR \+0\.00 .*throttle: чекаю газ 0 після підключення|THR \+0\.42')
        self.assertNotIn(' DM ', text)                             # no dead-man mapped
        self.assertIn('mapping: ' + os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), text)
        self.assertRegex(text, r'A1 \[[ #|-]+\] [+-]\d\.\d\d')       # raw axis bars with values
        self.assertIn('connected: Radiomaster TX12 Joystick', text)

    def test_control_line_shows_camera_and_steering_block(self):
        from robot.control_input import ControlInput
        from tools.joy_probe import control_line
        c = ControlInput(connected=True, aux={'camera_swap': True}, camera_swapped=True,
                         throttle_blocked='роззброєно перемикачем ARM', steering_blocked='роззброєно перемикачем ARM')
        line = control_line(c)
        self.assertIn('conn yes  CAM swapped', line)
        self.assertNotIn('camera_swap', line)
        self.assertIn('throttle: роззброєно перемикачем ARM  steering: роззброєно перемикачем ARM', line)
        self.assertIn('CAM main', control_line(ControlInput(aux={'camera_swap': False})))
        line = control_line(ControlInput(aux={'reverse': True}, reverse=True, smoothing=0.4))   # S4.6.6
        self.assertIn('REV on', line)
        self.assertIn('SMOOTH 40%', line)
        self.assertNotIn('reverse', line)
        self.assertIn('REV pending', control_line(ControlInput(aux={'reverse': True}, reverse_pending=True)))
        self.assertNotIn('REV', control_line(ControlInput()))
        self.assertNotIn('SMOOTH', control_line(ControlInput()))
        self.assertIn('SMOOTH середнє (40 %)', control_line(ControlInput(smoothing_level=1, expo=0.4)))   # S4.6.7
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

    def learn_all(self, before=None):
        """--learn with the final TX12 layout (S4.6.7); `before`: a mapping file saved first. -> (saved, text)"""
        if before is not None:
            with open(os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), 'w', encoding='utf-8') as f:
                json.dump(before, f)
        # the "user" reacts to each prompt by moving the asked control on the fake TX12
        moves = {
            'ГАЗ': [(1, 0.9), (1, 0.0)],                            # right stick vertical (axis 1)
            'КЕРМО': [(0, -0.8), (0, 0.0)],                         # left stick horizontal (axis 0)
            'ОЗБРОЄННЯ': [(4, 0.0), (4, 1.0)],                      # SF: middle, then down (= ARM) and left
            'РЕВЕРС': [('button', 1, True), ('button', 1, False)],  # SD: a press
            'ЗГЛАДЖУВАННЯ': [(5, -1.0), (5, 0.0), (5, 1.0)],        # SB: off (up), medium, strong
            'зміна камери': [(7, 1.0), (7, -1.0)],                  # SA
        }

        def on_line(line):
            for key, steps in moves.items():
                if line.startswith('Рухніть') and key in line:
                    def play(steps=steps):
                        time.sleep(0.15)
                        for step in steps:
                            if step[0] == 'button':
                                self.fake.set_button(GUID, step[1], step[2])
                            else:
                                self.fake.set_axis(GUID, *step)
                            time.sleep(0.25)
                    threading.Thread(target=play, daemon=True).start()
        code, lines = self.run_probe('--learn', '--learn-seconds', '1.2', '--rest-seconds', '0.4',
                                     answers=['т'] * 6 + ['т'], on_line=on_line)
        text = '\n'.join(lines)
        self.assertEqual(code, 0, text)
        with open(os.path.join(self.folder, 'joystick_{}.json'.format(GUID)), encoding='utf-8') as f:
            return json.load(f), text

    def assert_final_layout(self, saved, text):
        rev = saved['aux']['reverse']
        self.assertEqual((rev['source']['kind'], rev['source']['index'], rev['on'], rev['label'], rev['button_mode']),
                         ('button', 1, [1], 'SD', 'toggle'))
        sb = saved['smoothing_switch']
        self.assertEqual((sb['source']['kind'], sb['source']['index'], sb['source']['positions'], sb['order'],
                          sb['label']), ('axis_switch', 5, 3, [0, 1, 2], 'SB'))
        self.assertIsNone(saved['smoothing'])                       # no slider any more
        self.assertIn('ЗГЛАДЖУВАННЯ: axis 5 as 3-position switch', text)
        self.assertIn('вимкнено = положення 0', text)
        self.assertIn('назва в журналі: SB', text)
        self.assertIn('назва в журналі: SD', text)

    def test_learn_end_to_end_saves_the_mapping(self):
        saved, text = self.learn_all()
        self.assertIn('рекомендовано: правий стік вперед / назад', text)
        self.assertNotIn('DEAD-MAN', text)                          # only with --with-deadman
        self.assertEqual(saved['throttle']['source'], {'kind': 'axis', 'index': 1, 'direction': None,
                                                       'positions': None, 'thresholds': None})
        self.assertEqual(saved['steering']['source']['index'], 0)
        self.assertEqual((saved['arm']['source']['kind'], saved['arm']['source']['positions'], saved['arm']['on']),
                         ('axis_switch', 3, [2]))
        self.assertNotIn('mode', saved)
        self.assertNotIn('РЕЖИМ', text)                             # S4.6.2: not asked for any more
        self.assertNotIn('estop', saved)
        self.assertNotIn('АВАРІЙНА', text)                          # S4.6.3: not asked for any more
        self.assertEqual(saved['aux']['camera_swap']['source']['index'], 7)
        self.assertIsNone(saved['deadman'])
        self.assertEqual((saved['arm']['label'], saved['aux']['camera_swap']['label']), ('SF', 'SA'))
        self.assert_final_layout(saved, text)

    def test_skipped_reverse_keeps_its_control_out_of_smoothing(self):
        # review S4.6.7: REVERSE skipped -> the file's reverse on SB stays, and SB must not become smoothing too
        from robot.control_input import DeviceMapping, MappingStore
        store = MappingStore(self.folder)
        store.save(DeviceMapping.from_dict({'guid': GUID, 'aux': {'reverse': {
            'source': {'kind': 'axis_switch', 'index': 5, 'positions': 3}, 'on': [2], 'label': 'SB'}}}))

        def on_line(line):
            if line.startswith('Рухніть') and 'ЗГЛАДЖУВАННЯ' in line:
                def play():
                    time.sleep(0.05)
                    for value in (-1.0, 0.0, 1.0):
                        self.fake.set_axis(GUID, 5, value)
                        time.sleep(0.1)
                threading.Thread(target=play, daemon=True).start()
        code, lines = self.run_probe('--learn', '--learn-seconds', '0.3', '--rest-seconds', '0.1',
                                     answers=['т'], on_line=on_line)
        text = '\n'.join(lines)
        self.assertEqual(code, 0, text)
        self.assertIn('РЕВЕРС: лишається з файлу: axis 5 as 3-position switch', text)
        m = store.load(GUID)
        self.assertIsNone(m.smoothing_switch)
        self.assertEqual(m.aux['reverse'].source.index, 5)

    def test_expo_levels_option(self):
        from tools.joy_probe import parse_args
        self.assertEqual(parse_args(['--expo-levels', '0,0.2,0.5']).expo_levels, (0.0, 0.2, 0.5))
        for bad in ('0,0.2', '0,x,1', '0,0.2,2'):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_probe('--expo-levels', bad)[0], 6)

    def test_learn_migrates_a_file_saved_with_an_old_layout(self):
        # S4.6.7: the S4.6.6 layout (reverse = SB switch in hold mode, smoothing = S1 slider) plus the S3 user
        # file's mode / estop (estop was SD = button 1): the names and the hold mode of the OLD controls must
        # not stick to the new ones, the slider entry goes, mode / estop are dropped
        sw = lambda kind, index, **kw: dict({'source': dict({'kind': kind, 'index': index}, **kw)})   # noqa: E731
        before = {'guid': GUID, 'name': TX12['name'],
                  'mode': dict(sw('axis_switch', 6, positions=3), modes=['', 'HOLD', 'MANUAL']),
                  'estop': dict(sw('button', 1), on=[1]),
                  'smoothing': dict(sw('axis', 6), label='S1'),
                  'aux': {'reverse': dict(sw('axis_switch', 5, positions=3), on=[2], label='SB', button_mode='hold'),
                          'camera_swap': dict(sw('button', 0), on=[1], label='SA', button_mode='toggle')}}
        saved, text = self.learn_all(before)
        self.assertNotIn('mode', saved)
        self.assertNotIn('estop', saved)
        self.assert_final_layout(saved, text)

    def test_relearn_keeps_the_button_mode_set_in_the_file(self):
        # review: --learn replaced the entry and dropped a user's "button_mode": "hold"
        from robot.control_input import DeviceMapping, MappingStore
        store = MappingStore(self.folder)
        store.save(DeviceMapping.from_dict({'guid': GUID, 'aux': {'camera_swap': {
            'source': {'kind': 'button', 'index': 1}, 'button_mode': 'hold'}}}))

        def on_line(line):
            if line.startswith('Рухніть') and 'камери' in line:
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
        sw = m.aux['camera_swap']
        self.assertEqual((sw.source.kind, sw.source.index, m.button_mode('camera_swap')), ('button', 1, 'hold'))

    def test_relearn_keeps_a_label_set_in_the_file(self):
        # review: a label the user corrected ("SE") must survive a new --learn
        from robot.control_input import DeviceMapping, MappingStore
        store = MappingStore(self.folder)
        store.save(DeviceMapping.from_dict({'guid': GUID, 'aux': {'camera_swap': {
            'source': {'kind': 'button', 'index': 1}, 'label': 'SD'}}}))

        def on_line(line):
            if line.startswith('Рухніть') and 'камери' in line:
                def play():
                    time.sleep(0.15)
                    self.fake.set_button(GUID, 1, True)
                    time.sleep(0.25)
                    self.fake.set_button(GUID, 1, False)
                threading.Thread(target=play, daemon=True).start()
        code, lines = self.run_probe('--learn', '--learn-seconds', '0.4', '--rest-seconds', '0.2',
                                     answers=['т', 'т'], on_line=on_line)
        self.assertEqual(code, 0, '\n'.join(lines))
        self.assertEqual(store.load(GUID).aux['camera_swap'].label, 'SD')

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

