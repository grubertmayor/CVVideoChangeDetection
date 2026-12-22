"""S10 U4: the robot process of the window (robot.teleop_process) and its client (ui.robot_client): the console
teleop's code with a JSON channel, one program per robot (robot.run_lock)."""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from tests import WatchdogTestCase
from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping
from tests.test_robot_link import free_port, wait_for


class WhyNotMovingTests(unittest.TestCase):
    def test_the_first_reason_wins(self):
        from robot.teleop_process import why_not_moving
        self.assertEqual(why_not_moving({}, 'LOST', True), 'немає зв’язку з роботом')
        self.assertEqual(why_not_moving({'sending': False, 'not_sending': 'пульт не підключено'}, 'CONNECTED', False),
                         'пульт не підключено')
        self.assertEqual(why_not_moving({'sending': True, 'output_note': 'DISARM: нейтраль до наступного ARM'},
                                        'CONNECTED', True), 'нейтраль: DISARM: нейтраль до наступного ARM')
        self.assertEqual(why_not_moving({'sending': True, 'armed': False}, 'CONNECTED', True),
                         'не озброєно: перемикач ARM (SF) → ARM')
        self.assertEqual(why_not_moving({'sending': True, 'armed': True}, 'CONNECTED', True), '')


class RunLockTests(WatchdogTestCase):
    def test_a_second_holder_is_refused_and_told_who(self):
        from robot.run_lock import RunLock
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        first = RunLock('udp_client_10.0.0.5_14550', who='консольний teleop', folder=folder)
        self.assertTrue(first.acquire())
        second = RunLock('udp_client_10.0.0.5_14550', who='Frameguard', folder=folder)
        self.assertFalse(second.acquire())
        self.assertIn('консольний teleop', second.holder)
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_the_lock_name_keeps_no_separator(self):
        from robot.run_lock import lock_name
        self.assertEqual(lock_name('tcp_client_[::1]:5760'), 'tcp_client__1_5760')

    def held(self, key):
        from robot.run_lock import RunLock
        probe = RunLock(key)
        try:
            return not probe.acquire()
        finally:
            probe.release()

    def test_different_boards_with_sysid_one_do_not_conflict(self):
        rigs = [Rig(self, '--outputs', 'rover') for _ in range(2)]
        for rig in rigs:
            tool, events, _, _ = rig.start(wait_config=True)
            self.assertFalse(rig.conflicts(events))
            self.assertTrue(self.held(rig.uid_key()), tool.vehicle.config().key)
        self.assertTrue(self.held(rigs[0].uid_key()))

    def test_same_board_warns_on_another_connection_even_after_reconnect(self):
        from tools.fake_robot import UdpListen
        # A second interface on the same board. Each socket replies to its own GCS.
        second = UdpListen('127.0.0.1', 0)
        self.addCleanup(second.close)
        rig = Rig(self, '--outputs', 'rover')
        main = rig.robot.transport
        receive, send = main.receive, main.send
        main.fileno_list = lambda: [main.sock, second.sock]
        main.receive = lambda ready: receive(ready) + second.receive(ready)
        main.send = lambda data: any((send(data), second.send(data)))
        first, events, _, _ = rig.start(wait_config=True)
        self.assertTrue(self.held(rig.uid_key()))
        for reconnect in (False, True):
            with self.subTest(reconnect=reconnect):
                if reconnect:
                    rig.robot.mute = True
                    self.assertTrue(wait_for(lambda: any(e['link'] == 'LOST' for e in of(events, 'status')), 10))
                    self.assertTrue(self.held(rig.uid_key()))
                    previous = first.vehicle.config()
                    rig.robot.mute = False
                    self.assertTrue(wait_for(lambda: first.vehicle.config() is not previous, 15))
                peer = Rig(self, robot=rig.robot)
                other, messages, thread, _ = peer.start(port=second.port)
                try:
                    self.assertTrue(wait_for(lambda: rig.conflicts(messages), 15), of(messages, 'question'))
                    question = rig.conflicts(messages)[0]
                    self.assertTrue(question['hold'])
                    self.assertTrue(self.held('udp_0.0.0.0_{}_127.0.0.1_{}'.format(peer.local_port, second.port)))
                    other.command({'cmd': 'answer', 'prompt': question['prompt'], 'text': ''})
                    thread.join(10)
                    self.assertFalse(thread.is_alive())
                finally:
                    other.command({'cmd': 'quit'})
                    thread.join(10)
                self.assertTrue(self.held(rig.uid_key()))

    def delay_identity_lock(self):
        from unittest.mock import patch
        from robot import run_lock
        identity = 'robot:sysid1:comp1:type10'
        pending, resume, finished = threading.Event(), threading.Event(), threading.Event()
        acquire = run_lock._lock

        def slow_lock(file):
            if os.path.basename(file.name) == run_lock.lock_name(identity) + '.lock' and not pending.is_set():
                pending.set()
                resume.wait(25)
            acquire(file)

        self.enterContext(patch.object(run_lock, '_lock', slow_lock))
        rig = Rig(self)
        tool, _, thread, _ = rig.start('--control', 'manual_control', on_config=lambda config: finished.set())
        self.addCleanup(resume.set)
        self.assertTrue(pending.wait(10))
        self.assertIsNotNone(tool.vehicle.config())
        return rig, tool, thread, identity, resume, finished

    def test_sending_and_connection_lock_survive_slow_identity_lock(self):
        rig, _, _, identity, resume, finished = self.delay_identity_lock()
        connection = 'udp_0.0.0.0_{}_127.0.0.1_{}'.format(rig.local_port, rig.robot.port)
        self.assertTrue(self.held(connection))
        before = rig.robot.rx_counts.get('MANUAL_CONTROL', 0)
        self.assertTrue(wait_for(lambda: rig.robot.rx_counts.get('MANUAL_CONTROL', 0) >= before + 3, 5))
        self.assertTrue(self.held(connection))
        resume.set()
        self.assertTrue(finished.wait(5))
        self.assertFalse(self.held(connection))
        self.assertTrue(self.held(identity))
        after = rig.robot.rx_counts['MANUAL_CONTROL']
        self.assertTrue(wait_for(lambda: rig.robot.rx_counts['MANUAL_CONTROL'] > after, 5))

    def test_late_identity_lock_is_released_after_quit(self):
        _, tool, thread, identity, resume, finished = self.delay_identity_lock()
        tool.command({'cmd': 'quit'})
        thread.join(10)
        self.assertFalse(thread.is_alive())
        resume.set()
        self.assertTrue(finished.wait(5))
        self.assertFalse(self.held(identity))

    def test_robot_without_uid_uses_sysid_after_config(self):
        from robot.run_lock import RunLock
        rig = Rig(self)
        # Fake robot heartbeat identity: sysid 1, compid 1, MAV_TYPE_GROUND_ROVER=10.
        holder = RunLock('robot:sysid1:comp1:type10', who='інша програма')
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        tool, events, thread, _result = rig.start()
        self.assertTrue(wait_for(lambda: of(events, 'question'), 10), events()[-10:])
        question = of(events, 'question')[0]
        self.assertIn('інша програма', question['prompt'])
        tool.command({'cmd': 'answer', 'prompt': question['prompt'], 'text': ''})
        thread.join(10)


class Rig:
    def __init__(self, case, *robot_args, robot=None):
        from robot.control_input import MappingStore
        from robot.joystick import FakeJoystickSource
        from tests.robot_helpers import start_robot
        self.case = case
        self.folder = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, self.folder, True)
        MappingStore(self.folder).save(mapping())
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        self.local_port = free_port()
        self.robot = robot
        if robot is None:
            self.robot = start_robot('--prearm-seconds', '0', *robot_args)
            case.addCleanup(self.robot.stop)
        if self.robot.ardupilot:
            # Skip the bulk parameter transfer. The real reader still requests the UID
            # and checks key parameters on the wire, with a separate cache per client.
            from robot.vehicle_config import ConfigCache
            ConfigCache(self.folder).save(self.uid_key().removeprefix('robot:'), self.robot.params, 'Rover')

    def uid_key(self):
        return 'robot:sysid1-{:016x}'.format(0xFA4E0000 + self.robot.port)

    @staticmethod
    def conflicts(events):
        return [q for q in of(events, 'question') if 'Frameguard' in q['prompt']]

    def argv(self, *extra):
        return ['udp', str(self.local_port), '127.0.0.1', str(self.robot.port), '--mapping-dir', self.folder] + list(extra)

    def start(self, *extra, port=None, wait_config=False, on_config=None):
        from robot.teleop_process import make_tool
        from tools import teleop
        events, lock = [], threading.Lock()

        def emit(event):
            with lock:
                events.append(json.loads(json.dumps(event, default=str)))    # what the channel can carry
        argv = self.argv(*extra)
        if port is not None:
            argv[3] = str(port)
        tool = make_tool(teleop.parse_args(argv), emit, joystick_factory=lambda: self.fake)
        if on_config:
            tool.vehicle.subscribe(on_config)
        if wait_config:
            ready = threading.Event()
            tool.vehicle.subscribe(lambda config: ready.set())
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault('code', tool.run()), daemon=True)
        thread.start()

        def stop():
            tool.command({'cmd': 'quit'})
            thread.join(10)
        self.case.addCleanup(stop)
        if wait_config:
            self.case.assertTrue(ready.wait(15))

        def snapshot():
            with lock:
                return list(events)
        return tool, snapshot, thread, result


def of(events, kind):
    return [e for e in events() if e.get('ev') == kind]


class ProcessTeleopTests(WatchdogTestCase):
    def test_status_journal_stop_readiness_and_quit(self):
        rig = Rig(self)
        tool, events, thread, result = rig.start()
        self.assertTrue(wait_for(lambda: any(e['link'] == 'CONNECTED' and e['joystick'] for e in of(events, 'status')),
                                 5), events()[-5:])
        status = of(events, 'status')[-1]
        for key in ('rtt_ms', 'armed', 'mode', 'throttle', 'steering', 'why', 'aux_rows', 'flaps', 'smoothing'):
            self.assertIn(key, status)
        self.assertTrue(wait_for(lambda: any('Робот: Generic' in e['text'] for e in of(events, 'journal')), 5))
        self.assertTrue(wait_for(lambda: of(events, 'readiness'), 8))           # on connect, by itself
        self.assertEqual(of(events, 'readiness')[0]['reason'], 'connect')
        self.assertTrue(wait_for(lambda: of(events, 'status')[-1]['sending'], 5))
        rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: rig.robot.armed, 5), [e for e in events() if e['ev'] != 'status'])
        self.assertTrue(wait_for(lambda: of(events, 'status')[-1]['armed'] is True, 3))
        self.assertEqual(of(events, 'status')[-1]['why'], '')
        tool.command({'cmd': 'stop', 'source': 'Екран: кнопка СТОП'})
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3))
        self.assertTrue(wait_for(lambda: any(e['text'] == 'Екран: кнопка СТОП → СТОП' for e in of(events, 'journal')),
                                 2), [e['text'] for e in of(events, 'journal')])
        count = len(of(events, 'readiness'))
        tool.command({'cmd': 'readiness'})
        self.assertTrue(wait_for(lambda: len(of(events, 'readiness')) > count, 2))
        lines = of(events, 'readiness')[-1]
        self.assertEqual(lines['reason'], 'asked')
        self.assertEqual(len(lines['lines']), 11)
        self.assertEqual(lines['lines'][0][1], 'зв’язок')
        tool.command({'cmd': 'quit'})
        thread.join(10)
        self.assertEqual(result.get('code'), 0)
        self.assertFalse(rig.robot.armed)

    def test_ride_record_starts_and_stops_from_the_window(self):
        rig = Rig(self)
        tool, events, thread, _result = rig.start()
        self.assertTrue(wait_for(lambda: any(e['link'] == 'CONNECTED' for e in of(events, 'status')), 5))
        record = os.path.join(rig.folder, 'ride.csv')
        tool.set_record(True, record)
        self.assertTrue(wait_for(lambda: of(events, 'status')[-1]['recording'], 6))
        time.sleep(0.5)
        tool.set_record(False)
        path = tool.record_path
        self.assertTrue(path and os.path.isfile(path), path)
        with open(path, encoding='utf-8') as f:
            self.assertGreater(len(f.readlines()), 3)
        self.assertTrue(wait_for(lambda: of(events, 'status')[-1]['recording'] is None, 2))

    def test_a_second_program_for_the_same_robot_asks_first_and_quits_on_no(self):
        from robot.run_lock import RunLock
        rig = Rig(self)
        holder = RunLock('udp_0.0.0.0_{}_127.0.0.1_{}'.format(rig.local_port, rig.robot.port), who='консольний teleop')
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        tool, events, thread, result = rig.start()
        self.assertTrue(wait_for(lambda: of(events, 'question'), 5))
        question = of(events, 'question')[0]
        self.assertIn('консольний teleop', question['prompt'])
        self.assertTrue(question['yes_no'])
        self.assertTrue(wait_for(lambda: any(e['link'] == 'CONNECTED' for e in of(events, 'status')), 5))
        rig.fake.set_axis(GUID, ARM, 1.0)                    # ARM is refused while the question is open
        time.sleep(1.0)
        self.assertFalse(rig.robot.armed)
        tool.command({'cmd': 'answer', 'prompt': question['prompt'], 'text': ''})
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIn(result.get('code'), (0, 3))
        self.assertTrue(of(events, 'question_closed'))

    def test_yes_drives_beside_the_other_program(self):
        from robot.run_lock import RunLock
        rig = Rig(self)
        holder = RunLock('udp_0.0.0.0_{}_127.0.0.1_{}'.format(rig.local_port, rig.robot.port))
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        tool, events, thread, _result = rig.start()
        self.assertTrue(wait_for(lambda: of(events, 'question'), 5))
        tool.command({'cmd': 'answer', 'prompt': of(events, 'question')[0]['prompt'], 'text': 'так'})
        self.assertTrue(wait_for(lambda: of(events, 'status') and of(events, 'status')[-1]['sending'], 6))
        rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: rig.robot.armed, 5))
        self.assertTrue(thread.is_alive())


class RobotClientTests(WatchdogTestCase):
    def test_the_real_process_connects_stops_and_quits_on_the_window_s_word(self):
        from tests.robot_helpers import start_robot
        from ui.robot_client import RobotClient
        robot = start_robot('--prearm-seconds', '0')
        self.addCleanup(robot.stop)
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        client = RobotClient(['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', folder]).start()
        self.addCleanup(client.stop)
        seen = []
        self.assertTrue(wait_for(lambda: seen.extend(client.poll()) or (
            client.last_status is not None and client.last_status['link'] == 'CONNECTED'), 30), seen[-5:])
        self.assertTrue(client.send('stop', source='Клавіатура: Пробіл'))
        self.assertTrue(wait_for(lambda: seen.extend(client.poll()) or any(
            e.get('ev') == 'journal' and 'Клавіатура: Пробіл → СТОП' in e['text'] for e in seen), 5))
        client.stop()
        self.assertTrue(wait_for(lambda: seen.extend(client.poll()) or client.exit_code is not None, 5))
        self.assertEqual(client.exit_code, 0, seen[-5:])
        self.assertFalse(client.running)


if __name__ == '__main__':
    unittest.main()
