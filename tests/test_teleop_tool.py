"""S4.3: tools/teleop.py, the console front end (fake_robot + a fake joystick + scripted keys)."""
import csv
import os
import shutil
import tempfile
import threading
import time

from tests import WatchdogTestCase
from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping
from tests.test_robot_link import wait_for


class ScriptedKeys:
    """keys() for the tool: returns each (after_s, key) once its time has come."""

    def __init__(self, script):
        self.t0 = None
        self.script = list(script)

    def __call__(self):
        now = time.perf_counter()
        if self.t0 is None:
            self.t0 = now
        if self.script and now - self.t0 >= self.script[0][0]:
            return self.script.pop(0)[1]
        return None


class ToolRig:
    def __init__(self, case, *robot_args):
        from robot.control_input import MappingStore
        from robot.joystick import FakeJoystickSource
        from tests.robot_helpers import start_robot
        self.folder = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, self.folder, True)
        MappingStore(self.folder).save(mapping())
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        from tests.test_robot_link import free_port
        self.local_port = free_port()
        if '--listen' not in robot_args:
            robot_args = (*robot_args, '--push', 'udp:127.0.0.1:{}'.format(self.local_port))
        self.robot = start_robot('--prearm-seconds', '0', *robot_args, listen=None)
        case.addCleanup(self.robot.stop)
        self.output = []
        self._lock = threading.Lock()

    def write(self, text):
        with self._lock:
            self.output.append(text)

    def text(self):
        with self._lock:
            return ''.join(self.output)

    def argv(self, *extra):
        return ['udp', str(self.local_port), '127.0.0.1', str(self.robot.port), '--mapping-dir', self.folder] + list(extra)

    def run(self, keys, *extra, in_place=False):
        from tools import teleop
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault('code', teleop.main(
            self.argv(*extra), write=self.write, keys=keys, joystick_factory=lambda: self.fake,
            in_place=in_place)), daemon=True)
        thread.start()
        return thread, result


class TeleopToolTest(WatchdogTestCase):
    def test_drive_stop_key_and_quit_without_disarm(self):
        rig = ToolRig(self)
        record = os.path.join(rig.folder, 'run.csv')
        journal = os.path.join(rig.folder, 'journal.jsonl')
        keys = ScriptedKeys([])
        thread, result = rig.run(keys, '--record', record, '--observe-after-quit', '1', '--journal', journal)
        # S6.7.2: ARM waits for the robot's configuration (fake_robot: no parameters -> MANUAL_CONTROL, ~1 s)
        self.assertTrue(wait_for(lambda: 'Робот: Generic' in rig.text(), 5), rig.text())
        self.assertTrue(wait_for(lambda: '| надсилаю' in rig.text(), 5), rig.text())
        rig.fake.set_axis(GUID, ARM, 1.0)                               # SF down: arm (sticks centred)
        self.assertTrue(wait_for(lambda: rig.robot.armed, 5), rig.text())
        rig.fake.set_axis(GUID, THR, 0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.3, 5))
        keys.script.append((0.0, ' '))                                  # Space: STOP (neutral + DISARM)
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3), rig.text())
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1))
        self.assertTrue(wait_for(lambda: 'СТОП: щоб їхати' in rig.text(), 2))   # the status block shows it
        rig.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.2)
        rig.fake.set_axis(GUID, THR, 0.0)
        rig.fake.set_axis(GUID, ARM, 1.0)                               # a fresh SF edge arms again
        self.assertTrue(wait_for(lambda: rig.robot.armed, 5), rig.text())
        keys.script.append((0.0, 'q'))
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get('code'), 0, rig.text())
        self.assertTrue(rig.robot.armed)                                # quit does not disarm
        text = rig.text()
        self.assertIn('journal file ' + journal, text)                  # S4.5: the summary lost it
        for expected in ('LINK CONNECTED', 'Space: СТОП', 'ARM прийнято (нашою командою)',
                         'DISARM прийнято (нашою командою)', 'Клавіатура: Пробіл → СТОП', 'q: вихід', '== Teleop summary', 'rate ',
                         "| Зв'язок добрий |", "link: Зв'язок добрий"):          # S6.4: status and journal
            self.assertIn(expected, text)
        with open(record, encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        self.assertGreater(len(rows), 20)
        self.assertTrue(any(r['blocked'].startswith('СТОП') for r in rows))
        self.assertTrue(any(r['sending'] == '0' for r in rows[-10:]))   # observed after quit, not sending

    def test_status_shows_reverse(self):
        # S4.6.4: REVERSE prominently on the first line; a pending change says why the output is neutral
        import types
        from robot.link import LinkState
        from robot.teleop import TeleopStatus
        from tools.teleop import TeleopTool
        tool = object.__new__(TeleopTool)
        tool.link = types.SimpleNamespace(status=lambda: types.SimpleNamespace(state=LinkState.CONNECTED,
                                                                               rtt_last_s=0.003, loss_window=0.0))
        unknown = types.SimpleNamespace(known=False)
        tool.telemetry = types.SimpleNamespace(snapshot=lambda: types.SimpleNamespace(
            battery_voltage=unknown, battery_remaining=unknown, ground_speed=unknown, heading=unknown))
        for status, first, third in (
                (TeleopStatus(armed=True, mode='MANUAL', reverse=True, smoothing=0.4), '| >>> REVERSE <<<', ''),
                (TeleopStatus(armed=True, mode='MANUAL'), None, ''),
                (TeleopStatus(armed=True, mode='MANUAL', smoothing_level=2, expo=0.8), None, ''),     # S4.6.7
                (TeleopStatus(armed=True, mode='MANUAL', reverse_pending=True,
                              throttle_blocked='роззброєно перемикачем ARM'), None, 'газ: роззброєно')):
            tool.teleop = types.SimpleNamespace(status=lambda status=status: status)
            lines = tool.status_lines()
            if first:
                self.assertIn(first, lines[0])
            else:
                self.assertNotIn('REVERSE', lines[0])
            self.assertIn(third, lines[2])
            self.assertEqual('реверс зміниться' in lines[0], status.reverse_pending)   # seen under another block
            expected = ('згладж. сильне (80 %)' if status.smoothing_level is not None else       # S4.6.7
                        'згладж. 40 %' if status.smoothing else 'згладж. --')                      # S4.6.5
            self.assertIn(expected, lines[1])
        # S5.3: a battery warning on the first line, where it cannot be missed
        warning = 'БАТАРЕЯ КРИТИЧНА: 9.75 В (3S оцінка, 3.25 В на банку), 8 %'
        tool.teleop = types.SimpleNamespace(status=lambda: TeleopStatus(armed=True, mode='MANUAL',
                                                                        battery_level='critical',
                                                                        battery_warning=warning))
        self.assertIn('| !!! ' + warning + ' !!!', tool.status_lines()[0])
        args = __import__('tools.teleop', fromlist=['x']).parse_args(['tcp:127.0.0.1:5762', '--reverse-steering',
                                                                       'mirror'])
        self.assertEqual(args.reverse_steering, 'mirror')
        args = __import__('tools.teleop', fromlist=['x']).parse_args([
            'tcp:127.0.0.1:5762', '--expo-max', '0.5', '--throttle-slew', '2', '--steering-slew', '3',
            '--expo-levels', '0,0.3,0.6'])
        self.assertEqual(args.expo_levels, (0.0, 0.3, 0.6))
        self.assertEqual((args.expo_max, args.throttle_slew, args.steering_slew), (0.5, 2.0, 3.0))
        args = __import__('tools.teleop', fromlist=['x']).parse_args([
            'tcp:127.0.0.1:5762', '--battery-hysteresis', '0.1', '--battery-hold', '5'])
        self.assertEqual((args.battery_hysteresis, args.battery_hold), (0.1, 5.0))        # S5.3

    def test_status_block_in_place_uses_cursor_moves(self):
        from tools.teleop import Console
        out = []
        console = Console(out.append, in_place=True)
        console.block(['a', 'b', 'c'])
        console.line('journal')
        console.block(['d', 'e', 'f'])
        self.assertEqual(''.join(out), 'a\nb\nc\n\x1b[3F\x1b[Jjournal\na\nb\nc\n\x1b[3F\x1b[Jd\ne\nf\n')
        appended = []
        console = Console(appended.append, in_place=False)
        console.block(['a', 'b'])
        console.line('journal')
        self.assertEqual(len(''.join(appended).splitlines()), 3)

    def test_in_place_lines_cut_to_the_console_width(self):
        from tools.teleop import Console
        out = []
        Console(out.append, in_place=True, width=20).block(['x' * 50, 'short'])
        self.assertEqual(''.join(out), 'x' * 19 + '\nshort\n')

    def test_robot_log_records_go_through_the_console(self):
        import logging
        from tools.teleop import Console, _ConsoleHandler
        out = []
        handler = _ConsoleHandler()
        handler.console = Console(out.append, in_place=True, width=80)
        handler.console.block(['status'])
        log = logging.getLogger('robot.test_teleop_tool')
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)
        log.warning('estop cleared')
        self.assertEqual(''.join(out), 'status\n\x1b[1F\x1b[JWARNING robot.test_teleop_tool: estop cleared\n'
                                       'status\n')

    def test_never_connected_exit_code(self):
        from robot.joystick import FakeJoystickSource
        from tools import teleop
        out = []
        code = teleop.main(['udp_client', '127.0.0.1', '9', '--seconds', '1', '--mapping-dir', tempfile.gettempdir()],
                           write=out.append, keys=None, joystick_factory=FakeJoystickSource, in_place=False)
        self.assertEqual(code, teleop.EXIT_NEVER_CONNECTED)
        self.assertIn('клавіатура консолі недоступна', ''.join(out))

    def test_bad_arguments(self):
        from tools import teleop
        for argv in (['tcp_client', '127.0.0.1'], ['bogus', 'h', '1'], ['tcp:127.0.0.1:5762', '--rate', '60'],
                     ['tcp:127.0.0.1:5762', '--seconds', '-1'],
                     ['tcp:127.0.0.1:5762', '--reverse-steering', 'flip'],
                     ['tcp:127.0.0.1:5762', '--expo-max', '2'], ['tcp:127.0.0.1:5762', '--throttle-slew', '30'],
                     ['tcp:127.0.0.1:5762', '--expo-levels', '0,0.4'], ['tcp:127.0.0.1:5762', '--expo-levels', '0,x,1'],
                     ['tcp:127.0.0.1:5762', '--expo-levels', '0,0.4,1.5']):
            with self.subTest(argv=argv):
                self.assertEqual(teleop.main(argv, write=lambda t: None, keys=None), teleop.EXIT_SETUP)

    def test_pixi_task(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'pixi.toml'), encoding='utf-8') as f:
            self.assertIn('teleop = "pixi run --as-is --manifest-path bgslibrary/pixi.toml python -m tools.teleop"',
                          f.read())


class RateByTransportTests(WatchdogTestCase):
    """S12 F: 40 Hz helped UDP control (T2) and hurt TCP control (the commands queue behind the lost ones: command age
    p50 on the replay 3.6-5.1 s at 40 Hz against 0.9-2.9 s at 25 Hz). Without --rate: UDP 40 Hz, TCP 25 Hz."""

    def parse(self, *argv):
        import tempfile
        from tools import teleop
        return teleop.parse_args(list(argv) + ['--mapping-dir', tempfile.mkdtemp()])

    def test_the_default_rate_follows_the_transport(self):
        self.assertEqual(self.parse('udpout:127.0.0.1:14550').rate, 40.0)
        self.assertEqual(self.parse('tcp:127.0.0.1:5762').rate, 25.0)

    def test_a_typed_rate_wins(self):
        self.assertEqual(self.parse('tcp:127.0.0.1:5762', '--rate', '40').rate, 40.0)
        self.assertEqual(self.parse('udpout:127.0.0.1:14550', '--rate', '25').rate, 25.0)
