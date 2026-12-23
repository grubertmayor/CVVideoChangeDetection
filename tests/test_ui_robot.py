"""S10 U4: the robot in Керування: top bar chips, HUD, the robot row, readiness side panel, questions as dialogs,
STOP to the robot process (a fake client here; tests/test_teleop_process.py runs the real process)."""
import os
import unittest
from unittest.mock import patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from ui import robot_view as view  # noqa: E402
from ui.main_window import TAB_ROBOT  # noqa: E402

STATUS = {'ev': 'status', 'link': 'CONNECTED', 'rtt_ms': 130, 'quality': 'good', 'flaps': 0, 'connected_ever': True,
          'since_start_s': 20.0, 'armed': False, 'armed_stale': False, 'mode': 'MANUAL', 'battery_v': 53.7,
          'battery_pct': 80, 'battery_level': 'ok', 'battery_warning': None, 'joystick': True,
          'joystick_name': 'TX12', 'throttle': 0.4, 'steering': -0.2, 'reverse': False, 'smoothing': 'середній',
          'unverified': None, 'sending': True, 'why': 'не озброєно: перемикач ARM (SF) → ARM',
          'motor_delay': 'p50 80 мс', 'aux': '', 'aux_rows': [], 'recording': None}


class ViewTests(unittest.TestCase):
    def test_link_chip_lost_flaps_and_never_connected(self):
        self.assertEqual(view.link_chip(dict(STATUS)), ("● Зв'язок: добрий · 130 мс", view.OK))
        self.assertEqual(view.link_chip(dict(STATUS, link='LOST')), ("● Зв'язок: ВТРАЧЕНО", view.BAD))
        self.assertEqual(view.link_chip(dict(STATUS, flaps=4)), ("● Зв'язок: нестаб. ×4 · 130 мс", view.WARN))
        self.assertEqual(view.link_chip(dict(STATUS, link='DEGRADED'))[1], view.WARN)
        waiting = dict(STATUS, link='WAITING_HEARTBEAT', connected_ever=False, since_start_s=3)
        self.assertEqual(view.link_chip(waiting)[1], view.WARN)
        self.assertFalse(view.needs_redetect(waiting))
        late = dict(waiting, since_start_s=10.5)
        self.assertEqual(view.link_chip(late), ("● Зв'язок: не підключено", view.BAD))
        self.assertTrue(view.needs_redetect(late))
        self.assertFalse(view.needs_redetect(dict(late, connected_ever=True)))

    def test_arm_battery_and_remote_chips(self):
        self.assertEqual(view.arm_chip(dict(STATUS, armed=True)), ('ARM ■ ОЗБРОЄНО · MANUAL', view.BAD))
        self.assertEqual(view.arm_chip(dict(STATUS)), ('ARM □ НЕ ОЗБРОЄНО · MANUAL', view.OK))
        self.assertEqual(view.battery_chip(dict(STATUS)), ('🔋 53,7 В 80 %', view.OK))
        self.assertEqual(view.battery_chip(dict(STATUS, battery_level='critical'))[1], view.BAD)
        self.assertEqual(view.remote_chip(dict(STATUS, joystick=False)), ('● Пульт: немає', view.BAD))

    def test_a_software_arm_is_an_arm_on_the_screen(self):
        # S10 U10 (found by the end-to-end test): RC override arms in software, the autopilot stays disarmed
        from robot.teleop_process import control_armed, why_not_moving
        software = dict(STATUS, armed=False, software_arm=True, neutral_until_arm=False, software_armed=True,
                        sending=True)
        self.assertEqual(view.arm_chip(software), ('ARM ■ ПРОГРАМНИЙ ARM · MANUAL', view.BAD))
        self.assertTrue(control_armed(software))
        self.assertEqual(why_not_moving(software, 'CONNECTED', True), '')
        connected = dict(software, software_armed=False)                    # connected, no ARM yet (not neutral)
        self.assertFalse(control_armed(connected))
        self.assertEqual(view.arm_chip(connected)[0], 'ARM □ НЕ ОЗБРОЄНО · MANUAL')
        waiting = dict(software, neutral_until_arm=True, software_armed=False)   # after a DISARM or СТОП
        self.assertEqual(view.arm_chip(waiting), ('ARM □ НЕ ОЗБРОЄНО · MANUAL', view.OK))
        self.assertFalse(control_armed(waiting))
        self.assertEqual(why_not_moving(waiting, 'CONNECTED', True), 'не озброєно: перемикач ARM (SF) → ARM')
        self.assertTrue(control_armed(dict(STATUS, armed=True)))

    def test_hud_says_reverse_unverified_and_why_it_does_not_move(self):
        lines = view.hud_lines(dict(STATUS, reverse=True, unverified='схема не перевірена'))
        text = '\n'.join(t for t, _k in lines)
        for expected in ('РЕВЕРС', '(не перевірено)', 'згладжування середній', 'стік → мотор: p50 80 мс',
                         'не їде: не озброєно', "Зв'язок: добрий · 130 мс"):
            self.assertIn(expected, text)
        self.assertEqual(view.hud_lines(None), [('робот не підключений', 'info')])

    def test_every_readiness_line_leads_to_a_step(self):
        from robot import readiness
        lines = readiness.readiness(readiness.Facts())
        for line in lines:
            self.assertIn(view.readiness_step(line.name), view.STEPS)
            self.assertIn(line.name, view.READINESS_STEP)


class FakeClient:
    def __init__(self, argv):
        self.argv = argv
        self.sent = []
        self.events = []
        self.running = False
        self.exit_code = None
        self.last_status = None

    def start(self):
        self.running = True
        return self

    def send(self, cmd, **fields):
        if not self.running:
            return False
        self.sent.append(dict(fields, cmd=cmd))
        return True

    def poll(self):
        events, self.events = self.events, []
        return events

    def stop(self):
        self.running = False


class RobotWindowTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        ProfileStore().add(RobotProfile('rob4', 'tcp_client', '127.0.0.1', 5760), overwrite=True)
        self.addCleanup(lambda: ProfileStore().remove('rob4'))
        self.clients = []
        for item in (patch.object(app.QMessageBox, 'warning'), patch.object(MainWindow, '_ensure_stopped',
                                                                            return_value=True)):
            item.start()
            self.addCleanup(item.stop)
        self.window = MainWindow(None, None)
        self.window.robot_ui.controller._factory = lambda argv: self.clients.append(FakeClient(argv)) or \
            self.clients[-1]
        self.window.show()
        self.addCleanup(self.close)

    def close(self):
        self.window.close()
        QApplication.processEvents()

    def open(self, profile='rob4'):
        window = self.window
        window._fill_start_choices()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window._confirm_selection()
        window._ip_profile_chosen(profile)
        QApplication.processEvents()
        return window.ip_page

    def connect(self):
        page = self.open()
        page.connect_robot_button.click()
        self.assertEqual(len(self.clients), 1)
        return page, self.clients[0]

    def push(self, *events):
        self.clients[-1].events.extend(events)
        self.window.robot_ui.controller.poll()
        QApplication.processEvents()

    def journal(self):
        return '\n'.join(e.line() for e in self.window.journal.entries())

    def test_connect_starts_the_process_with_the_profile_and_a_journal(self):
        page, client = self.connect()
        self.assertEqual(client.argv[:2], ['rob4', '--journal'])
        self.assertFalse(page.connect_robot_button.isEnabled())
        self.assertTrue(page.disconnect_robot_button.isEnabled())
        page.disconnect_robot_button.click()
        self.assertFalse(client.running)
        self.assertTrue(page.connect_robot_button.isEnabled())
        self.assertIn('Екран: відключити робота', self.journal())

    def test_no_robot_mode_has_nothing_to_connect(self):
        page = self.open('')
        self.assertFalse(page.connect_robot_button.isEnabled())

    def test_status_fills_the_top_bar_and_the_hud(self):
        page, _client = self.connect()
        self.push(dict(STATUS, armed=True, flaps=2))
        bar = page.top_bar
        self.assertEqual(bar.link_chip.text(), "● Зв'язок: нестаб. ×2 · 130 мс")
        self.assertEqual(bar.remote_chip.text(), '● Пульт: TX12')
        self.assertEqual(bar.arm_chip.text(), 'ARM ■ ОЗБРОЄНО · MANUAL')
        self.assertFalse(bar.battery_chip.isHidden())
        hud = self.window.robot_ui.hud
        self.assertIs(hud.status['armed'], True)
        self.assertIs(hud.parentWidget(), self.window.canvas)        # the detector camera is the main one
        self.assertFalse(hud.isHidden())

    def test_long_chips_fit_1280_and_readiness_keeps_the_full_text(self):
        from PySide6.QtWidgets import QLabel
        from ui.top_bar import TopBar, set_chip
        from ui.robot_panel import ReadinessPanel
        bar = TopBar()
        self.addCleanup(bar.close)
        bar.resize(1280, 64)
        labels = [label for label in bar.findChildren(QLabel) if label.property('chip')]
        self.assertEqual(len(labels), 9)
        long = 'Нестабільний зв’язок ' * 15
        for label in labels:
            set_chip(label, long, 'bad')
            label.show()
        bar.show()
        QApplication.processEvents()
        self.assertEqual(bar.width(), 1280)
        rects = [bar.start_button.geometry(), bar.stop_button.geometry()]
        for label in labels:
            self.assertGreater(label.width(), 20)
            self.assertTrue(bar.rect().contains(label.geometry()))
            self.assertFalse(any(rect.intersects(label.geometry()) for rect in rects))
            self.assertIn(long, label.toolTip())
            rects.append(label.geometry())
        panel = ReadinessPanel()
        self.addCleanup(panel.close)
        panel.resize(300, 360)
        panel.set_lines([('✗', 'зв’язок', long)] * 20)
        panel.show()
        QApplication.processEvents()
        self.assertLessEqual(panel.height(), 360)
        for line in panel.buttons:
            self.assertIn(long, line.toolTip())
            self.assertLess(line.width(), 300)

    def test_a_chip_click_opens_its_robot_step(self):
        page, _client = self.connect()
        QTest.mouseClick(page.top_bar.remote_chip, Qt.MouseButton.LeftButton)
        self.assertEqual(page.tabs.currentIndex(), TAB_ROBOT)
        self.assertEqual(page.robot_steps.currentItem().data(Qt.ItemDataRole.UserRole), view.STEP_REMOTE)

    def test_stop_goes_to_the_robot_process_and_is_journaled_once(self):
        page, client = self.connect()
        page.top_bar.stop_button.click()
        self.assertEqual(client.sent[-1], {'cmd': 'stop', 'source': 'Екран: кнопка СТОП'})
        self.push({'ev': 'journal', 'level': 'ІНФО', 'source': 'operator', 'text': 'Екран: кнопка СТОП → СТОП',
                   'time': '12:00:00.000'})
        self.assertEqual(self.journal().count('кнопка СТОП → СТОП'), 1)
        QTest.keyClick(self.window, Qt.Key.Key_Space)
        self.assertEqual(client.sent[-1], {'cmd': 'stop', 'source': 'Клавіатура: Пробіл'})

    def test_readiness_opens_by_itself_and_a_line_leads_to_its_step(self):
        page, client = self.connect()
        panel = page.readiness_panel
        self.assertTrue(panel.isHidden())
        self.push({'ev': 'readiness', 'reason': 'connect',
                   'lines': [['✓', 'зв’язок', 'CONNECTED'], ['✗', 'обрив зв’язку', 'КРИТИЧНО']]})
        self.assertFalse(panel.isHidden())
        self.assertEqual(panel.verdict.text(), 'проблем 1, попереджень 0')
        panel.buttons[1].click()
        self.assertEqual(page.robot_steps.currentItem().data(Qt.ItemDataRole.UserRole), view.STEP_FAILSAFE)
        page.tabs.setCurrentIndex(0)
        self.assertTrue(self.window.roi_shortcut.isEnabled())
        self.assertEqual(self.window.roi_shortcut.key().toString(), 'R')
        QTest.keyClick(self.window, Qt.Key.Key_G)
        self.assertEqual(client.sent[-1], {'cmd': 'readiness'})

    def test_a_question_is_a_dialog_and_its_answer_goes_back(self):
        page, client = self.connect()
        question = {'ev': 'question', 'prompt': 'Керувати звідси?', 'lines': ['Цим роботом уже керує teleop'],
                    'label': 'Введіть «так»', 'yes_no': True, 'hold': True}
        self.push(question)
        dialog = self.window.robot_ui.dialog
        self.assertIsNotNone(dialog)
        self.assertFalse(dialog.isModal())
        self.assertFalse(dialog.isHidden())
        QTest.keyClick(dialog, Qt.Key.Key_Space)                 # STOP still works over the dialog
        self.assertEqual(client.sent[-1]['cmd'], 'stop')
        dialog.yes.click()
        self.assertEqual(client.sent[-1], {'cmd': 'answer', 'prompt': 'Керувати звідси?', 'text': 'так'})
        self.assertEqual(sum(1 for c in client.sent if c['cmd'] == 'answer'), 1)
        self.push(dict(question, prompt='Інше питання'), {'ev': 'question_closed', 'result': None})
        self.assertIsNone(self.window.robot_ui.dialog)
        self.assertEqual(sum(1 for c in client.sent if c['cmd'] == 'answer'), 1)   # closed by the robot: no answer

    def test_ride_record_and_functions_are_commands(self):
        page, client = self.connect()
        page.record_ride_button.click()
        self.assertEqual(client.sent[-1], {'cmd': 'record', 'on': True})
        row = {'name': 'лампа', 'output': 'rc 9: 1100 / 1900 мкс', 'control': 'SC', 'kind': 'toggle', 'state': 'off',
               'verified': True, 'result': None, 'link_loss': 'вимкнеться', 'stop_off': False}
        hidden = dict(row, name='сирена', output='не налаштовано на цьому роботі')
        self.push(dict(STATUS, aux_rows=[row, hidden], recording='logs/robot/x.csv'))
        self.assertEqual(list(page.functions_bar.controls), ['лампа'])
        page.functions_bar.controls['лампа'].click()
        self.assertEqual(client.sent[-1], {'cmd': 'aux', 'name': 'лампа', 'share': 1.0, 'source': 'Екран'})
        self.assertFalse(page.top_bar.record_chip.isHidden())

    def test_redetect_appears_after_ten_seconds_without_a_connection(self):
        page, _client = self.connect()
        self.push(dict(STATUS, link='WAITING_HEARTBEAT', connected_ever=False, since_start_s=4))
        self.assertTrue(page.redetect_button.isHidden())
        self.push(dict(STATUS, link='WAITING_HEARTBEAT', connected_ever=False, since_start_s=11))
        self.assertFalse(page.redetect_button.isHidden())
        page.redetect_button.click()
        self.assertEqual(page.robot_steps.currentItem().data(Qt.ItemDataRole.UserRole), view.STEP_PROFILE)

    def test_another_profile_is_refused_while_the_robot_is_connected(self):
        page, _client = self.connect()
        self.window._ip_profile_chosen('')
        self.assertEqual(self.window.ip_profile, 'rob4')
        self.assertIn('після «Відключити робота»', self.journal())

    def test_leaving_the_ip_window_disconnects_the_robot(self):
        _page, client = self.connect()
        self.window._show_selection_page()
        self.assertFalse(client.running)

    def test_the_process_exit_resets_the_row(self):
        page, client = self.connect()
        client.running = False
        client.exit_code = 2
        self.push({'ev': 'exit', 'code': 2, 'summary': ['Result: never connected']})
        self.assertTrue(page.connect_robot_button.isEnabled())
        self.assertIn('керування завершено (код 2)', self.journal())

    def test_hud_settings_are_kept(self):
        robot = self.window.robot_ui
        robot._hud_changed('size', 'large')
        robot._hud_changed('opacity', 0.8)
        robot._hud_changed('visible', False)
        self.addCleanup(lambda: [robot._hud_changed(k, v) for k, v in
                                 (('size', 'medium'), ('opacity', 0.6), ('visible', True))])
        again = MainWindow(None, None)
        self.addCleanup(again.close)
        self.assertEqual(again.robot_ui.hud_settings, {'visible': False, 'size': 'large', 'opacity': 0.8})


if __name__ == '__main__':
    unittest.main()
