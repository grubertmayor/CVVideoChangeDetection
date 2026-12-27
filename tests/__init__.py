import os

# Must be set before PySide6 creates any QApplication in test modules.
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import atexit  # noqa: E402
import ctypes  # noqa: E402
import faulthandler  # noqa: E402
import logging  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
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
# ... and no test sounds the real alarm (S13)
os.environ['FRAMEGUARD_SILENT_ALARM'] = '1'
atexit.register(shutil.rmtree, _SETTINGS_DIR, True)

# ... and a video reconnect's link probe (S12 R1) never leaves the machine: test URLs name example hosts
import video_reconnect  # noqa: E402
video_reconnect.ALLOW_REMOTE_PROBE = False


log = logging.getLogger('tests')

# -- the watchdog ------------------------------------------------------------------------------------------
# A hung test must end the run. faulthandler prints the stacks and calls _exit(), but on Windows _exit() can hang
# in DLL detach code, so a second watchdog in its own process (tests/_watchdog.py) terminates the run
# WATCHDOG_GRACE_S later with TerminateProcess. Every child process a test starts is in a kill-on-close job, so
# it dies with the run instead of outliving it.
WATCHDOG_GRACE_S = 20
_WATCHDOG_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_watchdog.py')
_watchdog_process = None
_watchdog_broken = False
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


def _kill_children_with_this_process():
    """Put this process (and so every child it starts later) in a job that is killed when this process ends.
    Returns the job handle (kept open for the whole run) or None."""
    if sys.platform != 'win32':
        return None

    class Basic(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', ctypes.c_uint32), ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', ctypes.c_uint32),
                    ('Affinity', ctypes.c_size_t), ('PriorityClass', ctypes.c_uint32),
                    ('SchedulingClass', ctypes.c_uint32)]

    class Io(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ('ReadOperationCount', 'WriteOperationCount',
                                                          'OtherOperationCount', 'ReadTransferCount',
                                                          'WriteTransferCount', 'OtherTransferCount')]

    class Extended(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', Io), ('ProcessMemoryLimit', ctypes.c_size_t),
                    ('JobMemoryLimit', ctypes.c_size_t), ('PeakProcessMemoryUsed', ctypes.c_size_t),
                    ('PeakJobMemoryUsed', ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        log.warning('test watchdog: no job object (error %s): child processes may outlive a killed run',
                    ctypes.get_last_error())
        return None
    info = Extended()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel32.SetInformationJobObject(ctypes.c_void_p(job), JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                             ctypes.byref(info), ctypes.sizeof(info))
            and kernel32.AssignProcessToJobObject(ctypes.c_void_p(job),
                                                  ctypes.c_void_p(kernel32.GetCurrentProcess()))):
        log.warning('test watchdog: the run is not in a kill-on-close job (error %s): child processes may outlive '
                    'a killed run', ctypes.get_last_error())
        kernel32.CloseHandle(ctypes.c_void_p(job))
        return None
    return job


_JOB = _kill_children_with_this_process()


def _watchdog_send(command):
    global _watchdog_process, _watchdog_broken
    if _watchdog_broken:
        return
    try:
        if _watchdog_process is None:
            _watchdog_process = subprocess.Popen([sys.executable, '-I', _WATCHDOG_SCRIPT, str(os.getpid())],
                                         stdin=subprocess.PIPE,
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        _watchdog_process.stdin.write((command + '\n').encode('ascii'))
        _watchdog_process.stdin.flush()
    except OSError as error:
        _watchdog_broken = True                  # faulthandler alone from here on; said once
        log.warning('test watchdog process unavailable: %s', error)


def _end_watchdog_process():
    """At a normal end of the run: EOF tells the watchdog process to end."""
    process = _watchdog_process
    if process is None:
        return
    try:
        process.stdin.close()
        process.wait(5)
    except (OSError, subprocess.TimeoutExpired) as error:
        log.warning('test watchdog process did not end: %s', error)


atexit.register(_end_watchdog_process)


def arm_watchdog(seconds):
    faulthandler.dump_traceback_later(seconds, exit=True)
    _watchdog_send('arm {}'.format(seconds + WATCHDOG_GRACE_S))


def disarm_watchdog():
    faulthandler.cancel_dump_traceback_later()
    _watchdog_send('off')


def _end_qt():
    """Windows that tests left alive go in an orderly way, the application last. Without it PySide destroys what is left when
    Python closes, in the order of a hash table, and the process died after «OK» now and then."""
    widgets = sys.modules.get('PySide6.QtWidgets')
    if widgets is None or widgets.QApplication.instance() is None:
        return
    import gc
    import shiboken6
    arm_watchdog(WatchdogTestCase.WATCHDOG_SECONDS)
    try:
        for thread in threading.enumerate():
            if thread.name == 'gstreamer-probe':     # in the middle of an import: Python must not close under it
                thread.join(20)
        gc.collect()                                 # windows held only by their own lambdas
        for window in widgets.QApplication.topLevelWidgets():
            if shiboken6.isValid(window) and window.parent() is None:
                shiboken6.delete(window)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        widgets.QApplication.instance().shutdown()
    finally:
        disarm_watchdog()


# atexit runs the last one first: this one has to be registered after PySide's own, which its import registers
from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
atexit.register(_end_qt)


def open_real_store():
    """The user's real store, opened only to read it (the guard below)."""
    from PySide6.QtCore import QSettings
    return QSettings('CVVideoChangeDetection', 'Frameguard')


def real_store_fingerprint():
    store = open_real_store()
    store.sync()
    return tuple(sorted((key, repr(store.value(key))) for key in store.allKeys()))


def forget_algorithm():
    """The last chosen algorithm is remembered at once (S13 U7): a test must not start with another test's choice."""
    path = os.environ.get('FRAMEGUARD_SETTINGS_FILE')
    if path and os.path.exists(path):
        from PySide6.QtCore import QSettings
        store = QSettings(path, QSettings.Format.IniFormat)
        if store.contains('algorithm'):
            store.remove('algorithm')
            store.sync()


class WatchdogTestCase(unittest.TestCase):
    """Abort a hung test with a Python stack trace instead of blocking forever."""

    WATCHDOG_SECONDS = 90

    def setUp(self):
        super().setUp()
        arm_watchdog(self.WATCHDOG_SECONDS)

    def tearDown(self):
        # a fresh deadline for tearDown and the cleanups (closing windows, stopping processes): they hang too
        arm_watchdog(self.WATCHDOG_SECONDS)
        super().tearDown()

    def run(self, result=None):
        # Subclasses may override setUp/tearDown without calling super(); arm
        # the watchdog around run() as well so every test is always covered.
        # The real settings store must be the same after the test: a cleanup registered first
        # runs last, after the test's own cleanups, and its failure is reported as the test's.
        # (A user editing settings in a running app at the same moment fails it as well.)
        before = real_store_fingerprint()
        self.addCleanup(self._assert_real_store_unchanged, before)
        forget_algorithm()
        arm_watchdog(self.WATCHDOG_SECONDS)
        try:
            return super().run(result)
        finally:
            disarm_watchdog()

    def _assert_real_store_unchanged(self, before):
        after = real_store_fingerprint()
        if after != before:
            changed = sorted({key for key, _value in set(before) ^ set(after)})
            raise AssertionError('the test wrote to the real settings store: {}'.format(changed))
