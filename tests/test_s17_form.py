"""S17 E: the form of a robot profile (ui.robot_pages.ConnectionDialog) and its «Перевірити підключення»."""
import dataclasses
import os
import threading
import time

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from tools.sim.robot_net import Net  # noqa: E402
from ui.robot_pages import ConnectionDialog  # noqa: E402

TYPES = ['Auto', 'UDP client', 'UDP listen', 'TCP client', 'TCP listen', 'COM-порт']


class FormCase(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def form(self, profile=None, **options):
        dialog = ConnectionDialog(None, profile, **options)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.done, 0)
        dialog.show()
        return dialog

    def saved(self, *args, **values):
        store = ProfileStore()
        profile = store.add(RobotProfile(*args, **values), overwrite=True)
        self.addCleanup(lambda: profile.name in store.names() and store.remove(profile.name))
        return profile

    def wait(self, condition, seconds):
        end = time.perf_counter() + seconds
        while not condition() and time.perf_counter() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        return condition()


class FieldsTest(FormCase):
    def test_only_the_fields_of_the_plan(self):
        dialog = self.form()
        self.assertEqual([dialog.kind.itemText(i) for i in range(dialog.kind.count())], TYPES)
        self.assertEqual((dialog.kind.currentText(), dialog.port.value()), ('Auto', 14550))
        labels = [label.text() for label in dialog.findChildren(QLabel) if label.isVisibleTo(dialog)]
        for text in ('Назва профілю', 'Тип підключення', 'IP робота', 'Порт', 'Примітка'):
            self.assertIn(text, labels)
        for text in labels:
            for old in ('sysid', 'на цьому ПК', 'Порт адреси', 'Ідентифікатор'):
                self.assertNotIn(old, text)
        self.assertFalse(dialog.device.isVisible() or dialog.baud.isVisible())
        dialog.kind.setCurrentText('COM-порт')
        self.assertTrue(dialog.device.isVisible() and dialog.baud.isVisible())
        self.assertFalse(dialog.host.isVisible() or dialog.port.isVisible())

    def test_the_address_is_required_where_we_call_the_robot(self):
        dialog = self.form()
        self.assertFalse(dialog.save.isEnabled())
        dialog.name.setText('bench')
        for kind, needed in zip(TYPES, (True, True, False, True, False, None)):
            if needed is None:
                continue
            dialog.kind.setCurrentText(kind)
            dialog.host.setText('')
            self.assertEqual(dialog.save.isEnabled(), not needed, kind)
            self.assertEqual(dialog.check.isEnabled(), not needed, kind)
            dialog.host.setText('100.64.0.12')
            self.assertTrue(dialog.save.isEnabled() and dialog.check.isEnabled(), kind)
        for wrong in ('100.64.0.12 5', '100.64.0.12:14550', 'http://robot'):
            dialog.host.setText(wrong)
            self.assertFalse(dialog.save.isEnabled(), wrong)
            self.assertIn('без порту', dialog.save.toolTip())

    def test_the_words_for_the_console_tool(self):
        dialog = self.form()
        dialog.port.setValue(5760)
        for kind, host, words in (('Auto', 'rover', 'auto rover 5760'), ('UDP client', 'rover', 'udp_client rover 5760'),
                                  ('UDP listen', '', 'udp_listen 5760'), ('UDP listen', 'rover', 'udp_listen rover 5760'),
                                  ('TCP client', 'rover', 'tcp_client rover 5760'), ('TCP listen', '', 'tcp_listen 5760')):
            dialog.kind.setCurrentText(kind)
            dialog.host.setText(host)
            self.assertEqual(' '.join(dialog.words()), words)
        dialog.kind.setCurrentText('COM-порт')
        dialog.device.setText('COM5')
        self.assertEqual(dialog.words(), ['serial', 'COM5', '57600'])

    def test_the_tooltip_says_whose_port_it_is(self):
        dialog = self.form()
        seen = {}
        for kind in TYPES[:-1]:
            dialog.kind.setCurrentText(kind)
            seen[kind] = dialog.port.toolTip()
            self.assertIn('1..65535', seen[kind])
        self.assertEqual(len(set(seen.values())), 5)
        self.assertIn('Порт робота', seen['TCP client'])
        self.assertIn('на цьому ПК', seen['TCP listen'])
        self.assertIn('на цьому ПК', seen['UDP listen'])

    def test_an_old_profile_with_two_ports(self):
        self.saved('old2', 'udp', 'base', 15002, local_port=15001)
        dialog = self.form(ProfileStore().get('old2'))
        self.assertFalse(dialog.old_port.isVisible())                 # the eye is closed
        dialog.eye.setChecked(True)
        self.assertEqual(dialog.old_port.text(), 'Порт на цьому ПК: 15001 (зі старого профілю)')
        self.assertTrue(dialog.old_port.isVisible())
        dialog.port.setValue(15003)
        self.assertFalse(dialog.old_port.isVisible())
        dialog.port.setValue(15002)
        self.assertTrue(dialog.old_port.isVisible())
        dialog.notes.setText('x')
        dialog.save.click()
        self.assertEqual((dialog.profile.local_port, dialog.profile.port), (15001, 15002))

    def test_the_eye_hides_the_connection_but_not_the_buttons(self):
        self.saved('eye1', 'auto', '100.64.0.12', 14550)
        dialog = self.form(ProfileStore().get('eye1'))
        for on in (False, True, False):
            dialog.eye.setChecked(on)
            self.assertEqual((dialog.host.isVisible(), dialog.port.isVisible(), dialog.kind.isEnabled()), (on, on, on))
            self.assertTrue(dialog.check.isVisible() and dialog.check.isEnabled())

    def test_a_twin_is_a_warning_only(self):
        self.saved('one', 'auto', '100.64.0.12', 14550)
        dialog = self.form()
        dialog.name.setText('two')
        dialog.host.setText('100.64.0.12')
        self.assertIn('«one»', dialog.warning.text())
        self.assertTrue(dialog.warning.isVisible() and dialog.save.isEnabled())
        dialog.port.setValue(14551)
        self.assertFalse(dialog.warning.isVisible())
        self.assertFalse(self.form(ProfileStore().get('one')).warning.isVisible())          # not of itself

    def test_editing_keeps_what_is_not_in_the_form(self):
        old = self.saved('keep', 'auto', 'base', 14550, sysid=4, control=(('rate', '30'),), macros=({'name': 'a', 'steps': []},),
                         method='udp_client')
        dialog = self.form(ProfileStore().get('keep'))
        dialog.notes.setText('new note')
        dialog.save.click()
        self.assertEqual(dialog.profile, dataclasses.replace(old, notes='new note'))
        dialog = self.form(ProfileStore().get('keep'))
        dialog.host.setText('other')
        dialog.save.click()
        got = dialog.profile
        self.assertEqual((got.host, got.sysid, got.method, got.control, got.macros), ('other', 0, '', old.control, old.macros))


class CheckTest(FormCase):
    def setUp(self):
        super().setUp()
        self.net = self.enterContext(Net(seed=5))

    def nobody(self):
        return self.net.address(), self.net.port

    def check(self, dialog, seconds=12):
        dialog.check.click()
        self.assertTrue(self.wait(lambda: not dialog.checking, seconds), dialog.result_text.text())
        return dialog.result_text.text()

    def fill(self, kind, address):
        dialog = self.form()
        dialog.name.setText('bench')
        dialog.kind.setCurrentText(kind)
        dialog.host.setText(address[0])
        dialog.port.setValue(address[1])
        return dialog

    def test_found_by_auto(self):
        robot = self.net.robot('tcp_server')
        dialog = self.fill('Auto', robot.typed)
        text = self.check(dialog)
        self.assertIn('Робот відповідає', text)
        self.assertIn('Auto · знайдено: TCP client', text)
        self.assertIn('Generic (ground rover), №1', text)
        # nothing but the questions of the search: no stick, no ARM, no parameter
        self.assertLessEqual(set(robot.received()), {'HEARTBEAT', 'TIMESYNC'})
        dialog.save.click()
        self.assertEqual(dialog.profile.method, 'tcp_client')

    def test_found_with_the_eye_closed_and_hidden_in_the_text(self):
        robot = self.net.robot('udp_wait')
        self.saved('chk', 'auto', *robot.typed)
        dialog = self.form(ProfileStore().get('chk'))
        text = self.check(dialog)
        self.assertIn('Auto · знайдено: UDP client', text)
        self.assertNotIn(robot.typed[0], text)

    def test_nobody_there(self):
        dialog = self.fill('TCP client', self.nobody())
        text = self.check(dialog)
        self.assertIn('Робота не знайдено', text)
        self.assertIn('порт {} закритий'.format(self.net.port), text)
        self.assertTrue(dialog.save.isEnabled())
        dialog.port.setValue(5760)                                   # another value: the answer is about the old one
        self.assertEqual(dialog.result_text.text(), '')

    def test_several_behind_the_address(self):
        robot = self.net.robot('two_sysids')
        text = self.check(self.fill('UDP client', robot.typed))
        self.assertIn('кілька роботів', text)
        for one in (robot, robot.twin):
            self.assertIn('№{}'.format(one.args.sysid), text)
        self.assertIn('Показати роботів', text)
        self.assertIn('однаковим номером', self.check(self.fill('UDP client', self.net.robot('twins').typed)))

    def test_it_stops_at_once(self):
        def threads():
            return [t for t in threading.enumerate() if t.name == 'robot-check']
        dialog = self.fill('Auto', self.nobody())
        dialog.check.click()
        self.assertTrue(self.wait(lambda: threads(), 2))
        self.assertIn('Зупинити', dialog.check.text())
        self.assertFalse(dialog.kind.isEnabled() and dialog.host.isEnabled() and dialog.port.isEnabled())
        started = time.perf_counter()
        dialog.check.click()
        self.assertTrue(self.wait(lambda: not dialog.checking, 1), 'not stopped')
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertIn('зупинено', dialog.result_text.text())
        dialog.check.click()
        self.wait(lambda: threads(), 2)
        dialog.reject()                                              # closing the form ends it, too
        self.assertTrue(self.wait(lambda: not threads(), 0.6))

    def test_not_while_a_robot_is_connected(self):
        connected = [True]
        dialog = self.form(connected=lambda: connected[0])
        dialog.host.setText('100.64.0.12')
        self.assertFalse(dialog.check.isEnabled())
        self.assertIn('Відключити робота', dialog.check.toolTip())
        connected[0] = False
        self.assertTrue(self.wait(dialog.check.isEnabled, 2))
