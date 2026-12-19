"""S10 U5: a console tool of the robot work run from the window (robot.tool_host in its own process): its lines in a
pane, its questions answered in place («Так» / «Скасувати» or a typed answer), «Зупинити»; and ArgForm, the tool's
own argparse options as controls (every key, the advanced ones behind «Показати розширені»).

    runner = ToolRunner()
    runner.run('robot_setup', ['robot1', '--check'])
    form = ArgForm(parser, skip={'connection'}); form.argv()     # ['--amplitude', '45', '--check']
"""
import argparse
import json
import logging
import sys
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from robot import privacy
from robot.link_loss_audit import confirmed

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
KILL_AFTER_MS = 3000
SHUTDOWN_WAIT_MS = 1500          # the window closes: the tool gets this long for Ctrl+C


def yes_no(prompt):
    """A question the console answers with «так» (anything else = no)."""
    return '«так»' in prompt or 'так»' in prompt


class ToolRunner(QFrame):
    finished = Signal(int)                   # the tool's exit code
    lineAdded = Signal(str)

    def __init__(self, parent=None, journal=None, source='інструмент'):
        super().__init__(parent)
        self.setObjectName('toolRunner')
        self.journal = journal
        self.source = source
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.output = QPlainTextEdit()
        self.output.setObjectName('toolOutput')
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(3000)
        self.output.setMinimumHeight(140)
        layout.addWidget(self.output, 1)
        self.ask_row = QWidget()
        ask = QHBoxLayout(self.ask_row)
        ask.setContentsMargins(0, 0, 0, 0)
        self.prompt = QLabel('')
        self.prompt.setWordWrap(True)
        self.answer = QLineEdit()
        self.answer.setObjectName('toolAnswer')
        self.answer.setPlaceholderText('відповідь')
        self.answer.returnPressed.connect(lambda: self.reply(self.answer.text()))
        self.yes = QPushButton('Так')
        self.yes.setObjectName('primaryButton')
        self.yes.clicked.connect(lambda: self.reply('так'))
        self.send = QPushButton('Відповісти')
        self.send.clicked.connect(lambda: self.reply(self.answer.text()))
        self.no = QPushButton('Скасувати')
        self.no.clicked.connect(lambda: self.reply(''))
        ask.addWidget(self.prompt, 2)
        for widget in (self.answer, self.yes, self.send, self.no):
            ask.addWidget(widget)
        layout.addWidget(self.ask_row)
        self.ask_row.hide()
        row = QHBoxLayout()
        self.state = QLabel('')
        self.state.setObjectName('hintLabel')
        self.stop_button = QPushButton('Зупинити')
        self.stop_button.setToolTip('Зупинити інструмент (як Ctrl+C у консолі: нейтраль, потім тиша).')
        self.stop_button.clicked.connect(lambda _c=False: self.stop())
        self.stop_button.setEnabled(False)
        row.addWidget(self.state, 1)
        row.addWidget(self.stop_button)
        layout.addLayout(row)
        self.process = None
        self._pending = bytearray()
        self.exit_code = None
        self.tool = None

    @property
    def running(self):
        return self.process is not None and self.process.state() != QProcess.ProcessState.NotRunning

    def run(self, tool, argv):
        if self.running:
            return False
        self.tool = tool
        self.exit_code = None
        process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.setWorkingDirectory(str(ROOT))
        env = QProcessEnvironment.systemEnvironment()
        env.insert('PYTHONIOENCODING', 'utf-8')
        env.insert('PYTHONUNBUFFERED', '1')
        process.setProcessEnvironment(env)
        process.readyRead.connect(self._read)
        process.finished.connect(self._finished)
        process.errorOccurred.connect(self._error)
        self.process = process
        self._pending = bytearray()
        shown = ' '.join([tool] + [str(a) for a in argv])
        self._line('▶ pixi run {}'.format(privacy.mask(shown)))
        self.state.setText('виконується…')
        self.stop_button.setEnabled(True)
        process.start(sys.executable, ['-m', 'robot.tool_host', tool] + [str(a) for a in argv])
        return True

    def _line(self, text):
        self.output.appendPlainText(text)
        self.lineAdded.emit(text)

    def _read(self, final=False):
        self._pending.extend(bytes(self.process.readAll()))
        *complete, rest = bytes(self._pending).split(b'\n')
        if final:
            complete.append(rest)
            rest = b''
        self._pending[:] = rest
        for raw in complete:
            text = raw.decode('utf-8', 'replace').rstrip('\r')
            if not text.strip():
                continue
            try:
                event = json.loads(text)
            except ValueError:
                event = {'ev': 'say', 'text': privacy.mask(text)}      # stderr: argparse usage, a traceback
            if not isinstance(event, dict):
                continue
            kind = event.get('ev')
            if kind == 'say':
                self._line(event.get('text', ''))
            elif kind == 'ask':
                self._ask(event.get('prompt', ''))
            elif kind == 'exit':
                self.exit_code = event.get('code')

    def _ask(self, prompt):
        self._line('? ' + prompt)
        self.prompt.setText(prompt)
        simple = yes_no(prompt)
        self.yes.setVisible(simple)
        self.answer.setVisible(not simple)
        self.send.setVisible(not simple)
        self.answer.clear()
        self.ask_row.show()
        (self.yes if simple else self.answer).setFocus()

    def reply(self, text):
        if not self.running or self.ask_row.isHidden():
            return
        self.ask_row.hide()
        self._line('> ' + ('так' if confirmed(text) else text or '(скасовано)'))
        self.process.write((json.dumps({'answer': text}, ensure_ascii=False) + '\n').encode('utf-8'))

    def stop(self):
        """Ctrl+C for the tool (it brings the robot to neutral / trim itself); killed if still running after
        KILL_AFTER_MS. Never blocks the window. Returns True when a tool was running."""
        if not self.running:
            return False
        self.ask_row.hide()
        self._line('■ зупинка')
        self.process.write(b'{"stop": true}\n')
        process = self.process
        QTimer.singleShot(KILL_AFTER_MS, lambda: self._kill(process))
        return True

    def shutdown(self, wait_ms=SHUTDOWN_WAIT_MS, stopped=False):
        """The window closes: Ctrl+C, at most ``wait_ms`` for the tool to end, then kill and at most 1 s more.
        Bounded, so a QProcess is never destroyed while running (its destructor waits up to 30 s)."""
        process = self.process
        if process is None or process.state() == QProcess.ProcessState.NotRunning:
            return True
        if not stopped:
            self.stop()
        if process.waitForFinished(wait_ms):
            return True
        self._kill(process)
        ended = process.waitForFinished(1000)
        if not ended:
            log.warning('tool %s still running after kill', self.tool)
        return ended

    def _kill(self, process):
        if process.state() != QProcess.ProcessState.NotRunning:
            self._line('інструмент не зупинився за {:.0f} с: процес завершено примусово'.format(KILL_AFTER_MS / 1000))
            process.kill()

    def _error(self, _error):
        self._line('інструмент не запущено: {}'.format(self.process.errorString()))

    def _finished(self, code, _status):
        self._read(final=True)
        self.ask_row.hide()
        self.stop_button.setEnabled(False)
        code = self.exit_code if self.exit_code is not None else code
        self.exit_code = code
        self.state.setText('завершено, код {}'.format(code))
        if self.journal is not None:
            from ui.journal_model import INFO, WARNING
            self.journal.add(INFO if code == 0 else WARNING, self.source, '{}: завершено, код {}'.format(
                self.tool, code))
        self.finished.emit(int(code or 0))


# -- the tool's options as controls -------------------------------------------------------------------------------
def _advanced_actions(parser):
    return {id(action): text for action, text in getattr(parser, '_advanced', [])}


class ArgForm(QWidget):
    """Every option of an argparse parser (skip: dests left out, e.g. the connection the page fills itself)."""

    def __init__(self, parser, skip=(), parent=None):
        super().__init__(parent)
        self.setObjectName('argForm')
        self.parser = parser
        self.controls = {}                    # dest -> (action, widget)
        advanced = _advanced_actions(parser)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.basic = QFormLayout()
        layout.addLayout(self.basic)
        self.more = QCheckBox('Показати розширені')
        self.more.setObjectName('showAdvanced')
        self.more.setToolTip('Розширені параметри інструмента (у консолі — --help-advanced).')
        layout.addWidget(self.more)
        self.advanced_box = QWidget()
        self.advanced = QFormLayout(self.advanced_box)
        self.advanced.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.advanced_box)
        self.advanced_box.hide()
        self.more.toggled.connect(self.advanced_box.setVisible)
        for action in parser._actions:
            if (not action.option_strings or action.dest in skip or action.dest == 'help'
                    or isinstance(action, (argparse._HelpAction, argparse._VersionAction))
                    or action.option_strings[0] == '--help-advanced' or type(action).__name__ == '_AdvancedHelp'):
                continue
            text = advanced.get(id(action), action.help if action.help != argparse.SUPPRESS else '') or ''
            widget = self._control(action)
            name = max(action.option_strings, key=len)
            widget.setToolTip('{}: {}'.format(name, text))
            label = QLabel(option_label(name, text))
            label.setToolTip(widget.toolTip())
            (self.advanced if id(action) in advanced else self.basic).addRow(label, widget)
            self.controls[action.dest] = (action, widget)
        if not self.advanced.rowCount():
            self.more.hide()

    @staticmethod
    def _control(action):
        if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
            box = QCheckBox()
            return box
        if action.choices:
            combo = QComboBox()
            combo.addItem('(типово{})'.format(': {}'.format(action.default) if action.default not in (None, '') else ''),
                          None)
            for choice in action.choices:
                combo.addItem(str(choice), str(choice))
            return combo
        edit = QLineEdit()
        if action.default not in (None, '', [], argparse.SUPPRESS):
            edit.setPlaceholderText('типово {}'.format(action.default if not isinstance(action.default, tuple)
                                                       else ','.join(str(x) for x in action.default)))
        if action.nargs == '?':
            edit.setPlaceholderText((edit.placeholderText() + '; «*» — без значення').strip('; '))
        return edit

    def values(self):
        """{dest: value} of the controls the operator set (checkboxes on, texts typed, choices chosen)."""
        out = {}
        for dest, (action, widget) in self.controls.items():
            if isinstance(widget, QCheckBox):
                if widget.isChecked():
                    out[dest] = True
            elif isinstance(widget, QComboBox):
                if widget.currentData() is not None:
                    out[dest] = widget.currentData()
            elif widget.text().strip():
                out[dest] = widget.text().strip()
        return out

    def set_values(self, values):
        for dest, value in (values or {}).items():
            if dest not in self.controls:
                continue
            _action, widget = self.controls[dest]
            if isinstance(widget, QCheckBox):
                widget.setChecked(bool(value))
            elif isinstance(widget, QComboBox):
                widget.setCurrentIndex(max(0, widget.findData(str(value))))
            else:
                widget.setText(str(value))

    def argv(self, values=None):
        return argv_of(self.parser, self.values() if values is None else values)


def option_label(name, help_text, width=48):
    """«частота команд, Гц  --rate»: the start of the option's help (to the first «(», «;» or «:») and its key."""
    head = (help_text or '').replace('NEW.', '').strip()
    for mark in ('(', ';', ':', '. '):
        head = head.split(mark, 1)[0]
    head = head.strip(' .,—-')
    if len(head) > width:
        head = head[:width - 1].rstrip() + '…'
    return '{}  {}'.format(head, name) if head else name


def argv_of(parser, values):
    """The command-line words for {dest: value} (pure: the same words the console takes)."""
    words = []
    by_dest = {a.dest: a for a in parser._actions if a.option_strings}
    for dest, value in values.items():
        action = by_dest.get(dest)
        if action is None:
            continue
        name = max(action.option_strings, key=len)
        if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
            if value:
                words.append(name)
        elif isinstance(action, argparse._AppendAction):
            for item in str(value).split(';'):
                if item.strip():
                    words += [name, item.strip()]
        elif action.nargs == '?' and str(value) == '*':
            words.append(name)
        else:
            words += [name, str(value)]
    return words


def parser_of(tool):
    """The tool's own argparse parser (ui.coverage reads it the same way)."""
    from ui.coverage import tool_parser
    return tool_parser(tool)


def row_widget(*widgets):
    box = QWidget()
    layout = QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    for widget in widgets:
        layout.addWidget(widget)
    layout.addStretch(1)
    return box


__all__ = ['ArgForm', 'ToolRunner', 'argv_of', 'parser_of', 'row_widget', 'yes_no', 'Qt']
