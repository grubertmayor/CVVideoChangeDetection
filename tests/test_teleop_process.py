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
from tests.test_robot_link import wait_for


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


    def test_lock_switches_to_robot_identity_after_heartbeat(self):
        # S11 A5: key is connection before heartbeat, then robot identity (sysid/uid) after heartbeat.
        # Two profiles of one robot (UDP/TCP) differ by connection key but share robot identity.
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
    def __init__(self, case):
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
        self.robot = start_robot('--prearm-seconds', '0')
        case.addCleanup(self.robot.stop)

    def argv(self, *extra):
        return ['udp_client', '127.0.0.1', str(self.robot.port), '--mapping-dir', self.folder] + list(extra)

    def start(self, *extra):
        from robot.teleop_process import make_tool
        from tools import teleop
        events, lock = [], threading.Lock()

        def emit(event):
            with lock:
                events.append(json.loads(json.dumps(event, default=str)))    # what the channel can carry
        tool = make_tool(teleop.parse_args(self.argv(*extra)), emit, joystick_factory=lambda: self.fake)
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault('code', tool.run()), daemon=True)
        thread.start()

        def stop():
            tool.command({'cmd': 'quit'})
            thread.join(10)
        self.case.addCleanup(stop)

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
        holder = RunLock('udp_client_127.0.0.1_{}'.format(rig.robot.port), who='консольний teleop')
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
        holder = RunLock('udp_client_127.0.0.1_{}'.format(rig.robot.port))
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
