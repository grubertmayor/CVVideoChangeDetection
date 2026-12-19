"""S10 U3: the app starts tools/relay/srt_gateway for an SRT camera and reads its local RTSP (Qt-free).

    relay = SrtRelay('srt://10.0.0.5:8890?streamid=read:cam', port=8564, name='cam1', latency_ms=400)
    url = relay.start()           # 'rtsp://127.0.0.1:8564/cam1'; raises RelayError (Ukrainian) when it cannot
    relay.poll()                  # None while it runs, else a Ukrainian line for the journal (once)
    relay.stop()

The SRT URL (it may hold a passphrase) goes to the gateway in its environment (robot.secret_arg: the command line
says env:FRAMEGUARD_SRT_SOURCE, which other programs of this user could read); the gateway writes it into a
temporary MediaMTX config that it removes on exit.
"""
import logging
import os
import subprocess
import sys
import tempfile
import time
from collections import deque

from robot import privacy
from robot.secret_arg import by_env

log = logging.getLogger(__name__)
FIRST_PORT = 8564
START_WAIT_S = 1.0               # the gateway exits at once on a bad URL or a missing MediaMTX
CREATE_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_VARIABLE = 'FRAMEGUARD_SRT_SOURCE'


class RelayError(RuntimeError):
    pass


def gateway_command(source, port, name, latency_ms):
    return [sys.executable, '-m', 'tools.relay.srt_gateway', source, '--rtsp-port', str(int(port)),
            '--name', name, '--latency-ms', str(int(latency_ms))]


class SrtRelay:
    def __init__(self, source, port, name, latency_ms=400, popen=None):
        if not source.lower().startswith('srt://'):
            raise RelayError('SRT-шлюз: потрібна адреса srt://…')
        self.source, self.port, self.name, self.latency_ms = source, int(port), name, int(latency_ms)
        self._popen = popen or (lambda *a, **k: subprocess.Popen(*a, **k))
        self.process = None
        self._log = None                 # the gateway's output: a temporary file (a pipe nobody reads could fill)
        self._tail = deque(maxlen=5)
        self._reported = False

    @property
    def local_url(self):
        return 'rtsp://127.0.0.1:{}/{}'.format(self.port, self.name)

    def start(self, wait_s=None):
        wait_s = START_WAIT_S if wait_s is None else wait_s
        if self.process is not None and self.process.poll() is None:
            return self.local_url
        try:
            self._close_log()
            self._log = tempfile.TemporaryFile()
            argument, secret = by_env(self.source, SOURCE_VARIABLE)
            self.process = self._popen(gateway_command(argument, self.port, self.name, self.latency_ms),
                                       cwd=ROOT, stdout=self._log, stderr=subprocess.STDOUT,
                                       creationflags=CREATE_NO_WINDOW, env={**os.environ, **secret})
        except OSError as error:
            raise RelayError('SRT-шлюз не запустився: {}'.format(error)) from error
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline and self.process.poll() is None:
            time.sleep(0.05)
        if self.process.poll() is not None:
            raise RelayError('SRT-шлюз зупинився одразу: {}'.format(self._output() or 'код {}'.format(
                self.process.returncode)))
        self._reported = False
        return self.local_url

    def _output(self):
        if self._log is not None:
            try:
                self._log.seek(0)
                for line in self._log.read().decode('utf-8', 'replace').splitlines():
                    if line.strip():
                        self._tail.append(line.strip())
            except (OSError, ValueError) as error:
                log.warning('SRT gateway output unreadable: %s', error)
        return privacy.mask(' · '.join(self._tail))

    def _close_log(self):
        if self._log is not None:
            try:
                self._log.close()
            except OSError as error:
                log.warning('SRT gateway log not closed: %s', error)
            self._log = None

    def poll(self):
        """None while the gateway runs; once it has stopped, a Ukrainian line for the journal (then None)."""
        if self.process is None or self.process.poll() is None or self._reported:
            return None
        self._reported = True
        return 'SRT-шлюз камери {} зупинився (код {}): {}'.format(self.name, self.process.returncode,
                                                                    self._output() or 'без повідомлення')

    def stop(self, timeout=5.0):
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            self._close_log()
            return
        process.terminate()
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            log.warning('SRT gateway %s did not stop in %.0f s: killed', self.name, timeout)
            process.kill()
            try:
                process.wait(timeout)
            except subprocess.TimeoutExpired:
                log.warning('SRT gateway %s still running after kill', self.name)
        self._close_log()
