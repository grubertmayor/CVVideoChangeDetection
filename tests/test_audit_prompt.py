"""S6.10.3: the «так» question is visible and editable under continuous telemetry; P and robot_audit share one path.

Root cause of the user's report (robot1, 2026-12-13): tools/teleop.py printed the question once as a journal line
and collected the keys without echoing them, while the status block was redrawn 5 times a second under it and new
journal lines scrolled it away: no input line, nothing typed was visible. A _replan meanwhile (vehicle config read
again) could also replace the P question with the risk question and drop what was typed.
"""
import os
import re
import tempfile
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

LABEL = 'Введіть «так» і Enter (Esc — скасувати): '


class Screen:
    """A small VT console: \\n, \\r, \\b, ESC[K, ESC[nF, ESC[J; enough for tools.teleop.Console."""

    def __init__(self):
        self.rows, self.row, self.col = [''], 0, 0
        self._lock = threading.Lock()

    def write(self, text):
        with self._lock:
            for token in re.findall(r'\x1b\[(\d*)([A-Za-z])|(.)', text, re.S):
                n, cmd, ch = token
                if cmd == 'K':
                    self.rows[self.row] = self.rows[self.row][:self.col]
                elif cmd == 'F':
                    self.row, self.col = max(0, self.row - int(n or 1)), 0
                elif cmd == 'J':
                    self.rows[self.row] = self.rows[self.row][:self.col]
                    del self.rows[self.row + 1:]
                elif ch == '\n':
                    self.row, self.col = self.row + 1, 0
                    if self.row == len(self.rows):
                        self.rows.append('')
                elif ch == '\r':
                    self.col = 0
                elif ch == '\b':
                    self.col = max(0, self.col - 1)
                elif ch:
                    line = self.rows[self.row].ljust(self.col)
                    self.rows[self.row] = line[:self.col] + ch + line[self.col + 1:]
                    self.col += 1

    def last(self):
        with self._lock:
            return self.rows[self.row]

    def text(self):
        with self._lock:
            return '\n'.join(self.rows)


class ConsolePromptTest(WatchdogTestCase):
    def test_input_line_stays_visible_under_continuous_telemetry(self):
        from tools.teleop import Console
        screen = Screen()
        console = Console(screen.write, in_place=True, width=200)
        stop = threading.Event()

        def telemetry():                     # the status block 50 times a second and a journal line now and then
            n = 0
            while not stop.is_set():
                n += 1
                console.block(['LINK CONNECTED {}'.format(n), 'THR +0.00', 'BAT 12.0 V'])
                if n % 7 == 0:
                    console.line('12:00:00.000 [ІНФО] link: подія {}'.format(n))
                time.sleep(0.02)
        thread = threading.Thread(target=telemetry, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(2)))
        time.sleep(0.2)
        console.ask_open(['Зміни параметрів:', '  SERVO1_FUNCTION 51 → 140'], LABEL)
        for typed in ('т', 'та', 'так', 'та', 'так'):        # Backspace in the middle
            console.ask_typed(typed)
            time.sleep(0.1)
            self.assertEqual(screen.last(), LABEL + typed)  # the input line is the last one, with what was typed
        self.assertIn('  SERVO1_FUNCTION 51 → 140', screen.text())
        self.assertIn('подія', screen.text().split('Зміни параметрів:')[1])     # journal lines still shown, above
        console.ask_close('12:00:01.000 результат')
        time.sleep(0.2)
        self.assertIn('LINK CONNECTED', screen.text().split('результат')[1])    # the redraw resumed, below the result

    def test_console_without_cursor_moves_echoes_and_holds_lines(self):
        from tools.teleop import Console
        out = []
        console = Console(out.append, in_place=False)
        console.ask_open(['питання'], LABEL)
        console.line('журнал під час питання')
        console.block(['статус'])
        for typed in ('n', 'nf', 'n', 'nfr'):
            console.ask_typed(typed)
        text = ''.join(out)
        self.assertNotIn('журнал під час питання', text)
        self.assertNotIn('статус', text)
        self.assertTrue(text.endswith(LABEL + 'n' + 'f' + '\b \b' + 'fr'), repr(text))
        console.ask_close()
        self.assertIn('журнал під час питання', ''.join(out))

    def test_confirm_in_both_layouts(self):
        from robot.link_loss_audit import confirmed
        for word in ('так', 'ТАК', ' так ', 'nfr', 'NFR'):
            self.assertTrue(confirmed(word), word)
        for word in ('', 'ні', 'tak', 'yes', 'та'):
            self.assertFalse(confirmed(word), word)


class TeleopPromptTest(WatchdogTestCase):
    """teleop against a no-receiver pass-through robot (robot1's kind): critical audit, the P question."""

    def rig(self):
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        rig = ToolRig(self, '--outputs', 'passthrough', '--no-receiver')
        keys = ScriptedKeys([])
        thread, result = rig.run(keys, '--no-tailscale')
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        self.assertTrue(wait_for(lambda: 'КРИТИЧНО' in rig.text(), 20), rig.text())
        return rig, keys

    def type(self, keys, text):
        for ch in text:
            keys.script.append((0.0, ch))

    def test_p_shows_the_changes_and_an_input_line_then_writes(self):
        rig, keys = self.rig()
        mark = len(rig.text())
        self.type(keys, 'p')
        self.assertTrue(wait_for(lambda: LABEL in rig.text()[mark:], 5), rig.text()[mark:])
        after = rig.text()[mark:]
        self.assertIn('SERVO_RC_FS_MSK 0 → 5', after)
        self.assertIn('Поки питання відкрите, робот стоїть', after)
        self.type(keys, 'nf\x08fr')                        # the Latin layout, one Backspace
        self.assertTrue(wait_for(lambda: rig.text().endswith(LABEL + 'nf\b \bfr'), 5), repr(rig.text()[-200:]))
        self.assertIn(rig.robot.rc_in[1], (0, 1500))        # trim (neutral) at most while the question is open
        self.type(keys, '\r')
        self.assertTrue(wait_for(lambda: 'SERVO_RC_FS_MSK 0 → 5: записано й прочитано назад' in rig.text(), 10),
                        rig.text()[mark:])
        self.assertTrue(wait_for(lambda: 'потім прохідні канали в trim' in rig.text(), 15), rig.text()[mark:])

    def test_esc_and_a_wrong_word_cancel(self):
        rig, keys = self.rig()
        mark = len(rig.text())
        self.type(keys, 'p')
        self.assertTrue(wait_for(lambda: LABEL in rig.text()[mark:], 5))
        self.type(keys, 'та\x1b')
        self.assertTrue(wait_for(lambda: 'скасовано (Esc)' in rig.text(), 5), rig.text()[mark:])
        self.assertTrue(wait_for(lambda: 'нічого не записано' in rig.text(), 5), rig.text()[mark:])
        mark = len(rig.text())
        self.type(keys, 'p')
        self.assertTrue(wait_for(lambda: LABEL in rig.text()[mark:], 5))
        self.type(keys, 'ні\r')
        self.assertTrue(wait_for(lambda: 'нічого не записано' in rig.text()[mark:], 5), rig.text()[mark:])
        self.assertNotIn('записано й прочитано назад', rig.text())

    def test_arm_is_refused_while_the_question_is_open(self):
        from tests.test_control_input import ARM, GUID
        rig, keys = self.rig()
        self.type(keys, 'p')
        self.assertTrue(wait_for(lambda: LABEL in rig.text(), 5))
        rig.fake.set_axis(GUID, ARM, 1.0)                   # SF: ARM
        time.sleep(1.0)
        self.type(keys, '\x1b')
        self.assertTrue(wait_for(lambda: 'спершу дайте відповідь на питання в консолі' in rig.text(), 5),
                        rig.text()[-2000:])


class QuestionLifecycleTest(WatchdogTestCase):
    """review: the question line, the console prompt and the hold change together."""

    def tool(self):
        import types
        from tools.teleop import Console, TeleopTool
        tool = object.__new__(TeleopTool)
        out, holds = [], []
        tool._lock, tool._line, tool._typed = threading.Lock(), None, ''
        tool.console = Console(out.append, in_place=False)
        tool.teleop = types.SimpleNamespace(hold=holds.append, driving=lambda: False,       # S12 B3: not driving
                                            set_deferred_question=lambda _text: None)
        tool._deferred = {}
        return tool, holds

    def test_close_clears_the_line_and_the_hold(self):
        tool, holds = self.tool()
        tool._ask('питання А', lambda a: None)
        with tool._lock:
            tool._close_locked('закрито')
        self.assertIsNone(tool._line)
        self.assertFalse(tool.console.asking)
        self.assertEqual(holds[-1], None)
        tool._ask('питання Б', lambda a: None)          # a later question is asked, not skipped
        self.assertEqual(tool._line[0], 'питання Б')
        self.assertTrue(tool.console.asking)

    def test_an_answer_never_closes_the_next_question(self):
        tool, holds = self.tool()
        answered = threading.Event()
        tool._answer = lambda fn, answer: answered.set()
        tool._ask('питання А', lambda a: None)
        tool._type('\r')
        tool._ask('питання Б', lambda a: None)
        answered.wait(2)
        time.sleep(0.1)
        self.assertEqual(tool._line[0], 'питання Б')
        self.assertTrue(tool.console.asking)
        self.assertNotEqual(holds[-1], None)


class RobotAuditTest(WatchdogTestCase):
    def run_audit(self, robot, folder, *extra, answer='так'):
        from tools import robot_audit
        said, asked = [], []

        def ask(question):
            asked.append(question)
            return answer
        code = robot_audit.main(['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', folder] + list(extra),
                                ask=ask, say=said.append)
        return code, '\n'.join(said), asked

    def robot(self, *args):
        from tests.robot_helpers import start_robot
        robot = start_robot(*args)
        self.addCleanup(robot.stop)
        return robot

    def check_flow(self, robot):
        from tools import robot_audit
        folder = tempfile.mkdtemp()
        code, text, asked = self.run_audit(robot, folder, '--check')
        self.assertEqual(code, robot_audit.EXIT_RISK, text)
        self.assertIn('КРИТИЧНО', text)
        self.assertIn('Радіоприймач: немає', text)
        self.assertIn('--check: нічого не записано', text)
        self.assertEqual(asked, [])                                    # --check never asks, never writes
        code, text, _ = self.run_audit(robot, folder, answer='ні')
        self.assertEqual(code, robot_audit.EXIT_RISK)
        self.assertIn('Скасовано: нічого не записано', text)
        code, text, asked = self.run_audit(robot, folder, answer='так')
        self.assertEqual(asked, [LABEL])
        self.assertEqual(code, robot_audit.EXIT_OK, text)
        self.assertIn('записано й прочитано назад', text)
        self.assertIn('Після зміни:\nАудит обриву зв’язку: безпечно', text)
        code, text, asked = self.run_audit(robot, folder)               # the next run: clean, nothing asked
        self.assertEqual((code, asked), (robot_audit.EXIT_OK, []), text)
        self.assertIn('Змінювати нічого не треба', text)
        return text

    def test_fake_robot(self):
        self.check_flow(self.robot('--outputs', 'passthrough', '--no-receiver'))

    def test_robot1_replica_parameters(self):
        from robot.vehicle_config import load_param_file
        params = load_param_file(os.path.join('tools', 'sim', 'robot1_replica.parm'))
        args = ['--outputs', 'passthrough', '--no-receiver']
        for name, value in params.items():
            args += ['--param', '{}={:g}'.format(name, value)]
        self.check_flow(self.robot(*args))

    def test_no_console_input_cancels(self):
        # review: stdin closed / Ctrl+C at the question -> nothing written, exit 1, no traceback
        from tools import robot_audit
        robot = self.robot('--outputs', 'passthrough', '--no-receiver')
        for error in (EOFError, KeyboardInterrupt):
            said = []

            def ask(question):
                raise error()
            code = robot_audit.main(['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', tempfile.mkdtemp()],
                                    ask=ask, say=said.append)
            self.assertEqual(code, robot_audit.EXIT_RISK)
            self.assertIn('Скасовано: нічого не записано.', said)

    def test_p_and_robot_audit_show_the_same_changes(self):
        from robot import link_loss_audit as loss_audit
        from tools import robot_audit
        self.assertIs(robot_audit.loss_audit.fix_text, loss_audit.fix_text)
        self.assertIs(robot_audit.loss_audit.apply_fix, loss_audit.apply_fix)
