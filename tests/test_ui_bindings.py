"""S10 U6: the action catalog, bindings to keys / remote buttons (press, hold, long, double), conflicts, macros, and
the remote's reverse / smoothing set from the window."""
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLineEdit  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from robot.teleop_process import joy_pressed, joy_used  # noqa: E402
from tests.test_control_input import Rig, reverse_mapping  # noqa: E402
from tests.test_ui_robot import STATUS, FakeClient  # noqa: E402
from ui import bindings as b  # noqa: E402
from ui.action_bindings import ActionBindings  # noqa: E402
from ui.action_catalog import FIXED  # noqa: E402
from ui.actions import STOP_BUTTON  # noqa: E402
from ui import robot_view as view  # noqa: E402


class CheckTests(WatchdogTestCase):
    def test_fixed_controls_refused_others_warned(self):
        none = []
        self.assertIn('СТОП', b.check(b.Binding('key:Space', 'press', 'video.hud'), none)[0])
        self.assertIn('ARM', b.check(b.Binding('joy:B5', 'press', 'video.hud'), none, {'B5': 'arm'})[0])
        self.assertIsNotNone(b.check(b.Binding('joy:A1', 'press', 'video.hud'), none, {'A1': 'throttle'})[0])
        problem, warnings = b.check(b.Binding('key:G', 'press', 'video.hud'), none, window_keys={'key:G': 'Готовність'})
        self.assertIsNone(problem)
        self.assertEqual(warnings, ['Клавіша G уже робить «Готовність» у вікні'])
        problem, warnings = b.check(b.Binding('joy:B3', 'press', 'video.hud'), none, {'B3': 'camera_swap'},
                                    aux_controls={'B3': 'лампа'})
        self.assertIsNone(problem)
        self.assertEqual(len(warnings), 2)
        bound = [b.Binding('key:F2', 'press', 'detector.toggle')]
        self.assertIn('уже прив’язано', b.check(b.Binding('key:F2', 'press', 'video.hud'), bound)[0])
        self.assertEqual(b.check(b.Binding('key:F2', 'long', 'video.hud'), bound)[1],
                         ['Клавіша F2 уже має натискання → «detector.toggle»'])

    def test_the_catalog_never_drives_or_arms(self):
        ids = [entry[0] for entry in FIXED]
        for forbidden in ('throttle', 'steering', 'arm', 'param'):
            self.assertFalse([i for i in ids if forbidden in i.split('.')[-1]], forbidden)
        for needed in ('detector.toggle', 'video.swap', 'record.ride', 'record.screenshot', 'robot.stop',
                       'robot.reverse', 'robot.smoothing:1', 'detector.mute', 'script.python'):
            self.assertIn(needed, ids)


class TrackerTests(WatchdogTestCase):
    def test_press_hold_long_double(self):
        t = b.PressTracker(long_s=0.8, double_s=0.4)
        self.assertEqual(t.feed('key:F2', True, 0.0), [('press', 'key:F2'), ('hold', 'key:F2')])
        self.assertEqual(t.feed('key:F2', True, 0.1), [])                 # auto-repeat
        self.assertEqual(t.tick(0.5), [])
        self.assertEqual(t.tick(0.85), [('long', 'key:F2')])
        self.assertEqual(t.tick(1.5), [])                                 # once per hold
        self.assertEqual(t.feed('key:F2', False, 1.6), [('release', 'key:F2')])
        t.feed('key:F3', True, 2.0)
        t.feed('key:F3', False, 2.1)
        self.assertIn(('double', 'key:F3'), t.feed('key:F3', True, 2.3))
        t.feed('key:F3', False, 2.35)
        self.assertNotIn(('double', 'key:F3'), t.feed('key:F3', True, 2.5))   # a third press starts over
        self.assertEqual(t.release_all(3.0), [('release', 'key:F3')])


class StoreTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_round_trip_bad_entries_and_missing_file(self):
        store = b.BindingStore(self.folder)
        self.assertEqual(store.load(), [])
        bindings = [b.Binding('key:Ctrl+F2', 'double', 'detector.toggle'), b.Binding('joy:B3', 'hold', 'aux:лампа:on')]
        store.save(bindings)
        self.assertEqual(store.load(), bindings)
        with open(store.path, 'w', encoding='utf-8') as f:
            f.write('{"bindings": [{"control": "key:F2", "kind": "press", "action": "video.hud"}, '
                    '{"control": "mouse", "kind": "press", "action": "x"}]}')
        with self.assertLogs('ui.bindings', 'WARNING'):
            self.assertEqual(store.load(), [b.Binding('key:F2', 'press', 'video.hud')])
        self.assertIn('пропущено', store.warning)

    def test_macros(self):
        with self.assertRaisesRegex(ValueError, 'інший макрос'):
            b.Macro('m', (('macro:x', 0.0),)).validate()
        with self.assertRaisesRegex(ValueError, 'пауза'):
            b.Macro('m', (('video.hud', 61.0),)).validate()
        with self.assertLogs('ui.bindings', 'WARNING'):
            macros = b.macros_from_json([{'name': 'ok', 'steps': [['video.hud', 1]]}, {'steps': []}])
        self.assertEqual(macros, (b.Macro('ok', (('video.hud', 1.0),)),))
        profile = RobotProfile('m1', 'tcp_client', '127.0.0.1', 5760, macros=(macros[0].to_json(),))
        self.assertEqual(RobotProfile.from_json('m1', profile.to_json()).macros, profile.macros)
        self.assertNotIn('macros', RobotProfile('m2', 'tcp_client', '127.0.0.1', 5760).to_json())


class RemoteFromWindowTests(WatchdogTestCase):
    """The window's reverse / smoothing go through the same rules as the remote's switch (S4.6.4)."""

    def armed(self, mapping_=None):
        rig = Rig(self, mapping_ or reverse_mapping())
        rig.connect()
        rig.push(arm=1.0)
        rig.mapper.take_requests()
        return rig

    def test_screen_reverse_waits_for_centred_sticks_and_ends_when_the_switch_moves(self):
        rig = self.armed()
        rig.push(thr=0.5)
        rig.mapper.screen_reverse(True, 'Клавіша F5')
        c = rig.push(thr=0.5)
        self.assertEqual((c.reverse, c.reverse_pending), (False, True))
        c = rig.push(thr=0.0)
        self.assertTrue(c.reverse)
        c = rig.push()
        self.assertTrue(c.reverse)                                # the switch did not move: the choice holds
        c = rig.push(rev=1.0)                                     # SB down = reverse: the remote's own now
        c = rig.push(rev=0.0)
        self.assertFalse(c.reverse)
        notes = [r.note for r in rig.mapper.take_requests()]
        self.assertIn('реверс: увімкнути (з вікна)', notes)

    def test_a_toggle_press_inverts_the_screen_choice_and_none_changes_nothing(self):
        from tests.test_control_input import SD
        rig = self.armed(reverse_mapping(button=True))
        rig.mapper.screen_reverse(True, 'Клавіша F5')
        self.assertTrue(rig.push().reverse)
        rig.buttons[SD] = True                                    # the remote's reverse button: a press
        self.assertFalse(rig.push().reverse)                      # off, not left on (review)
        rig.buttons[SD] = False
        self.assertFalse(rig.push().reverse)

    def test_screen_smoothing_level(self):
        rig = self.armed(reverse_mapping())
        self.assertTrue(rig.mapper.screen_smoothing(2, 'Клавіша F6'))
        self.assertEqual(rig.push().smoothing_level, 2)
        with self.assertRaises(ValueError):
            rig.mapper.screen_smoothing(5, 'x')


class JoyEventTests(WatchdogTestCase):
    def test_pressed_controls_and_used_ones(self):
        from robot.joystick import JoystickState
        self.assertEqual(joy_pressed(JoystickState((0.0,), (False, True), (1 | 2,), 0.0)),
                         {'B1', 'H0 up', 'H0 right'})
        from tests.test_control_input import mapping
        used = joy_used(mapping())
        self.assertEqual(used['A4'], 'arm')
        self.assertEqual(used['B7'], 'camera_swap')
        self.assertEqual(joy_used(None), {})


class WindowBindingTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        ProfileStore().add(RobotProfile('rob6', 'tcp_client', '127.0.0.1', 5760), overwrite=True)
        self.addCleanup(lambda: 'rob6' in ProfileStore().names() and ProfileStore().remove('rob6'))
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.clients = []
        for item in (patch.object(app.QMessageBox, 'warning'),
                     patch.object(MainWindow, '_ensure_stopped', return_value=True),
                     patch.object(b, 'default_robot_settings_dir', return_value=self.folder)):
            item.start()
            self.addCleanup(item.stop)
        self.window = MainWindow(None, None)
        self.window.robot_ui.controller._factory = lambda argv: self.clients.append(FakeClient(argv)) or \
            self.clients[-1]
        self.window.show()
        self.addCleanup(self.close)
        self.bindings = self.window.action_bindings
        self.bindings.catalog.screenshot_dir = Path(self.folder)

    def close(self):
        self.window.close()
        QApplication.processEvents()

    def open(self, profile='rob6'):
        window = self.window
        window._fill_start_choices()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window._confirm_selection()
        window._ip_profile_chosen(profile)
        QApplication.processEvents()
        return window.ip_page

    def journal_text(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def test_bindings_are_stored_for_this_pc(self):
        self.bindings.add(b.Binding('key:F2', 'press', 'video.hud'))
        self.assertEqual(b.BindingStore(self.folder).load(), [b.Binding('key:F2', 'press', 'video.hud')])
        with self.assertRaisesRegex(ValueError, 'СТОП'):
            self.bindings.add(b.Binding('key:Space', 'press', 'video.hud'))

    def test_a_key_runs_its_action_and_journals_it_only_in_the_ip_window(self):
        self.bindings.add(b.Binding('key:F2', 'press', 'video.hud'))
        visible = self.window.robot_ui.hud_settings['visible']
        with patch.object(ActionBindings, 'active', return_value=False):
            QTest.keyClick(self.window, Qt.Key.Key_F2)                      # the start window: nothing
        self.assertEqual(self.window.robot_ui.hud_settings['visible'], visible)
        self.assertNotEqual(self.window.page_stack.currentWidget(), self.window.ip_page)
        self.assertFalse(self.bindings.active())
        self.open()
        with patch.object(ActionBindings, 'active', return_value=True):
            QTest.keyClick(self.window, Qt.Key.Key_F2)
            self.assertEqual(self.window.robot_ui.hud_settings['visible'], not visible)
            self.assertIn('Клавіша F2 → HUD', self.journal_text())
            field = QLineEdit(self.window.ip_page)
            field.show()
            field.setFocus()
            QTest.keyClick(field, Qt.Key.Key_F2)                            # typing: not an action
            self.assertEqual(self.window.robot_ui.hud_settings['visible'], not visible)

    def test_user_g_binding_precedes_readiness(self):
        page = self.open()
        binding = b.Binding('key:G', 'press', 'video.hud')
        self.assertIn('Готовність', ' '.join(self.bindings.check(binding)[1]))
        self.bindings.add(binding)
        visible = self.window.robot_ui.hud_settings['visible']
        with patch.object(ActionBindings, 'active', return_value=True):
            QTest.keyClick(self.window, Qt.Key.Key_G)
        self.assertEqual(self.window.robot_ui.hud_settings['visible'], not visible)
        self.assertTrue(page.readiness_panel.isHidden())

    def test_closing_without_capture_never_disconnects_an_absent_slot(self):
        import warnings
        from ui.action_bindings import BindingDialog
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter('always')
            dialog = BindingDialog(self.bindings)
            dialog.reject()
            dialog.capture.click()
            dialog.capture.click()
            dialog.reject()
        self.assertFalse([w for w in recorded if 'disconnect' in str(w.message)])

    def test_space_still_stops_while_a_binding_waits_for_a_key(self):
        self.open()
        self.bindings.capturing = True
        self.addCleanup(setattr, self.bindings, 'capturing', False)
        before = self.window.actions.stop_count
        self.window.activateWindow()
        QTest.keyClick(self.window.ip_page, Qt.Key.Key_Space)
        self.assertEqual(self.window.actions.stop_count, before + 1)

    def test_a_hold_ends_when_released_elsewhere_or_the_robot_is_gone(self):
        page = self.open()
        page.connect_robot_button.click()
        client = self.clients[0]
        client.events.append(dict(STATUS, aux_rows=[{'name': 'лампа', 'output': 'rc 9', 'control': 'SC',
                                                     'kind': 'toggle', 'state': 'off', 'verified': True,
                                                     'result': None, 'link_loss': 'вимкнеться', 'stop_off': True}]))
        self.window.robot_ui.controller.poll()
        self.bindings.add(b.Binding('key:F2', 'hold', 'aux:лампа:on'))
        self.bindings.add(b.Binding('joy:B3', 'hold', 'aux:лампа:on'))
        with patch.object(ActionBindings, 'active', return_value=True):
            QTest.keyPress(self.window, Qt.Key.Key_F2)
        with patch.object(ActionBindings, 'active', return_value=False):     # Alt+Tab, then released
            QTest.keyRelease(self.window, Qt.Key.Key_F2)
        client.events.append({'ev': 'joy', 'control': 'B3', 'down': True})
        self.window.robot_ui.controller.poll()
        self.window.robot_ui.controller.status.emit(None)                   # the robot process is gone
        shares = [s['share'] for s in client.sent if s['cmd'] == 'aux']
        self.assertEqual(shares, [1.0, 0.0, 1.0])            # nothing to send to a process that is gone ...
        self.assertFalse(self.bindings.tracker.held_controls())   # ... but the hold is over: B3 presses again

    def test_a_remote_button_holds_a_function_while_pressed(self):
        page = self.open()
        page.connect_robot_button.click()
        client = self.clients[0]
        client.events.append(dict(STATUS, aux_rows=[{'name': 'лампа', 'output': 'rc 9', 'control': 'SC', 'kind': 'toggle',
                                                       'state': 'off', 'verified': True, 'result': None,
                                                       'link_loss': 'вимкнеться', 'stop_off': True}],
                                  joy_used={'A4': 'arm', 'B6': 'лампа'}))
        self.window.robot_ui.controller.poll()
        self.bindings.add(b.Binding('joy:B3', 'hold', 'aux:лампа:on'))
        with self.assertRaisesRegex(ValueError, 'ARM'):
            self.bindings.add(b.Binding('joy:A4', 'press', 'video.hud'))
        self.assertEqual(self.bindings.check(b.Binding('joy:B6', 'press', 'video.hud'))[1],
                         ['Пульт B6 уже має функцію пульта «лампа»'])
        client.events += [{'ev': 'joy', 'control': 'B3', 'down': True}]
        self.window.robot_ui.controller.poll()
        client.events += [{'ev': 'joy', 'control': 'B3', 'down': False}]
        self.window.robot_ui.controller.poll()
        aux = [(s['name'], s['share']) for s in client.sent if s['cmd'] == 'aux']
        self.assertEqual(aux, [('лампа', 1.0), ('лампа', 0.0)])
        self.assertIn('Пульт B3 → лампа увімк', self.journal_text())

    def test_robot_actions_need_the_robot_and_reach_the_process(self):
        page = self.open()
        catalog = self.bindings.catalog
        self.assertIsNone(catalog.run('robot.reverse', 'Клавіша F5'))
        self.assertIn('робот не підключений', self.journal_text())
        page.connect_robot_button.click()
        catalog.run('robot.reverse', 'Клавіша F5')
        catalog.run('robot.smoothing:2', 'Клавіша F6')
        self.assertEqual([(s['cmd'], s.get('on', s.get('level'))) for s in self.clients[0].sent],
                         [('reverse', True), ('smoothing', 2)])
        self.assertIsNone(catalog.run('record.video', 'Клавіша F7'))
        self.assertIn('запис відео вимкнено (Налаштування → Вивід)', self.journal_text())   # U7: off by default

    def test_macro_runs_its_steps_and_stop_cancels_it(self):
        page = self.open()
        section = self.window.robot_pages.bindings_section
        macro = b.Macro('двічі HUD', (('video.hud', 0.0), ('video.hud', 5.0), ('video.hud', 0.0)))
        self.assertTrue(section.save_macros([macro]))
        self.assertEqual(section.macro_list.count(), 1)
        self.assertIn('macro:двічі HUD', [e[0] for e in self.bindings.catalog.entries()])
        visible = self.window.robot_ui.hud_settings['visible']
        self.bindings.catalog.run('macro:двічі HUD', 'Клавіша F8')
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            QApplication.processEvents()
        self.assertTrue(self.bindings.catalog.macro_running)           # waiting 5 s after the second step
        self.assertEqual(self.window.robot_ui.hud_settings['visible'], visible)   # two toggles
        self.window.actions.stop(*STOP_BUTTON)
        self.assertFalse(self.bindings.catalog.macro_running)
        self.assertIn('макрос «двічі HUD» зупинено', self.journal_text())
        self.assertEqual(ProfileStore().get('rob6').macros, (macro.to_json(),))
        self.assertIs(page.robot_pages.widget(5), self.window.robot_pages.pages[view.STEP_FUNCTIONS])

    def test_screenshot_action(self):
        self.open()
        self.bindings.catalog.run('record.screenshot', 'Клавіша F9')
        self.assertEqual(len([n for n in os.listdir(self.folder) if n.startswith('manual_')]), 1)
