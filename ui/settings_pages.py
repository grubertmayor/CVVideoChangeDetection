"""S10 U8: the Налаштування pages beyond Відео / Камери / Вивід.

- the form of a console tool (ToolForm, ui.tool_runner.ArgForm), run in its own process, the result in a dialog. A
  camera address with a password goes to the tool by the environment (robot.secret_arg), never on its command line.
  «Перевірка відео» itself is ui.video_check.
- «Конфіденційність»: show addresses on this screen (the eye buttons start open); journal, logs and files always
  masked.
- «Файли»: open the settings / logs / robot settings folders; what is in logs.
- «Сервіс» (advanced): simulators and test servers (ui.coverage.SERVICE_TOOLS) started as they are, their output in a
  log pane, STOP ends the whole process tree; «Профіль sim» helpers.
"""
import logging
import os
import re
import shlex
import sys

from PySide6.QtCore import QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from robot import privacy
from robot.secret_arg import by_env
from ui.tool_runner import ArgForm, ToolRunner, parser_of

log = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECK_TOOLS = (
    ('video_link_check', 'Повна перевірка потоку камери: кадри, затримка, втрати, ONVIF і MTU (за ключами).'),
    ('rtsp_check', 'Швидка перевірка RTSP: чи відкривається потік і чи йдуть кадри.'),
    ('onvif_read', 'Профілі кодування камери через ONVIF (лише читання).'),
    ('path_mtu_check', 'MTU шляху до адреси (ping з забороною фрагментації).'),
)
POSITIONAL_LABELS = {'url': 'Адреса камери', 'device': 'Камера (ONVIF або RTSP)', 'targets': 'Адреси',
                     'host': 'Адреса'}
SECRET_ENV = 'FRAMEGUARD_TOOL_SECRET_{}'          # one variable per secret field of a run
SECRET_DESTS = {'url', 'device', 'password'}       # values that may hold a password: by the environment only
PRIVACY_KEY = 'privacy/show_addresses'
SIM_PROFILES = (('sim', 'udp_client', '127.0.0.1', 14560, 'fake_robot, udp:14560 (за замовчуванням)'),
                ('sitl', 'tcp_client', '127.0.0.1', 5760, 'ArduPilot Rover SITL (sim_rover, tcp:5760)'))
SERVICE_COMMANDS = {
    # name -> (program, fixed args, what it is)
    'fake_robot': (sys.executable, ['-m', 'tools.fake_robot'], 'Імітація робота MAVLink для перевірки без заліза.'),
    'sim_smoke': (sys.executable, ['-m', 'tools.sim_smoke'], 'Швидка перевірка зв’язку з симулятором.'),
    'lossy_relay': (sys.executable, ['-m', 'tools.sim.lossy_relay'], 'Ретранслятор MAVLink із втратами й затримкою.'),
    'udp_impair_proxy': (sys.executable, ['-m', 'tools.sim.udp_impair_proxy'],
                         'UDP-проксі з поганим зв’язком (втрати, затримки, обриви).'),
    'rtsp_impair_proxy': (sys.executable, ['-m', 'tools.sim.rtsp_impair_proxy'],
                          'RTSP-проксі з поганим зв’язком для відео.'),
    'bench_camera': (sys.executable, ['-m', 'tools.sim.bench_camera'], 'Тестова камера RTSP з годинником у кадрі.'),
    'sim_rover': ('cmd', ['/c', os.path.join('tools', 'sim', 'run_ardupilot_rover.bat')],
                  'Симулятор ArduPilot Rover (SITL).'),
    'sim_rover_wipe': ('cmd', ['/c', os.path.join('tools', 'sim', 'run_ardupilot_rover.bat'), '--wipe'],
                       'Симулятор Rover з чистими параметрами.'),
    'robot_deps': (sys.executable, ['-m', 'pip', 'install', 'pymavlink==2.4.50', 'pysdl2==0.9.17',
                                    'pysdl2-dll==2.32.10', 'av==19.1.0', 'pyserial==3.5'],
                   'Встановити пакети для роботи з роботом.'),
}


def _hint(text):
    label = QLabel(text)
    label.setObjectName('hintLabel')
    label.setWordWrap(True)
    return label


def has_credentials(word):
    """A URL with a user / password in it (rtsp://user:pass@host/...)."""
    return '://' in word and ('@' in word.split('://', 1)[1].split('/', 1)[0]
                              or privacy.CREDENTIALS_SLASH.search(word) is not None
                              or any(pattern.search(word) for pattern in privacy.SECRETS))


HIDDEN = '***'
_PASSWORDS = re.compile(r'(?i)(?<=://)([^\s/@:]*:)(\S+)(?=@)|((?:token|key|password|passphrase|passwd|pwd|secret)=)([^\s&]+)')


def known_passwords(text):
    """[(whose, password)] in order. Whose: the user and the host of the address, or the word before a key=."""
    found = []
    for match in _PASSWORDS.finditer(text):
        if match.group(2):
            whose = match.group(1).lower(), re.match(r'@([^\s/?#]*)', text[match.end():]).group(1).lower()
        else:
            whose = text[:match.start()].split(' ')[-1].lower(), match.group(3).lower()
        found.append((whose, match.group(2) or match.group(4)))
    return found


def hide_passwords(text, known=()):
    """(text with *** for every password, the passwords in order). ``known``: ``known_passwords`` before the edit; a ***
    in the new text is the password of the same user and host. The rest belong together only when there are as many
    of the one as of the other (a host was typed anew), else they stay ***: no password goes to a wrong address (S16 B3)."""
    typed, left = known_passwords(text), list(known)
    passwords = [None if new == HIDDEN else new for _whose, new in typed]
    for index, (whose, _new) in enumerate(typed):
        same = next((item for item in left if item[0] == whose), None)
        if same is not None:                              # also a *** replaced by hand: its old password is of no use any more
            left.remove(same)
            passwords[index] = passwords[index] or same[1]
    open_ones = [index for index, password in enumerate(passwords) if password is None]
    for index, old in zip(open_ones, left if len(left) == len(open_ones) else ()):
        passwords[index] = old[1]

    def hide(match):
        return (match.group(1) or match.group(3)) + HIDDEN
    return _PASSWORDS.sub(hide, text), [HIDDEN if password is None else password for password in passwords]


def with_passwords(text, passwords):
    left = iter(passwords)
    return _PASSWORDS.sub(lambda match: (match.group(1) or match.group(3)) + next(left), text)


def split_words(text):
    """Space-separated words; "quoted words" keep their spaces (Windows rules, so backslashes stay)."""
    try:
        return [w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w for w in shlex.split(text, posix=False)]
    except ValueError:                           # an unmatched quote: plain split, the tool says what is wrong
        return text.split()


def split_secrets(tool, positional, values):
    """(argv, values, env) for a run: positionals first (a list for nargs '+' / '*'); a value that may hold a password
    (url / device / password, or any URL with credentials) goes as env:NAME."""
    env = {}
    words = []
    count = 0

    def secret(value):
        nonlocal count
        count += 1
        argument, extra = by_env(value, SECRET_ENV.format(count))
        env.update(extra)
        return argument
    for dest, value in positional:
        for word in (value if isinstance(value, list) else [value]):
            if word:
                key, sep, value = word.partition('=')
                if key.startswith('--') and sep and has_credentials(value):
                    words.append(key + '=' + secret(value))
                else:
                    words.append(secret(word) if dest in SECRET_DESTS or has_credentials(word) else word)
    plain = {}
    for dest, value in values.items():
        if dest in SECRET_DESTS and isinstance(value, str) and value:
            plain[dest] = secret(value)
        else:
            plain[dest] = value
    return words, plain, env


class ToolDialog(QDialog):
    """A tool's run and its result (the same output as in the console)."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(900, 560)
        layout = QVBoxLayout(self)
        self.runner = ToolRunner(self, source='Налаштування')
        layout.addWidget(self.runner, 1)

    def done(self, result):
        self.runner.shutdown()
        super().done(result)


class ToolForm(QWidget):
    """One console tool: its positional fields, its options (ArgForm), «Запустити» → ToolDialog."""

    def __init__(self, tool, about, parent=None, skip=()):
        super().__init__(parent)
        self.tool = tool
        self.setObjectName('toolForm:' + tool)
        self.parser = parser_of(tool)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.addWidget(_hint('{}  Консоль: pixi run {} …'.format(about, tool)))
        holder = QWidget()
        holder.setObjectName('argForm')            # the tool's own argparse texts (as in ArgForm)
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(holder)
        self.address_box = holder
        self.positional = {}
        self.many = set()                         # positionals of nargs '+' / '*': several words
        for action in self.parser._actions:
            if action.option_strings:
                continue
            edit = QLineEdit()
            edit.setObjectName('{}:{}'.format(tool, action.dest))
            secret = action.dest in SECRET_DESTS or action.nargs in ('+', '*')     # a list may hold a camera URL
            if action.nargs in ('+', '*'):
                self.many.add(action.dest)
            if secret:
                edit.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
            edit.setToolTip('{}{}'.format(action.help or action.dest,
                                          ' Пароль у адресі передається інструменту через змінну оточення, не в '
                                          'командному рядку.' if secret else '')
                            + (' Кілька — через пробіл.' if action.dest in self.many else ''))
            form.addRow(QLabel(POSITIONAL_LABELS.get(action.dest, action.dest)), edit)
            self.positional[action.dest] = edit
        self.options = ArgForm(self.parser, skip=skip)
        layout.addWidget(self.options)
        self.run_button = QPushButton('Запустити')
        self.run_button.setObjectName('{}:run'.format(tool))
        self.run_button.setToolTip('Запустити інструмент в окремому процесі; результат — у вікні.')
        self.run_button.clicked.connect(self.run)
        layout.addWidget(self.run_button)
        layout.addStretch(1)
        self.dialog = None
        self.show_addresses = False

    def command(self):
        positional = [(dest, split_words(edit.text()) if dest in self.many else edit.text().strip())
                      for dest, edit in self.positional.items()]
        words, values, env = split_secrets(self.tool, positional, self.options.values())
        return words + self.options.argv(values), env

    def run(self):
        argv, env = self.command()
        if self.dialog is not None:
            self.dialog.done(0)                  # the previous run ends first: no process outlives its dialog
        self.dialog = ToolDialog('Перевірка: {}'.format(self.tool), self)
        self.dialog.runner.eye.setChecked(self.show_addresses)
        privacy.register_arguments(argv, targets=self.tool == 'path_mtu_check')
        if self.tool == 'onvif_read':
            privacy.register_arguments([self.positional['device'].text()], targets=True)
        self.dialog.runner.run(self.tool, argv, env=env)
        self.dialog.show()
        return self.dialog


class PrivacyPage(QWidget):
    changed = Signal(bool)

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.show_addresses = QCheckBox('Показувати адреси на екрані')
        self.show_addresses.setObjectName('privacy:showAddresses')
        value = store.value(PRIVACY_KEY, False)
        self.show_addresses.setChecked(value if isinstance(value, bool) else str(value).lower() in ('true', '1'))
        self.show_addresses.setToolTip('[NEW] Кнопки «око» (камери, профіль робота) відкриваються самі: адреси й '
                                       'порти видно на цьому екрані. Журнал, логи й файли — завжди без адрес. '
                                       'Вимкнено (за замовчуванням).')
        self.show_addresses.toggled.connect(self._changed)
        layout.addWidget(self.show_addresses)
        masked = QCheckBox('Маскувати пароль RTSP у журналі, логах і файлах')
        masked.setObjectName('privacy:maskPasswords')
        masked.setChecked(True)
        masked.setEnabled(False)
        masked.setToolTip('Завжди увімкнено: пароль камери ніколи не потрапляє в журнал, логи, файли й командні рядки '
                          'дочірніх процесів (його зберігає Windows DPAPI).')
        layout.addWidget(masked)
        layout.addStretch(1)

    def _changed(self, on):
        self.store.setValue(PRIVACY_KEY, bool(on))
        self.changed.emit(bool(on))


FILES_LIMIT = 5000                 # a folder is counted up to this many files (the program folder holds .venv)


def folder_size(path, recursive=True, limit=FILES_LIMIT):
    """(files, bytes, complete): stops at ``limit`` files (complete False)."""
    count = size = 0
    for base, dirs, files in os.walk(path):
        for name in files:
            try:
                size += os.path.getsize(os.path.join(base, name))
                count += 1
            except OSError:
                continue
            if count >= limit:
                return count, size, False
        if not recursive:
            break
    return count, size, True


class FilesPage(QWidget):
    def __init__(self, folders, parent=None, open_url=None):
        """``folders``: [(title, path)] or [(title, path, recursive)]; counted when the page is shown."""
        super().__init__(parent)
        self.folders = folders
        self.open_url = open_url or (lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_hint('Де програма тримає налаштування, журнали, записи поїздок і знімки.'))
        self.list = QListWidget()
        self.list.setObjectName('filesList')
        layout.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.open_button = QPushButton('Відкрити теку')
        self.open_button.setObjectName('files:open')
        self.open_button.setToolTip('Відкрити вибрану теку у Провіднику.')
        self.open_button.clicked.connect(self.open_selected)
        refresh = QPushButton('Оновити')
        refresh.setObjectName('files:refresh')
        refresh.setToolTip('Перерахувати файли.')
        refresh.clicked.connect(self.refresh)
        row.addWidget(self.open_button)
        row.addWidget(refresh)
        row.addStretch(1)
        layout.addLayout(row)
        self._counted = False
        for entry in self.folders:
            self.list.addItem('{}: {}'.format(entry[0], entry[1]))
        self.list.setCurrentRow(0)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._counted:
            self.refresh()

    def refresh(self):
        self._counted = True
        self.list.clear()
        for entry in self.folders:
            title, path = entry[0], entry[1]
            recursive = entry[2] if len(entry) > 2 else True
            count, size, complete = folder_size(path, recursive) if os.path.isdir(path) else (0, 0, True)
            self.list.addItem('{}: {} — файлів {}{}, {:.1f} МБ'.format(title, path, '' if complete else 'понад ',
                                                                       count, size / 1e6))
        self.list.setCurrentRow(0)

    def open_selected(self):
        row = self.list.currentRow()
        if 0 <= row < len(self.folders):
            path = self.folders[row][1]
            os.makedirs(path, exist_ok=True)
            self.open_url(path)


class ServicePage(QWidget):
    """Simulators and test servers, each in its own process; output in the log pane."""
    profile_added = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        from ui.coverage import SERVICE_TOOLS
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_hint('Розширене: симулятори й тестові сервери для перевірки без заліза. Кожен — окремий '
                               'процес; «Зупинити» завершує його разом із дочірніми.'))
        row = QHBoxLayout()
        self.tool = QComboBox()
        self.tool.setObjectName('service:tool')
        for name in SERVICE_TOOLS:
            self.tool.addItem(name, name)
            self.tool.setItemData(self.tool.count() - 1, SERVICE_COMMANDS[name][2], Qt.ItemDataRole.ToolTipRole)
        self.tool.setToolTip('Який інструмент запустити.')
        self.args = QLineEdit()
        self.args.setObjectName('service:args')
        self.args.setPlaceholderText('ключі, як у консолі (напр. --listen udp:14560)')
        self.args.setToolTip('Додаткові ключі інструмента, як у консолі. Для редагування натисніть «око». Пароль в адресі '
                             'після введення показано як ***, інструмент отримує справжній.')
        self._arguments, self._known = '', []            # the passwords from before the edit, until it is finished
        self.args.setReadOnly(True)
        self.args.textChanged.connect(self._edited)
        self.args.editingFinished.connect(self._edit_finished)
        self.eye = QToolButton()
        self.eye.setCheckable(True)
        self.eye.setText('👁 Показати')
        self.eye.setToolTip('Відкрити справжні аргументи для редагування. Пароль лишається прихованим (***); щоб змінити '
                            'його, введіть новий замість ***.')
        self.eye.toggled.connect(self._display_arguments)
        self.start_button = QPushButton('Запустити')
        self.start_button.setObjectName('service:start')
        self.start_button.setToolTip('Запустити вибраний інструмент в окремому процесі.')
        self.start_button.clicked.connect(self.start)
        for widget, stretch in ((self.tool, 0), (self.args, 1), (self.eye, 0), (self.start_button, 0)):
            row.addWidget(widget, stretch)
        layout.addLayout(row)
        self.about = _hint('')
        layout.addWidget(self.about)
        self.tool.currentIndexChanged.connect(self._about)
        self._about()
        self.runner = ToolRunner(self, source='Сервіс')
        self.runner.setObjectName('service:runner')
        self.runner.eye.hide()
        self.eye.toggled.connect(self.runner.eye.setChecked)
        layout.addWidget(self.runner, 1)
        sims = QHBoxLayout()
        self.sim_buttons = {}
        for name, transport, host, port, what in SIM_PROFILES:
            button = QPushButton('Профіль «{}»'.format(name))
            button.setObjectName('service:profile:' + name)
            button.setToolTip('Створити (або оновити) профіль робота «{}»: {} {}:{} — {}.'.format(
                name, transport, host, port, what))
            button.clicked.connect(lambda _c=False, n=name: self.add_sim_profile(n))
            sims.addWidget(button)
            self.sim_buttons[name] = button
        sims.addStretch(1)
        layout.addLayout(sims)

    def _edited(self, text):
        shown, passwords = hide_passwords(text, self._known)
        self._arguments = with_passwords(shown, passwords)
        if not self.eye.isChecked():
            self._edit_finished()

    def _edit_finished(self):
        if HIDDEN not in self._arguments:                    # else the user may still say whose password it is
            self._known = known_passwords(self._arguments)
        self._display_arguments(self.eye.isChecked())

    def _display_arguments(self, show):
        if not show:
            privacy.register_arguments(split_words(self._arguments))
        with QSignalBlocker(self.args):
            self.args.setText(hide_passwords(self._arguments)[0] if show else privacy.mask(self._arguments))
            self.args.setReadOnly(not show)

    def _about(self, *_):
        name = self.tool.currentData()
        self.about.setText('{}  Консоль: pixi run {}'.format(SERVICE_COMMANDS[name][2], name))

    def command(self):
        """(name, program, args, env): a URL with credentials goes as env:NAME (the tools read it with from_env)."""
        name = self.tool.currentData()
        program, fixed, _about = SERVICE_COMMANDS[name]
        arguments = split_words(self._arguments)
        privacy.register_arguments(arguments)
        words, _values, env = split_secrets(name, [('args', arguments)], {})
        return name, program, fixed + words, env

    def start(self):
        if HIDDEN in self._arguments:
            self.runner._line('Не запущено: незрозуміло, який пароль має бути замість ***. Введіть його в адресі ще раз.')
            return False
        name, program, args, env = self.command()
        return self.runner.run_program(name, program, args, env=env, shown_args=split_words(self._arguments))

    def add_sim_profile(self, name):
        """A profile for the simulator; an existing one keeps its cameras, layout, macros and control options
        (only the connection is set). Returns the name, or None when it could not be saved."""
        import dataclasses
        from robot.robot_profiles import ProfileStore, RobotProfile
        _name, transport, host, port, _what = next(p for p in SIM_PROFILES if p[0] == name)
        try:
            store = ProfileStore()
            if name in store.names():
                profile = dataclasses.replace(store.get(name), transport=transport, host=host, port=port)
            else:
                profile = RobotProfile(name, transport, host, port, notes='S10 U8: Налаштування → Сервіс')
            store.add(profile, overwrite=True)
        except (OSError, ValueError) as error:
            log.warning('sim profile %s not saved: %s', name, error)
            self.runner._line('Профіль «{}» не збережено: {}'.format(name, error))
            return None
        self.profile_added.emit(name)
        return name

    def shutdown(self):
        return self.runner.shutdown()
