"""S10 U4: one program per robot on this PC. The console teleop and the window's robot process take the same lock
(an OS file lock in the robot settings folder, released by the OS when the process ends, even after a crash), so a
second one learns that the robot is already driven from here and asks before it sends anything.

    lock = RunLock('robot2')          # a profile name, or the connection text
    if not lock.acquire():
        print(lock.holder)            # 'teleop (pid 1234)': who holds it, as written by that process
    lock.release()
"""
import logging
import os
import re

from robot.settings import default_robot_settings_dir

log = logging.getLogger(__name__)

if os.name == 'nt':
    import msvcrt

    def _lock(f):
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(f):
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(f):
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def lock_name(key):
    """A file name for the key: letters, digits, '-', '_', '.'; the rest becomes '_' (an address stays private: the
    lock folder is the user's own)."""
    return re.sub(r'[^\w.-]+', '_', str(key or 'robot')).strip('._')[:80] or 'robot'


class RunLock:
    def __init__(self, key, who='teleop', folder=None):
        self.key = key
        self.who = who
        self.folder = folder or os.path.join(default_robot_settings_dir(), 'locks')
        self.path = os.path.join(self.folder, lock_name(key) + '.lock')
        self._file = None
        self.holder = None                    # the other process' note when acquire() failed

    @property
    def held(self):
        """Unlike acquire()'s fail-open result, this requires a real OS lock."""
        return self._file is not None

    def acquire(self):
        """True: this process drives the robot; False: another one does (self.holder says who). An OS error
        (no folder, no rights) is logged and counts as free: the lock is a warning, never a reason not to stop."""
        if self._file is not None:
            return True
        try:
            os.makedirs(self.folder, exist_ok=True)
            f = open(self.path, 'a+b')
        except OSError as error:
            log.warning('robot run lock %s not taken: %s', self.path, error)
            return True
        try:
            f.seek(0)
            _lock(f)
        except OSError:
            try:
                f.seek(1)
                self.holder = f.read(200).decode('utf-8', 'replace').strip() or 'інша програма'
            except OSError:
                self.holder = 'інша програма'
            f.close()
            return False
        try:
            f.seek(1)
            f.truncate()
            f.write(' {} (pid {})'.format(self.who, os.getpid()).encode('utf-8'))
            f.flush()
        except OSError as error:
            log.warning('robot run lock note not written: %s', error)
        self._file = f
        return True

    def release(self):
        f, self._file = self._file, None
        if f is None:
            return
        try:
            _unlock(f)
        except OSError as error:
            log.warning('robot run lock not released: %s', error)
        finally:
            f.close()
