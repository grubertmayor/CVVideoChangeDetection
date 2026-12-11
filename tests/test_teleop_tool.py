"""S4.3: tools/teleop.py, the console front end (fake_robot + a fake joystick + scripted keys)."""
import csv
import os
import shutil
import tempfile
import threading
import time

from tests import WatchdogTestCase
from tests.test_control_input import ARM, ESTOP, GUID, MODE, STR, THR, TX12, mapping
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
        for index, value in ((ARM, -1.0), (MODE, -1.0), (ESTOP, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        self.robot = start_robot('--prearm-seconds', '0', *robot_args)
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
        return ['udp_client', '127.0.0.1', str(self.robot.port), '--mapping-dir', self.folder] + list(extra)

    def run(self, keys, *extra, in_place=False):
        from tools import teleop
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault('code', teleop.main(
            self.argv(*extra), write=self.write, keys=keys, joystick_factory=lambda: self.fake,
            in_place=in_place)), daemon=True)
        thread.start()
        return thread, result


class TeleopToolTest(WatchdogTestCase):
    def test_drive_estop_key_and_quit_without_disarm(self):
        rig = ToolRig(self)
        record = os.path.join(rig.folder, 'run.csv')
        journal = os.path.join(rig.folder, 'journal.jsonl')
        keys = ScriptedKeys([])
        thread, result = rig.run(keys, '--record', record, '--observe-after-quit', '1', '--journal', journal)
        self.assertTrue(wait_for(lambda: 'надсилаю' in rig.text(), 5), rig.text())
        rig.fake.set_axis(GUID, ARM, 1.0)                               # SF down: arm (sticks centred)
        self.assertTrue(wait_for(lambda: rig.robot.armed, 5), rig.text())
        rig.fake.set_axis(GUID, THR, 0.6)
        self.assertTrue(wait_for(lambda: rig.robot.speed > 0.3, 5))
        keys.script.append((0.0, ' '))                                  # Space: estop
        self.assertTrue(wait_for(lambda: not rig.robot.armed, 3), rig.text())
        self.assertTrue(wait_for(lambda: rig.robot.manual_x == 0, 1))
        self.assertTrue(wait_for(lambda: 'ESTOP ON' in rig.text(), 2))   # the status block shows it
        keys.script.append((0.0, ' '))                                  # Space again: estop off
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
        for expected in ('LINK CONNECTED', 'ESTOP ON', 'Space: аварійна зупинка УВІМКНЕНА', 'ARM прийнято (нашою командою)',
                         'DISARM прийнято (нашою командою)', 'Клавіатура: Пробіл → аварійна зупинка увімкнена', 'q: вихід', '== Teleop summary', 'rate '):
            self.assertIn(expected, text)
        with open(record, encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        self.assertGreater(len(rows), 20)
        self.assertTrue(any(r['estop'] == '1' for r in rows))
        self.assertTrue(any(r['sending'] == '0' for r in rows[-10:]))   # observed after quit, not sending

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
                     ['tcp:127.0.0.1:5762', '--seconds', '-1']):
            with self.subTest(argv=argv):
                self.assertEqual(teleop.main(argv, write=lambda t: None, keys=None), teleop.EXIT_SETUP)

    def test_pixi_task(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'pixi.toml'), encoding='utf-8') as f:
            self.assertIn('teleop = "pixi run --as-is --manifest-path bgslibrary/pixi.toml python -m tools.teleop"',
                          f.read())
