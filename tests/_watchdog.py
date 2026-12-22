"""The test watchdog's second line, in its own process: ends a hung test run for sure.

faulthandler.dump_traceback_later(exit=True) prints the stacks and calls _exit(), but on Windows _exit() runs the
DLL detach of every loaded library and can itself hang (seen: a full run stuck for hours at 0% CPU after
"Timeout (0:01:30)!"). This process gets the deadlines on stdin ("arm SECONDS" / "off") from tests/__init__.py and,
when one passes, terminates the test process with TerminateProcess, which runs no DLL code. The children of the test
process die with it (tests/__init__.py puts the run in a kill-on-close job). EOF on stdin (the test process ended):
this process ends too.

Run as: python -I tests/_watchdog.py PARENT_PID
"""
import ctypes
import queue
import sys
import threading
import time

PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
EXIT_CODE = 3          # what the test run ends with when the watchdog ends it


def terminate(pid):
    if sys.platform != 'win32':
        import os
        import signal
        os.kill(pid, signal.SIGKILL)
        return True
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
    if not handle:
        sys.stderr.write('watchdog: cannot open the test process {}: error {}\n'.format(pid, ctypes.get_last_error()))
        return False
    try:
        return bool(kernel32.TerminateProcess(ctypes.c_void_p(handle), EXIT_CODE))
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def read_commands(stream, commands):
    for line in stream:
        commands.put(line.strip())
    commands.put(None)                  # EOF: the test process is gone


def watch(commands, kill, clock=time.monotonic, poll_s=0.5):
    """Returns 'eof' or 'killed'. ``kill()`` is called once a deadline passes."""
    deadline = None
    while True:
        timeout = poll_s if deadline is None else max(0.0, min(poll_s, deadline - clock()))
        try:
            command = commands.get(timeout=timeout)
        except queue.Empty:
            command = ''
        if command is None:
            return 'eof'
        if command.startswith('arm '):
            deadline = clock() + float(command.split()[1])
        elif command == 'off':
            deadline = None
        if deadline is not None and clock() >= deadline:
            kill()
            return 'killed'


def main(argv):
    pid = int(argv[0])
    commands = queue.Queue()
    threading.Thread(target=read_commands, args=(sys.stdin, commands), daemon=True).start()

    def kill():
        sys.stderr.write('\nwatchdog: the test process {} is still alive after the faulthandler timeout: '
                         'TerminateProcess\n'.format(pid))
        sys.stderr.flush()
        terminate(pid)

    watch(commands, kill)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
