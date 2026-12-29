"""S17 T1.7: the real window (offscreen) with the real robot process and scripted sticks, among virtual robots with one
sysid. Every scene ends with the invariant: no robot but the chosen one received anything from us."""
import json
import os
import tempfile
import threading
import time
from unittest import mock

from tests import WatchdogTestCase
from tests.test_control_input import ARM, THR, mapping
from tests.test_ui_e2e_s10 import SF_DOWN, SF_UP, ScriptedRemote, wait

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from tools.sim.robot_net import PC, Net  # noqa: E402

UID = 'uid request'                     # the only thing the open list sends to a robot


class WindowCase(WatchdogTestCase):
    WATCHDOG_SECONDS = 240

    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        import app
        from robot.control_input import MappingStore
        from robot.settings import default_robot_settings_dir
        self.folder = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        path = os.path.join(self.folder, 'remote.json')
        self.enterContext(mock.patch.dict(os.environ, FRAMEGUARD_TEST_JOYSTICK_FILE=path, FRAMEGUARD_RUNS_DIR=self.folder,
                                          FRAMEGUARD_ROBOT_SETTINGS_DIR=self.folder, FRAMEGUARD_APP_DATA_DIR=self.folder))
        self.remote = ScriptedRemote(path)
        MappingStore(default_robot_settings_dir()).save(mapping())
        self.net = self.enterContext(Net(seed=21))
        self.others = self.net.others(4) + self.net.others(1, armed=True) + self.net.others(1, mode='wait')
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.close)
        self.window.resize(1280, 800)
        self.window.show()
        self.window.source_type_combo.setCurrentIndex(self.window.source_type_combo.findData('rtsp'))
        self.window._confirm_selection()
        self.ui = self.window.robot_ui

    def close(self):
        self.window.close()
        QApplication.processEvents()

    # -- the operator --------------------------------------------------------------------------------------------
    def save(self, name, robot_or_host, kind='auto'):
        """A saved profile whose own port is the one the other robots write to."""
        host = robot_or_host if isinstance(robot_or_host, str) else robot_or_host.typed[0]
        ProfileStore().add(RobotProfile(name, kind, host, self.net.port, local_port=self.net.port, bind_host=PC), overwrite=True)

    def choose(self, name):
        self.window._fill_start_choices()
        self.window._ip_profile_chosen(name)
        QApplication.processEvents()

    def connect(self):
        self.window.ip_page.connect_robot_button.click()

    def status(self):
        return self.ui.status or {}

    def journal(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def answer(self):
        """«Так» to the questions of the robot process, as the operator at the first ARM."""
        dialog = self.ui.dialog
        if dialog is not None and not dialog.isHidden():
            dialog.yes.click()

    def connected(self, seconds=20):
        self.assertTrue(wait(lambda: self.status().get('link') == 'CONNECTED' and self.status().get('joystick'), seconds),
                        '{}\n{}'.format(self.status(), self.journal()))

    def arm(self, robot):
        for _attempt in range(3):
            wait(lambda: self.answer(), 1.0)
            self.remote.axis(ARM, SF_UP)
            wait(lambda: False, 0.3)
            self.remote.axis(ARM, SF_DOWN)
            if wait(lambda: self.answer() or self.status().get('armed'), 6):
                break
        self.assertTrue(robot.armed, '{}\n{}'.format(self.status().get('why'), self.journal()))

    def drive(self, robot):
        """The throttle moves and the robot gets it; then the stick goes back."""
        self.remote.axis(THR, -0.6)
        before = len(robot.stick_x)
        self.assertTrue(wait(lambda: any(abs(x or 0) > 200 for x in robot.stick_x[before:]), 6),
                        '{}\n{}'.format(self.status().get('why'), self.journal()))
        self.remote.axis(THR, 0.0)
        self.assertTrue(wait(lambda: robot.stick_x[-1] == 0, 3), robot.stick_x[-5:])

    def disarm(self, robot):
        self.remote.axis(ARM, SF_UP)
        self.assertTrue(wait(lambda: not robot.armed and not self.status().get('armed'), 8), self.journal())

    def disconnect(self):
        self.window.ip_page.disconnect_robot_button.click()
        self.assertTrue(wait(lambda: self.ui.controller.client is None, 10))
        time.sleep(0.2)

    def pick(self, robot):
        """One click on its row."""
        table = self.ui.list.table
        address = robot if isinstance(robot, str) else robot.typed[0]
        rows = lambda: [table.item(i, 0).text() for i in range(table.rowCount())]        # noqa: E731
        self.assertTrue(wait(lambda: address in rows(), 5), rows())
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton,
                         pos=table.visualItemRect(table.item(rows().index(address), 0)).center())
        QApplication.processEvents()

    def check(self, *chosen, asked=0):
        """The invariant; asked: how many times a list was open (two board questions each, never to an armed robot)."""
        for robot in self.others:
            got = dict(robot.received)
            count = got.pop(UID, 0)
            self.assertEqual(got, {}, robot.ip)
            self.assertLessEqual(count, 0 if robot.armed or robot.mode == 'wait' else 2 * asked)
        self.net.check(list(chosen), allowed=(UID,) if asked else ())


class RideTest(WindowCase):
    def test_two_profiles_among_robots_with_the_same_number(self):
        from ui.connection_dialog import ConnectionDialog
        first = self.net.robot('udp_wait', args=('--prearm-seconds', 0))
        second = self.net.robot('tcp_server', args=('--prearm-seconds', 0))
        page = self.window.robot_pages.profile_page
        finished = []
        page.runner.finished.connect(finished.append)

        def fill(dialog):
            dialog.name.setText('one')
            dialog.host.setText(first.typed[0])
            dialog.port.setValue(self.net.port)
            dialog.save.click()
            return dialog.result()
        with mock.patch.object(ConnectionDialog, 'exec', fill):
            page.add()
        self.assertTrue(wait(lambda: finished, 30), page.runner.output.toPlainText())
        self.save('one', first)                                      # ... and its own port is the one everybody writes to
        self.save('two', second)
        self.choose('one')
        self.connect()
        self.connected()
        self.arm(first)
        self.drive(first)
        first.outage(5.0)
        self.assertTrue(wait(lambda: self.status().get('link') == 'LOST', 8), self.status())
        self.assertTrue(wait(lambda: self.status().get('link') == 'CONNECTED', 12), self.journal())
        self.assertTrue(first.armed)                                 # a loss never disarms it
        self.drive(first)
        self.disarm(first)
        self.disconnect()
        left = first.received()
        self.choose('two')
        self.connect()
        self.connected()
        self.arm(second)
        self.drive(second)
        self.disarm(second)
        self.disconnect()
        self.assertEqual(first.received(), left)                     # nothing after its profile was closed
        self.check(first, second)
        self.assertIn('Відповідає введена адреса (Auto → UDP client)', self.journal())
        self.assertIn('Відповідає введена адреса (Auto → TCP client)', self.journal())
        self.assertNotIn(first.typed[0], self.journal())


class LossyLinkTest(WindowCase):
    def test_a_new_profile_over_a_link_that_loses_most_packets(self):
        """It takes longer than the 6 s after which the window calls an address silent: the robot is heard, so the window waits."""
        robot = self.net.robot('udp_wait', args=('--prearm-seconds', 0, '--loss', 0.6, '--delay-ms', 300, '--jitter-ms', 30))
        self.save('lossy', robot)
        self.choose('lossy')
        started = time.perf_counter()
        self.connect()
        client, hints = self.ui.controller.client, []

        def looked():
            hint = self.status().get('hint_code')
            if hint and hint not in hints:
                hints.append(hint)
            return self.status().get('link') == 'CONNECTED' or self.ui.list is not None or self.ui.silent is not None
        self.assertTrue(wait(looked, 45), self.journal())
        self.assertEqual((self.ui.list, self.ui.silent), (None, None), hints)
        self.assertIs(self.ui.controller.client, client)
        self.assertGreater(time.perf_counter() - started, 6.0)
        self.assertEqual(hints, ['checking'], self.journal())
        self.assertIn('Робота чути, перевіряю', self.journal())
        self.assertTrue(wait(lambda: len(robot.stick_x) > 20, 10))
        self.disconnect()
        self.check(robot)


class ListTest(WindowCase):
    def test_a_silent_address_the_list_a_pick_and_a_ride(self):
        robot = self.net.robot('udp_push_follow', args=('--prearm-seconds', 0))
        self.save('fresh', self.net.address())
        self.choose('fresh')
        self.connect()
        self.assertTrue(wait(lambda: self.ui.list is not None, 15), self.journal())
        self.assertIsNone(self.ui.controller.client)
        self.pick(robot)
        self.connected()
        self.assertEqual(ProfileStore().get('fresh').host, robot.typed[0])
        self.arm(robot)
        self.drive(robot)
        self.disarm(robot)
        self.disconnect()
        self.check(robot, asked=1)

    def test_a_wrong_pick_is_put_right_in_the_form(self):
        from ui.connection_dialog import ConnectionDialog
        wrong = self.net.robot('udp_push_follow')
        right = self.net.robot('udp_push', args=('--prearm-seconds', 0))
        self.net.crowd.remove(self.others.pop())                     # it waits on our port number: 0.0.0.0 needs it alone
        file = os.path.join(self.folder, 'robot_profiles.json')      # a profile of the old program, without an address
        with open(file, 'w', encoding='utf-8') as handle:
            json.dump({'version': 1, 'profiles': {'old': {'transport': 'udp_listen', 'host': '0.0.0.0', 'port': self.net.port,
                                                          'sysid': 1, 'notes': 'старий'}}}, handle)
        self.choose('old')
        self.connect()
        self.assertIsNotNone(self.ui.list, self.journal())           # nobody is driven without the operator's pick
        self.pick(wrong)
        self.connected()
        wait(lambda: False, 0.5)
        self.disconnect()
        left = wrong.received()

        def edit(dialog):
            self.assertEqual(dialog.host.text(), wrong.typed[0])
            dialog.host.setText(right.typed[0])
            dialog.save.click()
            return dialog.result()
        with mock.patch.object(ConnectionDialog, 'exec', edit):
            self.window.robot_pages.profile_page.edit()
        self.assertEqual((ProfileStore().get('old').host, ProfileStore().get('old').notes), (right.typed[0], 'старий'))
        self.connect()
        self.connected()
        self.arm(right)
        self.drive(right)
        self.disarm(right)
        self.disconnect()
        self.assertEqual(wrong.received(), left)
        self.check(wrong, right, asked=1)


class ErrorTest(WindowCase):
    def test_a_robot_that_worked_before_comes_back(self):
        robot = self.net.robot('udp_wait')
        self.save('known', robot)
        self.choose('known')
        self.connect()
        self.connected()
        self.assertTrue(wait(lambda: ProfileStore().known.get(ProfileStore().get('known').ident) is not None, 8))
        self.disconnect()
        robot.outage(12.0)
        self.connect()
        self.assertTrue(wait(lambda: self.ui.silent is not None, 15), self.journal())
        self.assertIsNone(self.ui.list)
        self.assertIn('Робот мовчить', self.ui.silent.text.text())
        self.connected(20)
        self.assertTrue(wait(lambda: self.ui.silent is None, 3))
        self.disconnect()
        self.check(robot)

    def test_a_camera_behind_the_address(self):
        ip, _port = self.net.server()
        self.save('cam', ip, 'tcp_client')
        self.choose('cam')
        self.connect()
        self.assertTrue(wait(lambda: self.ui.silent is not None and 'не робот' in self.ui.silent.text.text(), 15),
                        self.journal())
        self.assertNotIn(ip, self.ui.silent.text.text())
        self.disconnect()
        self.assertIsNone(self.ui.silent)
        self.check()

    def test_twins_are_refused(self):
        robot = self.net.robot('twins')
        self.save('twins', robot, 'udp_client')
        self.choose('twins')
        self.connect()
        self.assertTrue(wait(lambda: 'однаковим номером' in self.journal(), 15), self.journal())
        self.assertEqual(len(robot.sticks) + len(robot.twin.sticks), 0)


class ClosingTest(WindowCase):
    """The program is closed at the worst moments: nothing of it stays."""

    def assert_nothing_left(self, process=None):
        started = time.perf_counter()
        self.window.close()
        QApplication.processEvents()
        self.assertLess(time.perf_counter() - started, 8.0)
        if process is not None:
            self.assertIsNotNone(process.poll())
        self.assertTrue(wait(lambda: not [t.name for t in threading.enumerate() if t.name in ('robot-list', 'robot-check')], 2))
        from tools.sim.robot_soak import port_is_free
        self.assertTrue(port_is_free(self.net.port))

    def test_while_searching(self):
        self.save('s', self.net.address())
        self.choose('s')
        self.connect()
        process = self.ui.controller.client.process
        wait(lambda: False, 2.0)
        self.assert_nothing_left(process)
        self.check()

    def test_while_the_list_is_open(self):
        self.net.crowd.remove(self.others.pop())                     # it waits on our port number: 0.0.0.0 needs it alone
        ProfileStore().add(RobotProfile('l', 'udp_listen', '', self.net.port))
        self.choose('l')
        self.connect()
        self.assertTrue(wait(lambda: self.ui.list.table.rowCount() >= 4, 5))
        self.assert_nothing_left()
        self.check(asked=1)

    def test_while_driving(self):
        robot = self.net.robot('udp_wait', args=('--prearm-seconds', 0))
        self.save('d', robot)
        self.choose('d')
        self.connect()
        self.connected()
        self.arm(robot)
        self.drive(robot)
        process = self.ui.controller.client.process
        with mock.patch('app.QMessageBox.question', side_effect=lambda *a, **k: self.fail('a question: {}'.format(a[2]))):
            self.assert_nothing_left(process)
        self.check(robot)
