"""S17 F: «Показати роботів»: who sends to our port (robot.robot_list), the window (ui.robot_list), when it opens."""
import collections
import os
import socket
import tempfile
import threading
import time
from unittest.mock import patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtGui import QEnterEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from robot.link import HINTS  # noqa: E402
from robot.mavlink_v2 import mavlink  # noqa: E402
from robot.robot_list import RobotList, Row  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from robot.vehicle_config import IdentityStore  # noqa: E402
from tests.test_robot_link import wait_for  # noqa: E402
from tests.test_ui_robot import STATUS, FakeClient  # noqa: E402
from tools.sim.robot_net import PC, Net  # noqa: E402
from ui.connection_dialog import ConnectionDialog  # noqa: E402
from ui.robot_control import SILENT  # noqa: E402
from ui.robot_list import RobotListDialog, SilentDialog  # noqa: E402

QUESTION = {'uid request'}                 # robot_net's name for it: the only thing the list may send


def uid_text(robot):
    return '{:016x}'.format(robot.uid)


class ListCase(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.store = ProfileStore(self.folder)
        self.net = self.enterContext(Net(seed=7))

    def list(self, kind='auto', **options):
        found = RobotList(self.net.port, kind, bind_host=PC, store=self.store, **options)
        self.addCleanup(found.close)
        return found

    def keys(self, found):
        return {row.ip for row in found.rows}


class Server:
    """Two robots, №1 and №2, behind one TCP or UDP server. The UDP one stops writing to a client silent for 2 s."""

    def __init__(self, ip, port, udp=False):
        self.typed, self.udp, self.received = (ip, port), udp, collections.Counter()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
        self.sock.bind((ip, port))
        if not udp:
            self.sock.listen(2)
        self.sock.settimeout(0.05)
        self.peer, self.heard, self.stopped = None, 0.0, False
        self.robots = [mavlink.MAVLink(None, srcSystem=n, srcComponent=1) for n in (1, 2)]
        self.boot = time.perf_counter() - 100
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _send(self, robot, msg):
        data = msg.pack(robot)
        robot.seq = (robot.seq + 1) % 256
        try:
            self.sock.sendto(data, self.peer) if self.udp else self.peer.sendall(data)
        except OSError:
            self.peer = None

    def _receive(self):
        try:
            if self.udp:
                data, self.peer = self.sock.recvfrom(65535)
            elif self.peer is None:
                self.peer = self.sock.accept()[0]
                self.peer.settimeout(0.05)
                data = b''
            else:
                data = self.peer.recv(65535)
                if not data:
                    self.peer = None
        except socket.timeout:
            return b''
        except OSError:
            self.peer = None if not self.udp else self.peer
            return b''
        self.heard = time.perf_counter()
        return data

    def _run(self):
        parser, beat = mavlink.MAVLink(None), 0.0
        parser.robust_parsing = True
        while not self.stopped:
            for msg in parser.parse_buffer(self._receive()) or []:
                self.received[msg.get_type()] += 1
                for robot in self.robots if self.peer else ():
                    if msg.get_type() == 'TIMESYNC':
                        clock = time.perf_counter() - self.boot + 10 * robot.srcSystem
                        self._send(robot, mavlink.MAVLink_timesync_message(int(clock * 1e9), msg.ts1))
                    elif msg.get_type() == 'COMMAND_LONG' and msg.target_system == robot.srcSystem:
                        self._send(robot, mavlink.MAVLink_autopilot_version_message(
                            0, 0, 0, 0, 0, [0] * 8, [0] * 8, [0] * 8, 0, 0, 0xAB00 + robot.srcSystem))
            now = time.perf_counter()
            if self.peer and now - beat >= 0.5 and (not self.udp or now - self.heard < 2.0):
                beat = now
                for robot in self.robots:
                    self._send(robot, mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GROUND_ROVER,
                                                                        mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, 0, 0, 4, 3))

    def close(self):
        self.stopped = True
        self.thread.join(2)
        self.sock.close()


class HeardListTest(ListCase):
    def test_rows_come_and_go(self):
        robots = self.net.others(3)
        found = self.list()
        started = time.perf_counter()
        self.assertTrue(wait_for(lambda: self.keys(found) == {r.ip for r in robots}, 2.5), found.rows)
        self.assertLess(time.perf_counter() - started, 1.6)
        late, = self.net.others(1, mode='dial')                                  # calls our port over TCP
        started = time.perf_counter()
        self.assertTrue(wait_for(lambda: late.ip in self.keys(found), 3), found.rows)
        self.assertLess(time.perf_counter() - started, 2.0)
        order = [r.ip for r in found.rows]
        self.assertEqual((set(order[:3]), order[3]), ({r.ip for r in robots}, late.ip))          # the order of appearance
        robots[1].silent = True
        started = time.perf_counter()
        self.assertTrue(wait_for(lambda: robots[1].ip not in self.keys(found), 8))
        self.assertTrue(3.9 < time.perf_counter() - started < 6.5, time.perf_counter() - started)
        self.assertEqual([r.ip for r in found.rows], [ip for ip in order if ip != robots[1].ip])

    def test_only_robots_in_disarm_are_asked_and_only_for_the_board(self):
        calm = self.net.others(3)
        armed = self.net.others(2, armed=True)
        silent = self.net.others(2, mode='wait')
        found = self.list()
        self.assertTrue(wait_for(lambda: sum(bool(r.uid) for r in found.rows) == 3, 4), found.rows)
        time.sleep(2.5)
        for robot in calm:
            self.assertLessEqual(set(robot.received), QUESTION, robot.received)
            self.assertLessEqual(sum(robot.received.values()), 2)
        for robot in armed + silent:
            self.assertEqual(sum(robot.received.values()), 0, robot.received)
        self.assertEqual({r.ip for r in found.rows if r.armed}, {r.ip for r in armed})
        self.assertEqual({r.uid for r in found.rows if r.uid}, {uid_text(r) for r in calm})

    def test_already_in_a_profile(self):
        by_address, moved, other_board, mine, new = robots = self.net.others(5)
        self.store.add(RobotProfile('address', 'auto', by_address.ip, 14550))
        for name, host, robot in (('moved', '100.64.0.99', moved), ('board', other_board.ip, moved)):
            profile = self.store.add(RobotProfile(name, 'auto', host, 14550))
            self.store.known.update(profile.ident, uid=uid_text(moved) if robot is moved and name == 'moved' else 'f' * 16,
                                    sysid=1, mav_type=10, method='udp_client')
        # an old profile without an address: its board is in the identity memory of the old program
        self.store.add(RobotProfile('old', 'udp_listen', '', self.net.port))
        IdentityStore(self.folder).remember('0.0.0.0:{}'.format(self.net.port), 1, uid_text(mine))
        found = self.list(current='old')
        self.assertTrue(wait_for(lambda: len(found.rows) == 5 and all(r.uid for r in found.rows), 5), found.rows)
        names = {r.ip: (r.names, r.mine) for r in found.rows}
        self.assertEqual([names[r.ip] for r in robots], [(('address',), False), (('moved',), False),
                                                        (('board (інша плата)',), False), (('old',), True), ((), False)])

    def test_two_robots_with_one_address_and_one_number(self):
        ip = self.net.address()
        self.net.others(2, ip=ip)
        found = self.list()
        self.assertTrue(wait_for(lambda: [r.twins for r in found.rows] == [True], 6), found.rows)

    def test_the_port_is_free_after_closing(self):
        for typed in (None, self.net.settings('auto', (self.net.address(), self.net.port))):
            found = self.list(typed=typed, typed_s=9.0 if typed else 0.0)
            time.sleep(0.3)
            started = time.perf_counter()
            self.assertTrue(found.close())
            self.assertLess(time.perf_counter() - started, 0.5)
            self.assertFalse([t.name for t in threading.enumerate() if t.name == 'robot-list'])
        with patch('robot.search.NOT_FOUND_S', 0.2):
            found = self.list()                                                  # opens at once on the same port
            time.sleep(0.5)
        self.assertEqual(found.note, '')

    def test_a_busy_port_is_named(self):
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.bind((PC, self.net.port))
            found = self.list()
            self.assertTrue(wait_for(lambda: 'python.exe' in found.note, 8), found.note)
            self.assertIn('зайнятий', found.note)

    def test_the_typed_address_answers_while_the_list_is_open(self):
        others = self.net.others(3)
        typed = self.net.address()
        found = self.list(typed=self.net.settings('auto', (typed, self.net.port)), typed_s=20.0)
        self.assertTrue(wait_for(lambda: len(found.rows) == 3, 3))
        self.assertEqual(found.answered, '')
        robot = self.net.robot('udp_wait', ip=typed)
        self.assertTrue(wait_for(lambda: found.answered, 3))
        self.assertEqual(found.answered, 'udp_client')
        for other in others:
            self.assertLessEqual(set(other.received), QUESTION)
        self.assertGreater(robot.received().get('HEARTBEAT', 0), 0)

    def test_the_typed_address_is_asked_for_a_time_only(self):
        waiting = self.net.others(1, mode='wait')[0]
        waiting.silent = True
        found = self.list(typed=self.net.settings('udp', (waiting.ip, self.net.port)), typed_s=1.5)
        self.assertTrue(wait_for(lambda: waiting.received['HEARTBEAT'] > 0, 3))
        time.sleep(1.5)
        before = sum(waiting.received.values())
        time.sleep(1.5)
        self.assertEqual(sum(waiting.received.values()), before)
        self.assertTrue(found.alive)

    def test_several_behind_the_typed_address_are_both_listed(self):
        robot = self.net.robot('two_sysids')
        found = self.list('udp_client', typed=self.net.settings('udp', robot.typed), typed_s=60.0)
        self.assertTrue(wait_for(lambda: {r.sysid for r in found.rows} == {robot.args.sysid, robot.twin.args.sysid}, 5), found.rows)
        self.assertEqual(found.answered, '')

    def test_robots_behind_a_server_that_forgets_who_is_silent_stay_in_the_list(self):
        server = Server(self.net.address(), self.net.port, udp=True)
        self.addCleanup(server.close)
        found = self.list('udp_client', typed=self.net.settings('udp', server.typed), typed_s=60.0)
        self.assertTrue(wait_for(lambda: len(found.rows) == 2, 5), found.rows)
        end = time.perf_counter() + 11
        while time.perf_counter() < end:
            self.assertEqual({r.sysid for r in found.rows}, {1, 2})
            time.sleep(0.2)
        self.assertEqual(set(server.received), {'HEARTBEAT', 'TIMESYNC', 'COMMAND_LONG'})
        self.assertLessEqual(server.received['COMMAND_LONG'], 4)              # the board, twice per robot
        self.assertLessEqual(server.received['HEARTBEAT'], 45)

    def test_several_behind_a_tcp_server_are_both_listed(self):
        server = Server(self.net.address(), self.net.port)
        self.addCleanup(server.close)
        for kind in ('tcp_client', 'auto'):
            with self.subTest(kind=kind):
                found = self.list(kind, typed=self.net.settings(kind, server.typed), typed_s=60.0)
                self.assertTrue(wait_for(lambda: {r.sysid for r in found.rows} == {1, 2}, 5), found.rows)
                self.assertEqual({r.ip for r in found.rows}, {server.typed[0]})
                self.assertTrue(wait_for(lambda: all(r.uid for r in found.rows), 4), found.rows)
                time.sleep(3.0)
                self.assertFalse(any(r.twins for r in found.rows))
                found.close()


class FakeList:
    """RobotList without a network."""
    made = []

    def __init__(self, port, kind='auto', bind_host='0.0.0.0', store=None, current='', typed=None, typed_s=0.0):
        self.port, self.kind, self.typed, self.typed_s, self.current = port, kind, typed, typed_s, current
        self.rows, self.note, self.answered, self.closed = (), '', '', False
        FakeList.made.append(self)

    def close(self, wait_s=1.0):
        self.closed = True
        return True


def row(n, **values):
    return Row(**{**dict(ip='100.64.0.{}'.format(n), sysid=1, robot='ArduRover, №1', armed=False, twins=False, path='udp'), **values})


class DialogCase(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        FakeList.made = []
        self.enterContext(patch('ui.robot_list.RobotList', FakeList))

    def dialog(self, *rows, **options):
        dialog = RobotListDialog(None, 14550, **options)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.done, 0)
        dialog.show()
        self.put(dialog, *rows)
        self.got = []
        dialog.picked.connect(lambda r: self.got.append((r, dialog.list.closed)))
        return dialog

    def put(self, dialog, *rows):
        dialog.list.rows = tuple(rows)
        dialog.refresh()

    def shown(self, dialog):
        return [dialog.table.item(i, 0).text() for i in range(dialog.table.rowCount())]

    def click(self, dialog, index, button=Qt.MouseButton.LeftButton):
        point = dialog.table.visualItemRect(dialog.table.item(index, 1)).center()
        QTest.mouseClick(dialog.table.viewport(), button, pos=point)

    def hover(self, dialog, on):
        event = QEnterEvent(QPoint(5, 5), QPoint(5, 5), QPoint(5, 5)) if on else QEvent(QEvent.Type.Leave)
        QApplication.sendEvent(dialog.table.viewport(), event)


class DialogTest(DialogCase):
    def test_what_a_row_says(self):
        dialog = self.dialog(row(12), row(31, armed=True, names=('robot1',)), row(32, names=('old',), mine=True))
        texts = [[dialog.table.item(i, c).text() for c in range(4)] for i in range(3)]
        self.assertEqual(texts, [['100.64.0.12', 'ArduRover, №1', 'DISARM', '–'],
                                 ['100.64.0.31', 'ArduRover, №1', 'ARM ⚠', 'robot1'],
                                 ['100.64.0.32', 'ArduRover, №1', 'DISARM', 'old (цей профіль)']])
        self.assertTrue(dialog.table.item(2, 0).font().bold())
        self.assertFalse(dialog.table.item(0, 0).font().bold())
        from PySide6.QtWidgets import QLabel
        self.assertIn('Тут лише роботи, які самі пишуть на порт 14550. Робота, що чекає на запит, введіть за IP.',
                      [label.text() for label in dialog.findChildren(QLabel)])

    def test_one_click_picks_and_the_port_is_free_then(self):
        dialog = self.dialog(row(12), row(31))
        self.click(dialog, 1)
        self.assertEqual(self.got, [(row(31), True)])
        self.assertFalse(dialog.isVisible())
        self.click(dialog, 0)
        self.assertEqual(len(self.got), 1)

    def test_enter_picks_the_selected_row(self):
        dialog = self.dialog(row(12), row(31))
        QTest.keyClick(dialog.table, Qt.Key.Key_Return)                      # nothing selected: nothing happens
        self.assertEqual(self.got, [])
        dialog.table.selectRow(1)
        QTest.keyClick(dialog.table, Qt.Key.Key_Return)
        self.assertEqual([r.ip for r, _free in self.got], ['100.64.0.31'])

    def test_rows_never_move_under_the_mouse(self):
        dialog = self.dialog(row(1), row(2), row(3))
        self.hover(dialog, True)
        dialog.table.selectRow(2)
        self.put(dialog, row(2), row(3), row(4))
        self.assertEqual(self.shown(dialog), ['', '100.64.0.2', '100.64.0.3', '100.64.0.4'])
        self.click(dialog, 0)                                                # the empty place is nobody
        self.assertEqual(self.got, [])
        dialog.table.selectRow(2)
        self.put(dialog, row(1), row(2), row(3), row(4))                     # it is back: the same place
        self.assertEqual(self.shown(dialog), ['100.64.0.1', '100.64.0.2', '100.64.0.3', '100.64.0.4'])
        self.put(dialog, row(2), row(3), row(4))
        self.hover(dialog, False)
        dialog.refresh()
        self.assertEqual(self.shown(dialog), ['100.64.0.2', '100.64.0.3', '100.64.0.4'])
        self.assertEqual(dialog.table.currentRow(), 1)                       # the selection went with its robot
        self.click(dialog, 1)
        self.assertEqual([r.ip for r, _free in self.got], ['100.64.0.3'])

    def test_twins_are_grey_and_cannot_be_picked(self):
        dialog = self.dialog(row(12, twins=True), row(31))
        self.assertIn('однаковим номером', dialog.table.item(0, 3).text())
        self.assertIsNotNone(dialog.table.item(0, 0).data(Qt.ItemDataRole.ForegroundRole))
        self.assertIsNone(dialog.table.item(1, 0).data(Qt.ItemDataRole.ForegroundRole))
        self.click(dialog, 0)
        self.assertEqual(self.got, [])
        self.assertTrue(dialog.isVisible())
        self.assertIn('не може їх розрізнити', dialog.note.text())

    def test_the_reason_of_a_grey_row_is_not_cut(self):
        dialog = self.dialog(row(12, twins=True, ip='100.100.100.100'))
        QApplication.processEvents()
        item = dialog.table.item(0, 3)
        self.assertLessEqual(dialog.table.sizeHintForIndex(dialog.table.indexFromItem(item)).width(), dialog.table.columnWidth(3))

    def test_a_robot_of_the_other_protocol(self):
        dialog = self.dialog(row(12), row(31, path='tcp'), kind='tcp_listen')
        self.click(dialog, 0)
        self.assertEqual(self.got, [])
        self.assertIn('Auto', dialog.note.text())
        self.click(dialog, 1)
        self.assertEqual(len(self.got), 1)

    def test_copy_with_the_right_button(self):
        dialog = self.dialog(row(12), row(31))
        dialog.table.customContextMenuRequested.emit(dialog.table.visualItemRect(dialog.table.item(1, 0)).center())
        menu, = dialog.findChildren(QMenu)
        self.assertEqual([a.text() for a in menu.actions()], ['Скопіювати'])
        menu.actions()[0].trigger()
        menu.close()
        self.assertEqual(QApplication.clipboard().text(), '100.64.0.31')
        self.assertEqual(self.got, [])

    def test_the_typed_address_is_taken_unless_a_row_was_picked(self):
        answers = []
        dialog = self.dialog(row(12))
        dialog.answered.connect(answers.append)
        dialog.list.answered = 'udp_client'
        dialog.refresh()
        self.assertEqual((answers, dialog.isVisible(), dialog.list.closed), (['udp_client'], False, True))
        dialog = self.dialog(row(12))
        dialog.answered.connect(answers.append)
        dialog.list.answered = 'udp_client'
        self.click(dialog, 0)
        dialog.refresh()
        self.assertEqual((len(answers), len(self.got)), (1, 1))


class FormListTest(WatchdogTestCase):
    """The real list and the real check in the form, virtual robots."""
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def wait(self, condition, seconds):
        return wait_for(lambda: QApplication.processEvents() or condition(), seconds)

    def test_pick_check_save(self):
        net = self.enterContext(Net(seed=3))
        robot = net.robot('udp_push')
        others = net.others(4)
        store = ProfileStore()
        store.add(RobotProfile('lst', 'auto', '127.99.0.1', net.port, local_port=net.port, bind_host=PC), overwrite=True)
        self.addCleanup(store.remove, 'lst')
        form = ConnectionDialog(None, store.get('lst'))
        self.addCleanup(form.deleteLater)
        self.addCleanup(form.done, 0)
        form.show()
        picked = []

        def choose(dialog):
            dialog.show()
            self.assertFalse(form.checking)
            self.assertTrue(self.wait(lambda: dialog.table.rowCount() == 5, 4))
            index = [dialog.table.item(i, 0).text() for i in range(5)].index(robot.typed[0])
            QTest.mouseClick(dialog.table.viewport(), Qt.MouseButton.LeftButton,
                             pos=dialog.table.visualItemRect(dialog.table.item(index, 0)).center())
            picked.append(index)
            return dialog.result()
        with patch.object(RobotListDialog, 'exec', choose):
            form.robots.click()
        self.assertEqual((len(picked), form.host.text()), (1, robot.typed[0]))
        self.assertTrue(self.wait(lambda: form.checking, 2))
        self.assertTrue(self.wait(lambda: not form.checking, 12))
        self.assertIn('Робот відповідає', form.result_text.text())
        self.assertNotIn(robot.typed[0], form.result_text.text())                    # the eye is closed
        form.save.click()
        self.assertEqual((form.profile.host, form.profile.sysid), (robot.typed[0], 1))
        for other in others:
            self.assertLessEqual(set(other.received), QUESTION)

    def test_not_while_connected_and_not_for_com(self):
        form = ConnectionDialog(None, None, connected=lambda: True)
        self.addCleanup(form.deleteLater)
        self.assertFalse(form.robots.isEnabled())
        self.assertIn('Відключити робота', form.robots.toolTip())
        form = ConnectionDialog(None, None, may_list=lambda _parent: False)
        self.addCleanup(form.deleteLater)
        self.assertTrue(form.robots.isEnabled())                                  # no IP needed for it
        with patch.object(RobotListDialog, 'exec') as shown:
            form.robots.click()
        shown.assert_not_called()
        form.kind.setCurrentText('COM-порт')
        self.assertFalse(form.robots.isEnabled())


class WindowTest(DialogCase):
    """When the list opens: never by itself for a robot that worked before, never while one is or may be armed."""
    WAITING = dict(STATUS, link='CONNECTING', connected_ever=False, since_start_s=6.2, hint_code='not_found',
                   hint='Робота не знайдено. Можливо, робот вимкнений.')

    def setUp(self):
        super().setUp()
        self.clients = []
        for item in (patch.object(app.QMessageBox, 'warning'), patch.object(MainWindow, '_ensure_stopped', return_value=True)):
            self.enterContext(item)
        self.window = MainWindow(None, None)
        self.ui = self.window.robot_ui
        self.ui.controller._factory = lambda argv: self.clients.append(FakeClient(argv)) or self.clients[-1]
        self.window.show()
        self.addCleanup(self.close)

    def close(self):
        self.window.close()
        QApplication.processEvents()

    def open(self, name, *args, **values):
        store = self.store = ProfileStore()
        store.add(RobotProfile(name, *args, **values), overwrite=True)
        self.addCleanup(lambda: name in store.names() and store.remove(name))
        window = self.window
        window._fill_start_choices()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window._confirm_selection()
        window._ip_profile_chosen(name)
        QApplication.processEvents()

    def status(self, **values):
        self.clients[-1].events.append(dict(values))
        self.ui.controller.poll()
        QApplication.processEvents()

    def journal(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def test_a_profile_without_an_address_opens_the_list_and_one_click_completes_it(self):
        self.open('bare', 'udp_listen', '', 14572, notes='kept')
        self.window.ip_page.connect_robot_button.click()
        self.assertEqual((self.clients, FakeList.made[-1].port, FakeList.made[-1].typed), ([], 14572, None))
        self.assertTrue(self.ui.list.isVisible())
        self.put(self.ui.list, row(12), row(31))
        self.click(self.ui.list, 1)
        QApplication.processEvents()
        profile = self.store.get('bare')
        self.assertEqual((profile.type, profile.host, profile.port, profile.notes), ('udp_listen', '100.64.0.31', 14572, 'kept'))
        self.assertIsNone(self.ui.list)
        self.assertEqual([c.argv[0] for c in self.clients], ['bare'])
        self.assertIn('вибрано зі списку', self.journal())
        self.assertNotIn('100.64.0.31', self.journal())

    def test_a_new_profile_with_a_silent_address(self):
        self.open('fresh', 'auto', '100.64.0.77', 14573)
        self.ui.connect()
        self.status(**dict(self.WAITING, hint_code=None, since_start_s=2.0))
        self.assertIsNone(self.ui.list)
        self.status(**self.WAITING)
        self.assertFalse(self.clients[-1].running)                             # the port is free for the list
        self.assertTrue(self.ui.list.isVisible())
        made = FakeList.made[-1]
        self.assertEqual((made.typed.host, made.port, made.typed_s), ('100.64.0.77', 14573, 14.0))
        made.answered = 'udp_client'                                           # it was only slow
        self.ui.list.refresh()
        QApplication.processEvents()
        self.assertEqual((len(self.clients), self.clients[-1].running, self.ui.list), (2, True, None))
        self.assertEqual(self.store.get('fresh').host, '100.64.0.77')

    def test_a_robot_that_is_heard_but_not_sure_yet_is_not_called_silent(self):
        """On a lossy link the check takes longer than the 6 s after which the window acts."""
        self.assertIn('checking', HINTS)
        self.assertNotIn('checking', SILENT)
        for name, known in (('slow-new', False), ('slow-known', True)):
            with self.subTest(name):
                self.open(name, 'auto', '100.64.0.79', 14575)
                if known:
                    self.store.known.update(self.store.get(name).ident, uid='5' * 16, sysid=1, mav_type=10, method='udp_client')
                self.ui.connect()
                self.status(**dict(self.WAITING, hint_code='checking', hint=HINTS['checking'].format(s=9)))
                self.assertTrue(self.clients[-1].running)
                self.assertEqual((self.ui.list, self.ui.silent), (None, None))
                self.ui.disconnect()

    def test_a_robot_that_worked_before_is_silent(self):
        self.open('before', 'auto', '100.64.0.78', 14574)
        self.store.known.update(self.store.get('before').ident, uid='1' * 16, sysid=1, mav_type=10, method='udp_client')
        self.ui.connect()
        self.status(**self.WAITING)
        self.assertIsNone(self.ui.list)
        self.assertTrue(self.clients[-1].running)                              # it goes on searching
        silent = self.ui.silent
        self.assertIsInstance(silent, SilentDialog)
        self.assertEqual(silent.text.text(), 'Робот мовчить.\nМожливо, робот вимкнений.')
        silent.reject()
        self.status(**self.WAITING)
        self.assertIsNone(self.ui.silent)                                      # said once per connection
        self.ui.disconnect()
        self.ui.connect()
        self.status(**self.WAITING)
        self.status(**dict(STATUS))
        self.assertIsNone(self.ui.silent)                                      # it answered
        self.ui.disconnect()
        self.ui.connect()
        self.status(**self.WAITING)
        self.ui.silent.list_button.click()
        self.assertFalse(self.clients[-1].running)
        self.assertTrue(self.ui.list.isVisible())
        self.assertIsNone(FakeList.made[-1].typed)

    def test_every_type_says_that_its_robot_is_silent(self):
        codes = {'udp_client': 'udp_no_heartbeat', 'udp_listen': 'udp_listen_silent', 'tcp_client': 'tcp_refused',
                 'tcp_listen': 'tcp_listen_silent'}
        for kind, code in codes.items():
            with self.subTest(kind):
                self.assertIn(code, HINTS)
                name = 'k-' + kind.replace('_', '-')
                self.open(name, kind, '100.64.0.90', 14580)
                self.store.known.update(self.store.get(name).ident, uid='3' * 16, sysid=1, mav_type=10, method=kind)
                self.ui.connect()
                self.status(**dict(self.WAITING, hint_code=code, hint='порт закритий', since_start_s=1.0))
                self.assertIsNone(self.ui.silent)                              # a refusal comes at once: wait for the others
                self.status(**dict(self.WAITING, hint_code=code, hint='порт закритий'))
                self.assertIsNotNone(self.ui.silent)
                self.assertIsNone(self.ui.list)
                self.ui.disconnect()
        for code in SILENT:
            self.assertIn(code, HINTS)

    def test_a_new_profile_of_an_explicit_type(self):
        self.open('fresh2', 'udp_client', '100.64.0.91', 14581)
        self.ui.connect()
        self.status(**dict(self.WAITING, hint_code='udp_no_heartbeat'))
        self.assertTrue(self.ui.list.isVisible())

    def test_a_com_port_never_gets_the_list(self):
        self.open('com', 'serial', 'COM7', 57600)
        self.ui.connect()
        self.status(**dict(self.WAITING, hint_code='only_other_sources', hint='x'))
        self.assertEqual((self.ui.list, self.ui.silent), (None, None))

    def test_the_window_does_not_promise_a_search_that_has_ended(self):
        self.open('ended', 'auto', '100.64.0.92', 14582)
        self.store.known.update(self.store.get('ended').ident, uid='4' * 16, sysid=1, mav_type=10, method='udp_client')
        self.ui.connect()
        self.status(**self.WAITING)
        self.assertIn('шукає далі', self.ui.silent.note.text())
        client = self.clients[-1]
        client.events.append(dict(ev='exit', code=1, summary=['x'], hint_code='not_found'))
        client.running, client.exit_code = False, 1
        self.ui.controller.poll()
        QApplication.processEvents()
        self.assertNotIn('шукає далі', self.ui.silent.note.text())
        self.assertIn('Підключити робота', self.ui.silent.note.text())
        self.ui.silent.list_button.click()
        self.assertTrue(self.ui.list.isVisible())

    def test_an_old_profile_that_worked_with_the_old_program(self):
        self.open('older', 'auto', '100.64.0.79', 14575)
        IdentityStore(self.store.known_directory).remember('100.64.0.79:14575', 1, '2' * 16)
        self.ui.connect()
        self.status(**self.WAITING)
        self.assertIsNone(self.ui.list)
        self.assertIsNotNone(self.ui.silent)

    def test_never_while_a_robot_may_be_armed(self):
        self.open('armed', 'auto', '100.64.0.80', 14576)
        self.ui.connect()
        self.status(**dict(STATUS, armed=True))
        self.assertFalse(self.ui.show_robots())                                # it is connected
        self.status(**dict(STATUS, armed=True, link='LOST'))
        self.ui.disconnect()
        self.ui.connect()                                                      # its board was never stored: «never connected»
        self.status(**self.WAITING)
        self.assertIsNone(self.ui.list)
        self.assertIsNotNone(self.ui.silent)
        with patch('ui.robot_control.confirm', return_value=False) as asked:
            self.ui.silent.list_button.click()
        self.assertIn('armed', asked.call_args.args[2])
        self.assertIsNone(self.ui.list)
        with patch('ui.robot_control.confirm', return_value=True):
            self.assertTrue(self.ui.list_allowed())
        self.assertEqual(self.ui.maybe_armed, set())
        self.ui.connect()
        self.status(**dict(STATUS, armed=True))
        self.status(**dict(STATUS, armed=False))
        self.assertEqual(self.ui.maybe_armed, set())

    def test_several_robots_behind_the_address(self):
        self.open('sev', 'udp_client', '100.64.0.81', 14577)
        self.ui.connect()
        client = self.clients[-1]
        client.events.append(dict(ev='exit', code=1, summary=['x'], hint_code='several'))
        client.running, client.exit_code = False, 1
        self.ui.controller.poll()
        QApplication.processEvents()
        made = FakeList.made[-1]
        self.assertEqual(made.typed.host, '100.64.0.81')
        made.answered = 'udp_client'
        self.put(self.ui.list, row(81, sysid=1), row(81, sysid=2))
        self.assertTrue(self.ui.list.isVisible())                              # not taken by itself
        self.click(self.ui.list, 1)
        QApplication.processEvents()
        self.assertEqual((self.store.get('sev').host, self.store.get('sev').sysid), ('100.64.0.81', 2))
        self.assertEqual(len(self.clients), 2)

    def test_the_list_waits_for_the_process_to_end(self):
        """The exit line comes before the process has gone; the list opened too early and stayed closed."""
        self.open('sev2', 'udp_client', '100.64.0.81', 14577)
        self.ui.connect()
        client, before = self.clients[-1], len(FakeList.made)
        client.events.append(dict(ev='exit', code=1, summary=['x'], hint_code='several'))
        for _i in range(3):
            self.ui.controller.poll()
            QApplication.processEvents()
        self.assertEqual(len(FakeList.made), before)
        client.running, client.exit_code = False, 1
        self.ui.controller.poll()
        QApplication.processEvents()
        self.assertEqual(len(FakeList.made), before + 1)
        self.assertTrue(self.ui.list.isVisible())

    def test_it_closes_with_the_profile_the_form_and_the_program(self):
        self.open('one1', 'udp_listen', '', 14578)
        self.ui.connect()
        self.window._ip_profile_chosen('')
        self.assertTrue(FakeList.made[-1].closed)
        self.assertIsNone(self.ui.list)
        self.window._ip_profile_chosen('one1')
        self.ui.connect()
        with patch.object(ConnectionDialog, 'exec', return_value=0):
            self.window.robot_pages.profile_page.edit()
        self.assertTrue(FakeList.made[-1].closed)
        self.ui.connect()
        self.assertFalse(FakeList.made[-1].closed)
        self.window.close()
        self.assertTrue(FakeList.made[-1].closed)
        self.assertEqual(collections.Counter(m.closed for m in FakeList.made), {True: 3})
