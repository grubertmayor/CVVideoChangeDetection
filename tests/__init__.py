import os

# Must be set before PySide6 creates any QApplication in test modules.
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import faulthandler  # noqa: E402
import unittest  # noqa: E402

import mkl_compat  # noqa: E402,F401  (must precede numpy import in test modules)


class WatchdogTestCase(unittest.TestCase):
    """Abort a hung test with a Python stack trace instead of blocking forever."""

    WATCHDOG_SECONDS = 90

    def setUp(self):
        super().setUp()
        faulthandler.dump_traceback_later(self.WATCHDOG_SECONDS, exit=True)

    def tearDown(self):
        faulthandler.cancel_dump_traceback_later()
        super().tearDown()

    def run(self, result=None):
        # Subclasses may override setUp/tearDown without calling super(); arm
        # the watchdog around run() as well so every test is always covered.
        faulthandler.dump_traceback_later(self.WATCHDOG_SECONDS, exit=True)
        try:
            return super().run(result)
        finally:
            faulthandler.cancel_dump_traceback_later()
