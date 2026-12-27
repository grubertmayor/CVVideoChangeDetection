"""S10 U5: a console tool of the robot work run for the window, in its own process (never in the window's process:
pybgs holds the GIL there, and a tool's pulses and timers must keep their time).

    python -m robot.tool_host robot_setup robot1 --check          # tools.robot_setup.main(argv, ask=..., say=...)

The tool's own main() runs as on the console; only its say / out (printed lines) and ask (questions) go over a
JSON-lines channel:
  stdout -> the window: {"ev": "say", "text"}, {"ev": "ask", "prompt"}, {"ev": "exit", "code"}; "real" next to a masked
            text or prompt: the same line with its addresses, for the window's eye only (S16 B3), never a password
  stdin  <- the window: {"answer": "так"} for each ask; {"stop": true} = the console's Ctrl+C (KeyboardInterrupt in
            the tool: neutral / trim, then silence, as each tool does on Ctrl+C); the end of stdin is a stop too.
"""
import _thread
import importlib
import inspect
import json
import os
import queue
import sys
import threading

from robot import privacy

TOOLS = ('robot_profile', 'robot_setup', 'robot_audit', 'robot_aux', 'joy_probe', 'mav_probe', 'path_mtu_check',
         'ride_report', 'video_link_check', 'onvif_read', 'rtsp_check')
# these mask their own lines unless --show-addresses: the window gets both kinds (journals and files stay masked)
SHOWS_ADDRESSES = ('robot_profile', 'robot_setup', 'robot_audit', 'robot_aux', 'mav_probe', 'path_mtu_check',
                   'video_link_check', 'onvif_read')


class Channel:
    def __init__(self, stream):
        self.stream = stream
        self._lock = threading.Lock()

    def __call__(self, event):
        with self._lock:
            try:
                self.stream.write(json.dumps(event, ensure_ascii=False, default=str) + '\n')
                self.stream.flush()
            except (OSError, ValueError):
                pass


def _both(key, text):
    masked, real = privacy.for_window(text)
    return {key: masked, 'real': real} if real != masked else {key: masked}


class Printed:
    """sys.stdout of a tool without say=: the lines it prints, on the channel too."""

    def __init__(self, emit):
        self.emit = emit
        self._buffer = ''

    def write(self, text):
        self._buffer += text
        while '\n' in self._buffer:
            line, self._buffer = self._buffer.split('\n', 1)
            self.emit({'ev': 'say', **_both('text', line)})
        return len(text)

    def flush(self):
        pass


def run(tool, argv, emit, answers):
    """tools.<tool>.main(argv) with say / out / ask on the channel; returns its exit code."""
    if tool not in TOOLS:
        emit({'ev': 'say', 'text': 'невідомий інструмент: {}'.format(tool)})
        return 6
    module = importlib.import_module('tools.' + tool)
    parameters = inspect.signature(module.main).parameters

    def say(*parts, **_kwargs):
        emit({'ev': 'say', **_both('text', ' '.join(str(p) for p in parts))})

    def rows(values):
        # Only the child knows every endpoint registered during discovery.
        clean = [[privacy.redact(cell) for cell in row] for row in values]
        emit({'ev': 'rows', 'masked': [[privacy.mask(cell) for cell in row] for row in clean], 'rows': clean})

    def ask(prompt=''):
        emit({'ev': 'ask', **_both('prompt', str(prompt))})
        while True:                           # a timeout: Ctrl+C (interrupt_main) reaches a waiting tool
            try:
                return answers.get(timeout=0.2)
            except queue.Empty:
                continue
    kwargs = {}
    for name in ('say', 'out'):
        if name in parameters:
            kwargs[name] = say
    if 'ask' in parameters:
        kwargs['ask'] = ask
    if 'rows' in parameters:
        kwargs['rows'] = rows
    if tool in SHOWS_ADDRESSES:
        argv = ['--show-addresses'] + list(argv)
    try:
        code = module.main(argv, **kwargs)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 6)
    except KeyboardInterrupt:
        code = 1
    return 0 if code is None else int(code)


def read_commands(stream, answers, interrupt=_thread.interrupt_main):
    """stdin of the window: answers into the queue; a stop (or the end of stdin) interrupts the tool once."""
    stopped = False
    for line in stream:
        try:
            command = json.loads(line)
        except ValueError:
            continue
        if not isinstance(command, dict):
            continue
        if command.get('stop'):
            if not stopped:
                stopped = True
                interrupt()
            answers.put('')
        else:
            answers.put(str(command.get('answer', '')))
    if not stopped:
        interrupt()
    answers.put('')


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    channel_stream = os.fdopen(os.dup(sys.stdout.fileno()), 'w', encoding='utf-8', newline='\n')
    emit = Channel(channel_stream)
    sys.stdout = Printed(emit)
    if not argv:
        emit({'ev': 'exit', 'code': 6})
        return 6
    code = 6
    try:
        answers = queue.Queue()
        threading.Thread(target=read_commands, args=(sys.stdin, answers), daemon=True,
                         name='tool-host-stdin').start()
        code = run(argv[0], argv[1:], emit, answers)
    except KeyboardInterrupt:               # stopped before the tool caught it
        emit({'ev': 'say', 'text': 'зупинено'})
        code = 1
    except Exception as error:              # the window shows why the tool stopped
        emit({'ev': 'say', **_both('text', 'помилка: {}: {}'.format(type(error).__name__, error))})
        code = 1
    finally:
        emit({'ev': 'exit', 'code': code})
    return code


if __name__ == '__main__':
    import mkl_compat  # noqa: F401  (a tool may import numpy)
    privacy.install_masked_errors()
    sys.exit(main())
