"""The full suite hung for 2h21m: a window close never returned and the faulthandler _exit() did not end the process.
These tests pin the fixes: the second watchdog really ends a process, children die with the run, every stop at a
window close is bounded, and the Video HUD warns once per change, not every frame."""
import ctypes
import os
import queue
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from tests import _watchdog  # noqa: E402
from ui import robot_client  # noqa: E402
from ui.tool_runner import ToolRunner  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SLEEPER = [sys.executable, '-I', '-c', 'import time; time.sleep(120)']
SYNCHRONIZE = 0x00100000


def wait_gone(pid, seconds):
    """True when process ``pid`` ended within ``seconds`` (Windows: waits on its handle)."""
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return True                                    # no such process any more
    try:
        return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), int(seconds * 1000)) == 0
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


class WatchLogicTests(WatchdogTestCase):
    def test_a_passed_deadline_kills_and_off_or_eof_do_not(self):
        now = [0.0]
        commands = queue.Queue()
        killed = []
        for command in ('arm 5', 'off', 'arm 2'):
            commands.put(command)
        clock = lambda: now[0]                         # noqa: E731

        def get(timeout):
            if commands.empty():
                now[0] += timeout or 0.5
                raise queue.Empty
            return commands.get_nowait()
        fake = Mock(get=get)
        self.assertEqual(_watchdog.watch(fake, lambda: killed.append(now[0]), clock=clock), 'killed')
        self.assertEqual(killed, [2.0])                # the 'arm 5' was switched off; 'arm 2' fired at 2 s
        commands.put('arm 5')
        commands.put(None)
        self.assertEqual(_watchdog.watch(fake, lambda: killed.append('again'), clock=clock), 'eof')
        self.assertEqual(killed, [2.0])


@unittest.skipUnless(sys.platform == 'win32', 'TerminateProcess / job objects')
class WatchdogProcessTests(WatchdogTestCase):
    def test_the_watchdog_process_terminates_a_process_that_does_not_end(self):
        target = subprocess.Popen(SLEEPER)
        self.addCleanup(lambda: target.poll() is None and target.kill())
        dog = subprocess.Popen([sys.executable, '-I', _watchdog.__file__, str(target.pid)], stdin=subprocess.PIPE,
                               stderr=subprocess.PIPE)
        self.addCleanup(lambda: dog.poll() is None and dog.kill())
        self.addCleanup(dog.stderr.close)
        self.addCleanup(dog.stdin.close)
        dog.stdin.write(b'arm 0.5\n')
        dog.stdin.flush()
        self.assertEqual(target.wait(10), _watchdog.EXIT_CODE)
        self.assertEqual(dog.wait(10), 0)
        self.assertIn(b'TerminateProcess', dog.stderr.read())

    def test_the_watchdog_process_ends_with_the_test_process(self):
        dog = subprocess.Popen([sys.executable, '-I', _watchdog.__file__, '1'], stdin=subprocess.PIPE)
        self.addCleanup(lambda: dog.poll() is None and dog.kill())
        dog.stdin.close()                              # EOF: what it sees when the test process is gone
        self.assertEqual(dog.wait(10), 0)

    def test_children_of_a_terminated_run_die_with_it(self):
        # a run that imports the tests package (the kill-on-close job) starts a child, then is terminated
        script = ('import tests, subprocess, sys, time\n'
                  'child = subprocess.Popen({!r})\n'
                  'print(child.pid, flush=True)\n'
                  'time.sleep(120)\n').format(SLEEPER)
        run = subprocess.Popen([sys.executable, '-c', script], cwd=ROOT, stdout=subprocess.PIPE,
                               env=dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        self.addCleanup(lambda: run.poll() is None and run.kill())
        self.addCleanup(run.stdout.close)
        child = int(run.stdout.readline())
        self.assertFalse(wait_gone(child, 0.5))       # alive while the run is
        self.assertTrue(_watchdog.terminate(run.pid))
        self.assertTrue(wait_gone(child, 10), 'the child outlived the terminated run')


class BoundedStopTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_end_process_kills_a_process_that_ignores_terminate(self):
        process = Mock(pid=7)
        process.wait.side_effect = [subprocess.TimeoutExpired('x', 1), None]
        self.assertTrue(robot_client.end_process(process, 0.01))
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()

    def test_end_process_gives_up_instead_of_waiting_forever(self):
        process = Mock(pid=7)
        process.wait.side_effect = subprocess.TimeoutExpired('x', 1)
        with self.assertLogs('ui.robot_client', 'WARNING') as logs:
            self.assertFalse(robot_client.end_process(process, 0.01))
        self.assertIn('still running after kill', '\n'.join(logs.output))

    def test_a_tool_that_ignores_ctrl_c_is_killed_on_shutdown_in_bounded_time(self):
        from PySide6.QtCore import QProcess
        runner = ToolRunner()
        # a "tool" that never reads stdin and never ends: shutdown must not wait for it
        process = QProcess(runner)
        process.start(sys.executable, ['-I', '-c', 'import time; time.sleep(120)'])
        self.assertTrue(process.waitForStarted(10000))
        self.addCleanup(lambda: process.state() != QProcess.ProcessState.NotRunning and process.kill())
        runner.process = process
        runner.tool = 'sleeper'
        started = time.monotonic()
        self.assertTrue(runner.shutdown(wait_ms=300))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(process.state(), QProcess.ProcessState.NotRunning)

    def test_closing_the_window_shuts_the_robot_tools_down(self):
        window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        with patch.object(window.robot_pages, 'shutdown', wraps=window.robot_pages.shutdown) as shutdown, \
                patch.object(window.robot_pages, 'stop_tools') as stop_tools:
            window.close()
            QApplication.processEvents()
        shutdown.assert_called_once_with()
        stop_tools.assert_not_called()                 # the old path only scheduled a kill 3 s later


class ClosedWindowTests(WatchdogTestCase):
    """The suite got slower test by test: every closed test window kept its app-wide key filter and its 16 ms
    refresh timer, so each event and each tick went through all the windows made so far."""

    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_closed_window_leaves_no_filter_and_no_timer_behind(self):
        from PySide6.QtCore import QEvent
        from ui.action_bindings import ActionBindings
        seen = []

        class Spy(ActionBindings):                     # a subclass: Qt calls its override
            def eventFilter(self, obj, event):
                if event.type() == QEvent.Type.User:
                    seen.append(obj)
                return super().eventFilter(obj, event)
        with patch.object(app, 'ActionBindings', Spy):
            window = app.MainWindow(None, None)
        window.show()
        self.assertIsInstance(window.action_bindings, Spy)
        QApplication.sendEvent(window, QEvent(QEvent.Type.User))
        self.assertTrue(seen, 'the spy sees events while the window is open')
        window.close()
        QApplication.processEvents()
        seen.clear()
        QApplication.sendEvent(window, QEvent(QEvent.Type.User))
        self.assertEqual(seen, [])
        for timer in (window.refresh_timer, window.top_bar_timer, window.action_bindings.timer):
            self.assertFalse(timer.isActive())


class RobotHudWindowTests(WatchdogTestCase):
    """test_roi_interaction failed after any main window: the robot HUD, made without a parent and set visible,
    was a 640x480 top-level window over everything and took the mouse moves of the canvas below."""

    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def visible_huds(self):
        return [w for w in QApplication.topLevelWidgets() if w.objectName() == 'robotHud' and w.isVisible()]

    def test_the_robot_hud_is_never_a_window_of_its_own(self):
        window = app.MainWindow(None, None)
        window.show()
        QApplication.processEvents()
        self.assertEqual(self.visible_huds(), [])
        hud = window.robot_ui.hud
        hud.setVisible(True)                           # the operator's choice, no camera yet
        self.assertEqual(self.visible_huds(), [])
        self.assertTrue(hud.wanted)
        window.close()
        QApplication.processEvents()
        self.assertEqual(self.visible_huds(), [])


class HudStateTests(WatchdogTestCase):
    def test_an_empty_state_is_handled_and_warned_once_per_change(self):
        worker = Mock()
        worker.hud_state.return_value = ()            # the hung run: «expected 2, got 0» on every frame
        with self.assertLogs('app', 'INFO') as logs:
            for _ in range(200):
                self.assertIsNone(app.worker_hud_state(worker, 'тест'))
            worker.hud_state.return_value = ('ok', '')
            self.assertEqual(app.worker_hud_state(worker, 'тест'), ('ok', ''))
            self.assertEqual(app.worker_hud_state(worker, 'тест'), ('ok', ''))
            worker.hud_state.return_value = None
            for _ in range(50):
                self.assertIsNone(app.worker_hud_state(worker, 'тест'))
        warnings = [line for line in logs.output if line.startswith('WARNING')]
        self.assertEqual(len(warnings), 2, logs.output)   # one per change: empty, then None
        self.assertEqual(len([line for line in logs.output if 'back' in line]), 1)

    def test_the_hud_of_a_worker_without_state_is_empty(self):
        window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        worker = Mock()
        worker.hud_state.return_value = ()
        window.worker_source_type = 'rtsp'
        self.assertEqual(window._hud_text(worker, 1.0, 1.0, 2.0), '')
        self.assertEqual(app.MainWindow._extra_state_text(worker), '')

    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])


if __name__ == '__main__':
    unittest.main()
