"""S10 U4: the window's end of the robot process (robot.teleop_process). Qt-free: a reader thread queues the process'
events, the window takes them with poll() on its timer.

    client = RobotClient(['tcp_client', '127.0.0.1', '5762', '--journal']).start()
    client.send('stop', source='Екран: кнопка СТОП')
    for event in client.poll(): ...
    client.stop()                  # quit (neutral x3, no disarm), then terminate if it does not end

stderr of the process goes to a temporary file (a pipe nobody reads could fill and stall it); its last lines come
with the exit event when the process ends by itself.
"""
import collections
import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading

from robot import privacy

log = logging.getLogger(__name__)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CREATE_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0
# S10 U10: the control loop above the window's priority. Measured (3 cameras, SuBSENSE 320, HUD, recording; 6 windows
# of 10 s): normal priority send period p50 40.2-42.1, p95 66-97, max 88-316 ms; ABOVE_NORMAL p50 40.0-40.1,
# p95 42-49, max 46-198 ms (target 40 ms at 25 Hz). The window, the detector and the cameras keep NORMAL.
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000 if sys.platform == 'win32' else 0
KILL_WAIT_S = 1.0              # after terminate, then after kill: never an unbounded wait
QUIT_WAIT_S = 3.0              # Teleop.close() takes 0.5 s; the summary and the journal file a little more


def end_process(process, wait_s=KILL_WAIT_S):
    """terminate, wait at most ``wait_s``, kill, wait at most ``wait_s`` again. True when it ended."""
    for end in (process.terminate, process.kill):
        try:
            end()
        except OSError as error:                 # already gone
            log.warning('process %s not ended: %s', process.pid, error)
        try:
            process.wait(wait_s)
            return True
        except subprocess.TimeoutExpired:
            continue
    log.warning('process %s still running after kill', process.pid)
    return False


class RobotClient:
    def __init__(self, argv, popen=None, module='robot.teleop_process', joy_ready=None):
        self.argv = list(argv)
        self._joy_ready = joy_ready
        self.module = module
        self._popen = popen or (lambda *a, **k: subprocess.Popen(*a, **k))
        self.process = None
        self._events = queue.Queue()
        self._stderr = None
        self._lock = threading.Lock()
        self.exit_code = None
        self.last_status = None

    def start(self):
        env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
        self._stderr = tempfile.TemporaryFile()
        try:
            self.process = self._popen([sys.executable, '-m', self.module] + self.argv, cwd=ROOT,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr,
                                       creationflags=CREATE_NO_WINDOW | ABOVE_NORMAL_PRIORITY_CLASS, env=env)
        except OSError as error:
            self._close_stderr()
            raise RuntimeError('процес керування не запустився: {}'.format(error)) from error
        threading.Thread(target=self._read, name='robot-client-read', daemon=True).start()
        return self

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None

    def _read(self):
        stream = self.process.stdout
        exited = False
        try:
            for raw in stream:
                try:
                    event = json.loads(raw.decode('utf-8', 'replace'))
                except ValueError:
                    continue
                if event.get('ev') == 'exit':
                    exited = True
                self._events.put(event)
                if event.get('ev') in ('joy', 'camera_swap') and self._joy_ready is not None:
                    self._joy_ready()   # wake the GUI; the queue still owns ordering and delivery
        except (OSError, ValueError) as error:
            log.warning('robot process output unreadable: %s', error)
        finally:
            code = self.process.wait()
            try:
                stream.close()
            except OSError as error:
                log.warning('robot process output not closed: %s', error)
            if not exited:
                self._events.put({'ev': 'exit', 'code': code, 'summary': self._stderr_tail()})

    def _stderr_tail(self, lines=5):
        tail = collections.deque(maxlen=lines)
        try:
            self._stderr.seek(0)
            for line in self._stderr.read().decode('utf-8', 'replace').splitlines():
                if line.strip():
                    tail.append(privacy.mask(line.strip()))
        except (OSError, ValueError, AttributeError) as error:
            log.warning('robot process stderr unreadable: %s', error)
        return list(tail)

    def send(self, cmd, **fields):
        """False when the process is gone (the command is not sent)."""
        if not self.running:
            return False
        data = (json.dumps(dict(fields, cmd=cmd), ensure_ascii=False) + '\n').encode('utf-8')
        with self._lock:
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
                return True
            except (OSError, ValueError) as error:
                log.warning('robot process command %s not sent: %s', cmd, error)
                return False

    def poll(self, limit=500):
        events = []
        while len(events) < limit:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            if event.get('ev') == 'status':
                self.last_status = event
            elif event.get('ev') == 'exit':
                self.exit_code = event.get('code')
            events.append(event)
        return events

    def stop(self, wait_s=QUIT_WAIT_S):
        """quit, then close stdin (the process quits on it too), then terminate if it is still there."""
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            self.send('quit')
            try:
                process.stdin.close()
            except OSError as error:
                log.warning('robot process stdin not closed: %s', error)
            try:
                process.wait(wait_s)
            except subprocess.TimeoutExpired:
                log.warning('robot process did not quit in %.0f s: terminated', wait_s)
                end_process(process, KILL_WAIT_S)
        self._close_stderr()

    def _close_stderr(self):
        if self._stderr is not None:
            try:
                self._stderr.close()
            except OSError as error:
                log.warning('robot process stderr not closed: %s', error)
            self._stderr = None
