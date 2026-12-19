import os

# Must be set before PySide6 creates any QApplication in test modules.
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import atexit  # noqa: E402
import faulthandler  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402

import mkl_compat  # noqa: E402,F401  (must precede numpy import in test modules)

# Every settings store the app opens during tests is this throw-away INI file, never the
# user's real store (the registry on Windows): see app.open_settings_store.
_SETTINGS_DIR = tempfile.mkdtemp(prefix='frameguard_test_settings_')
os.environ['FRAMEGUARD_SETTINGS_FILE'] = os.path.join(_SETTINGS_DIR, 'settings.ini')
# ... and robot settings (joystick mappings) go to a throw-away folder too: robot.settings.default_robot_settings_dir
os.environ['FRAMEGUARD_ROBOT_SETTINGS_DIR'] = os.path.join(_SETTINGS_DIR, 'robot')
# ... and the IP-camera window never takes the system-wide Pause key (S10 U2) unless a test asks for it
os.environ['FRAMEGUARD_GLOBAL_HOTKEY'] = '0'
atexit.register(shutil.rmtree, _SETTINGS_DIR, True)


def open_real_store():
    """The user's real store, opened only to read it (the guard below)."""
    from PySide6.QtCore import QSettings
    return QSettings('CVVideoChangeDetection', 'Frameguard')


def real_store_fingerprint():
    store = open_real_store()
    store.sync()
    return tuple(sorted((key, repr(store.value(key))) for key in store.allKeys()))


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
        # The real settings store must be the same after the test: a cleanup registered first
        # runs last, after the test's own cleanups, and its failure is reported as the test's.
        # (A user editing settings in a running app at the same moment fails it as well.)
        before = real_store_fingerprint()
        self.addCleanup(self._assert_real_store_unchanged, before)
        faulthandler.dump_traceback_later(self.WATCHDOG_SECONDS, exit=True)
        try:
            return super().run(result)
        finally:
            faulthandler.cancel_dump_traceback_later()

    def _assert_real_store_unchanged(self, before):
        after = real_store_fingerprint()
        if after != before:
            changed = sorted({key for key, _value in set(before) ^ set(after)})
            raise AssertionError('the test wrote to the real settings store: {}'.format(changed))
