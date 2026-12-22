"""S8.2: joy_probe --learn-aux NAME [--kind ...]: a user function gets a control on the radio; --aux-list,
--aux-remove; the live view shows the functions."""
import threading
import time

from tests import WatchdogTestCase
from tests.test_joy_probe import GUID, ProbeCase


def _axis_state(index, value):
    """A TX12-sized read (8 axes, 24 buttons) with one axis set."""
    from robot.joystick import JoystickState
    axes = [0.0] * 8
    axes[index] = value
    return JoystickState(tuple(axes), (False,) * 24, (), 0.0)


class LearnAuxLogicTest(WatchdogTestCase):
    def pick(self, source, values=()):
        from robot.joystick_learn import Pick
        return Pick(source, 1.0, list(values))

    def test_auto_kind_from_the_control(self):
        from robot.control_input import Source
        from robot.joystick_learn import learn_aux
        rest = _axis_state(6, -1.0)
        kind, entry = learn_aux(self.pick(Source('button', 8)), None, rest, rest)
        self.assertEqual((kind, entry.source.kind, entry.button_mode, entry.on), ('toggle', 'button', 'toggle', [1]))
        held = lambda *vals: [v for v in vals for _ in range(5)]                  # noqa: E731
        kind, entry = learn_aux(self.pick(Source('axis', 6), held(-1.0, 0.0, 1.0)), None, rest, _axis_state(6, 1.0))
        self.assertEqual((kind, entry.source.positions, entry.order), ('levels', 3, [0, 1, 2]))
        kind, entry = learn_aux(self.pick(Source('axis', 6), held(-1.0, 1.0)), None, rest, _axis_state(6, 1.0))
        # 2 positions at both ends: learn_switch keeps a middle position of its own (END_TO_END); ON = where it was left
        self.assertEqual((kind, entry.on, entry.button_mode), ('hold', [2], 'hold'))
        sweep = [-1.0 + i * 0.05 for i in range(41)]
        kind, entry = learn_aux(self.pick(Source('axis', 0), sweep), None, _axis_state(0, -1.0), _axis_state(0, 1.0))
        self.assertEqual((kind, entry.source.index, entry.invert), ('analog', 0, False))

    def test_asked_kind_and_refusals(self):
        from robot.control_input import Source
        from robot.joystick_learn import learn_aux
        rest = _axis_state(6, 1.0)
        kind, entry = learn_aux(self.pick(Source('button', 8)), 'hold', rest, rest)
        self.assertEqual((kind, entry.button_mode), ('hold', 'hold'))
        held = lambda *vals: [v for v in vals for _ in range(5)]                  # noqa: E731
        kind, entry = learn_aux(self.pick(Source('axis', 6), held(1.0, 0.0, -1.0)), 'levels', rest,
                                _axis_state(6, -1.0))
        self.assertEqual(entry.order, [2, 1, 0])                                   # off = where it started
        with self.assertRaisesRegex(ValueError, 'повзун'):
            learn_aux(self.pick(Source('button', 8)), 'analog', rest, rest)
        with self.assertRaisesRegex(ValueError, 'перемикач'):
            learn_aux(self.pick(Source('button', 8)), 'levels', rest, rest)


class ProbeAuxTest(ProbeCase):
    def play_on(self, word, steps, step_s=0.2):
        def on_line(line):
            if line.startswith('Рухніть') and word in line:
                def play():
                    time.sleep(0.1)
                    for step in steps:
                        if step[0] == 'button':
                            self.fake.set_button(GUID, step[1], step[2])
                        else:
                            self.fake.set_axis(GUID, *step)
                        time.sleep(step_s)
                threading.Thread(target=play, daemon=True).start()
        return on_line

    def learn(self, name, steps, *extra, answers=('т',), step_s=0.2):
        return self.run_probe('--learn-aux', name, '--learn-seconds', '1.0', '--rest-seconds', '0.3', *extra,
                              answers=list(answers), on_line=self.play_on(name, steps, step_s))

    def saved(self):
        from robot.control_input import MappingStore
        return MappingStore(self.folder).load(GUID)

    def test_learn_a_lamp_button_then_list_and_remove(self):
        code, lines = self.learn('лампа', [('button', 8, True), ('button', 8, False)])
        text = '\n'.join(lines)
        self.assertEqual(code, 0, text)
        self.assertIn('лампа: button 8, кнопка: кожне натискання вмикає / вимикає (toggle). Так?', text)
        m = self.saved()
        self.assertEqual((m.aux['лампа'].source.index, m.aux_kind('лампа')), (8, 'toggle'))
        self.assertIn('pixi run robot_aux <робот> add лампа', text)                 # the next step
        code, lines = self.run_probe('--aux-list')
        self.assertEqual(code, 0)
        self.assertTrue(any(line.split()[:3] == ['лампа', 'toggle', 'B8'] for line in lines), lines)
        code, lines = self.run_probe('--aux-remove', 'лампа', answers=['так'])
        self.assertEqual(code, 0, lines)
        self.assertIsNone(self.saved().aux_kind('лампа'))
        code, lines = self.run_probe('--aux-remove', 'лампа')
        self.assertEqual(code, 1, lines)

    def test_levels_and_slider(self):
        code, lines = self.learn('режим_світла', [(6, -1.0), (6, 0.0), (6, 1.0)], '--kind', 'levels')
        self.assertEqual(code, 0, '\n'.join(lines))
        code, lines = self.learn('прожектор', [(0, -1.0 + i * 0.1) for i in range(21)], '--kind', 'analog',
                                 step_s=0.04)
        self.assertEqual(code, 0, '\n'.join(lines))
        m = self.saved()
        self.assertEqual((m.aux_kind('режим_світла'), m.aux_levels['режим_світла'].source.positions), ('levels', 3))
        self.assertEqual((m.aux_kind('прожектор'), m.aux_analog['прожектор'].source.index), ('analog', 0))

    def test_a_main_control_needs_yes(self):
        from robot.control_input import DeviceMapping, MappingStore
        from tests.test_control_input import mapping
        base = mapping().to_dict()
        base['arm'] = {'source': {'kind': 'button', 'index': 3}, 'on': [1], 'label': 'SF'}
        MappingStore(self.folder).save(DeviceMapping.from_dict(base))
        steps = [('button', 3, True), ('button', 3, False)]
        code, lines = self.learn('лампа', steps, answers=['т', 'ні'])
        text = '\n'.join(lines)
        self.assertEqual(code, 1, text)
        self.assertIn('вже призначено: ОЗБРОЄННЯ (arm)', text)
        self.assertIsNone(self.saved().aux_kind('лампа'))
        self.assertEqual(self.saved().arm.source.index, 3)
        code, lines = self.learn('лампа', steps, answers=['т', 'так'])
        self.assertEqual(code, 0, '\n'.join(lines))
        m = self.saved()
        self.assertEqual((m.aux['лампа'].source.index, m.arm), (3, None))
        self.assertIn('ОЗБРОЄННЯ тепер без контролу', '\n'.join(lines))

    def test_bad_names_and_kinds(self):
        for argv in (['--learn-aux', 'з пробілом'], ['--learn-aux', 'camera_swap'], ['--learn-aux', 'x' * 25],
                     ['--learn-aux', 'лампа', '--kind', 'pulse'], ['--kind', 'hold'], ['--aux-remove', '']):
            with self.subTest(argv):
                self.assertEqual(self.run_probe(*argv)[0], 6)

    def test_live_view_shows_function_states(self):
        from robot.control_input import DeviceMapping, MappingStore
        from tests.test_aux_model import aux_mapping
        MappingStore(self.folder).save(DeviceMapping.from_dict(aux_mapping().to_dict()))
        self.fake.set_axis(GUID, 0, 0.2)
        self.fake.set_axis(GUID, 5, 0.0)
        code, lines = self.run_probe('--seconds', '0.6')
        mapped = [line for line in lines if 'THR' in line]
        self.assertTrue(mapped, lines)
        self.assertIn('лампа off', mapped[-1])
        self.assertIn('режим_світла 2/3', mapped[-1])
        self.assertIn('прожектор 60 %', mapped[-1])


class ReviewFixTest(ProbeCase):
    """Review S8.2: a mapping that failed to load is never replaced; levels need the middle; built-ins are --learn's;
    --device of a radio not plugged in narrows --aux-list / --aux-remove to its file."""
    play_on, learn = ProbeAuxTest.play_on, ProbeAuxTest.learn

    def test_unreadable_file_is_not_replaced(self):
        import os
        from robot.control_input import MappingStore
        path = MappingStore(self.folder).path(GUID)
        with open(path, 'w', encoding='utf-8') as f:
            f.write('{"guid": "x", "throttle": {"source": {"kind": "nope"}}}')
        code, lines = self.learn('лампа', [('button', 8, True), ('button', 8, False)])
        self.assertEqual(code, 1, lines)
        self.assertTrue(any('не прочитано' in line and 'нічого не змінено' in line for line in lines), lines)
        with open(path, encoding='utf-8') as f:
            self.assertIn('"nope"', f.read())
        self.assertTrue(os.path.exists(path))

    def test_levels_without_the_middle_refused(self):
        from robot.control_input import Source
        from robot.joystick_learn import Pick, learn_aux
        held = [v for v in (-1.0, 1.0) for _ in range(5)]
        with self.assertRaisesRegex(ValueError, 'середнє положення не втримано'):
            learn_aux(Pick(Source('axis', 6), 1.0, held), 'levels', _axis_state(6, -1.0), _axis_state(6, 1.0))

    def test_builtins_and_device_filter(self):
        from robot.control_input import DeviceMapping, MappingStore
        from tests.test_aux_model import aux_mapping
        store = MappingStore(self.folder)
        store.save(DeviceMapping.from_dict(aux_mapping().to_dict()))
        other = aux_mapping().to_dict()
        other.update(guid='0300aaaa', name='Other radio')
        store.save(DeviceMapping.from_dict(other))
        self.assertEqual(self.run_probe('--aux-remove', 'reverse')[0], 6)
        self.assertEqual(self.run_probe('--aux-remove', 'camera_swap')[0], 6)
        code, lines = self.run_probe('--aux-list')
        self.assertFalse(any(line.split()[:1] == ['camera_swap'] for line in lines), lines)
        self.fake.unplug(GUID)
        code, lines = self.run_probe('--aux-remove', 'лампа', '--device', 'Other', answers=['так'])
        self.assertEqual(code, 0, lines)
        self.assertIsNone(store.load('0300aaaa').aux_kind('лампа'))
        self.assertEqual(store.load(GUID).aux_kind('лампа'), 'toggle')       # the other radio untouched
