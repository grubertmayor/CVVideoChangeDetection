"""S16: a test process ends with the code of its tests. Windows that were still alive when Python closed were destroyed by
PySide in the order of a hash table: about every second run of some modules died after «OK» (0xc0000005, 0xc0000409)."""
import os
import subprocess
import sys
import unittest

from tests import WatchdogTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# registered before the handler of ``tests`` and after PySide's: runs between the two
CHILD = """
import atexit
import mkl_compat
import shiboken6
from PySide6.QtWidgets import QApplication, QTableWidget, QVBoxLayout, QWidget

def look():
    print('app', QApplication.instance() is not None, 'windows', sum(map(shiboken6.isValid, windows)))
atexit.register(look)
import tests

app = QApplication([])
windows = [QWidget() for _ in range(3)]
for window in windows:
    window.table = QTableWidget(2, 2)
    QVBoxLayout(window).addWidget(window.table)
    window.itself = window                       # as a lambda connected to a button: only the collector frees it
{}
"""


def run_child(extra=''):
    return subprocess.run([sys.executable, '-c', CHILD.format(extra)], cwd=ROOT, capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=60)


class QtEndTests(WatchdogTestCase):
    def test_windows_left_by_a_test_are_gone_before_python_closes(self):
        result = run_child()
        self.assertEqual(result.stdout.strip(), 'app False windows 0', result.stderr[-2000:])
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])

    def test_a_failed_run_keeps_its_exit_code(self):
        result = run_child('raise SystemExit(5)')
        self.assertEqual((result.returncode, result.stdout.strip()), (5, 'app False windows 0'), result.stderr[-2000:])

    def test_a_process_without_windows_ends_as_before(self):
        result = subprocess.run([sys.executable, '-c', 'import tests; print("done")'], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'done'), result.stderr[-2000:])


if __name__ == '__main__':
    unittest.main()
