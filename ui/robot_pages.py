"""S10 U5: the seven steps of the Робот tab (Профіль, Зв'язок, Пульт, Безпека обриву, Схема коліс, Функції і кнопки,
Параметри керування). Each page shows what the robot process reports live (RobotController.status) and runs the
console tools of the robot work in their own process (ui.tool_runner): the same code and the same answers as in the
console. Conditional forms send only options for the selected action.

    pages = RobotPages(window)        # window: app.MainWindow (ip_page, journal, robot_ui, cameras)
    pages.set_profile('robot1')       # the top bar's robot
    pages.set_status(status)          # each status of the robot process

Rules of the pages:
- a robot address is shown masked; «👁» shows it on this screen only (never in the journal or a file);
- a tool that moves the wheels or writes the robot's parameters asks first («Так» / «Скасувати»); the stand tests ask
  «Колеса підняті?»;
- while «Підключити робота» drives the robot, the tools that drive it are refused (one program drives a robot); the
  link-loss fix (P) and the stand test (S) then go to the running control process itself;
- Параметри керування are saved in the robot's profile (robot_profiles.json) and used by every later connection,
  console teleop included; a key typed on the console overrides one for that run.
"""
import dataclasses
import json
from html import escape
import logging

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QLineEdit,
    QSpinBox,
    QStackedWidget,
    QFileDialog,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from robot import aux_outputs, privacy
from robot.robot_profiles import ProfileStore, check_name, profile_from_words
from ui.camera_list import CameraListEditor
from robot.secret_arg import by_env
from robot.settings import SERIAL_BAUD_RANGE
from ui import robot_view as view
from ui.journal_model import SOURCE_SCREEN, WARNING
from ui.tool_runner import ArgForm, ToolRunner, parser_of

log = logging.getLogger(__name__)
SOURCE = 'робот'
BUSY = 'робот зараз під керуванням («Підключити робота»): спершу «Відключити робота» — роботом керує одна програма'
NO_PROFILE = 'робота не вибрано: оберіть профіль у Робот → Профіль'
WHEELS_UP = 'Колеса підняті? Робот стоїть на підставці, колеса не торкаються землі, поруч нікого.'
CONTROL_SKIP = ('connection', 'journal', 'record', 'seconds', 'observe_after_quit', 'mapping_dir', 'show_addresses')


def confirm(parent, title, text):
    """«Так» / «Скасувати»; True only for «Так» (Escape, closing = «Скасувати»)."""
    box = QMessageBox(QMessageBox.Icon.Warning, title, text, parent=parent)
    yes = box.addButton('Так', QMessageBox.ButtonRole.AcceptRole)
    no = box.addButton('Скасувати', QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(no)
    box.setEscapeButton(no)
    box.exec()
    return box.clickedButton() is yes


def _value(status, key, fmt='{}', missing='—'):
    value = (status or {}).get(key)
    return missing if value is None or value == '' else fmt.format(value)


class Page(QScrollArea):
    """A step: title, what it is for, the live lines, the buttons, the tool's options, the tool's output."""

    def __init__(self, pages, step, intro):
        super().__init__()
        self.pages = pages
        self.step = step
        self.setWidgetResizable(True)
        self.setObjectName('robotPage_' + step)
        body = QWidget()
        self.setWidget(body)
        self.layout_ = QVBoxLayout(body)
        title = QLabel(view.STEP_TITLES[step])
        title.setObjectName('pageTitle')
        title.setStyleSheet('font-size: 17px; font-weight: 600;')
        self.layout_.addWidget(title)
        text = QLabel(intro)
        text.setWordWrap(True)
        text.setObjectName('hintLabel')
        self.layout_.addWidget(text)
        self.live = QLabel('')
        self.live.setObjectName('robotLive')
        self.live.setWordWrap(True)
        self.live.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.layout_.addWidget(self.live)
        self.buttons = QHBoxLayout()
        self.layout_.addLayout(self.buttons)
        self.buttons2 = QHBoxLayout()
        self.layout_.addLayout(self.buttons2)
        self.forms = {}
        self.runner = ToolRunner(journal=pages.journal, source=SOURCE)
        self.extra = QVBoxLayout()
        self.layout_.addLayout(self.extra)
        self.layout_.addWidget(self.runner, 1)

    def button(self, text, tip, handler, row=1, name=''):
        button = QPushButton(text)
        button.setToolTip(tip)
        if name:
            button.setObjectName(name)
        button.clicked.connect(lambda _c=False: handler())
        (self.buttons if row == 1 else self.buttons2).addWidget(button)
        return button

    def finish_rows(self):
        self.buttons.addStretch(1)
        self.buttons2.addStretch(1)

    def options(self, tool, skip=('connection',), title=None):
        """The tool's own options (every key; the advanced ones behind «Показати розширені»)."""
        try:
            form = ArgForm(parser_of(tool), skip=skip)
        except (ImportError, RuntimeError) as error:       # a tool that cannot load: say why, keep the page
            log.warning('robot page %s: %s options not shown: %s', self.step, tool, error)
            self.extra.addWidget(QLabel('Параметри {} недоступні: {}'.format(tool, error)))
            return None
        box = QGroupBox(title or 'Параметри інструмента {}'.format(tool))
        box.setCheckable(True)
        box.setChecked(False)
        box.setToolTip('Ключі {} так, як у консолі (pixi run {} --help-advanced).'.format(tool, tool))
        inner = QVBoxLayout(box)
        inner.addWidget(form)
        form.setVisible(False)
        box.toggled.connect(form.setVisible)
        self.extra.addWidget(box)
        self.forms[tool] = form
        return form

    def run(self, tool, words, drives=False, with_options=True, env=None):
        """Run the tool for this robot; drives: it moves the wheels or writes parameters (refused while teleop
        drives the robot)."""
        pages = self.pages
        if drives and pages.robot_connected():
            pages.say(BUSY)
            return False
        if self.runner.running:
            pages.say('{}: попередня перевірка ще йде — дочекайтесь або «Зупинити»'.format(view.STEP_TITLES[self.step]))
            return False
        form = self.forms.get(tool) if with_options else None
        argv = list(words) + (form.argv() if form is not None else [])
        privacy.register_arguments(argv)
        pages.journal.operator(SOURCE_SCREEN, '{}: {}'.format(view.STEP_TITLES[self.step], privacy.mask(
            ' '.join([tool] + argv))))
        return self.runner.run(tool, argv, env=env) if env else self.runner.run(tool, argv)

    def set_status(self, status):
        pass


class ConnectionDialog(QDialog):
    """Build explicit robot_profile arguments. Saving never starts a network probe."""
    def __init__(self, parent=None, profile=None):
        super().__init__(parent)
        self.original = profile
        self.setWindowTitle('Редагувати профіль' if profile else 'Створити профіль')
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.name = QLineEdit()
        self.name.setPlaceholderText('До 40 символів — літери, цифри, точка, дефіс або _')
        self.name.setMaxLength(40)
        form.addRow('Назва профілю', self.name)
        self.kind = QComboBox()
        self.kind.addItems(['UDP', 'TCP', 'COM-порт'])
        self.kind.setToolTip('[NEW] Спосіб зв’язку з роботом. UDP (за замовчуванням), TCP або COM-порт.')
        form.addRow('Тип', self.kind)
        stack = QStackedWidget()
        layout.addWidget(stack)

        def fields():
            page = QWidget()
            stack.addWidget(page)
            rows = QFormLayout(page)
            rows.setContentsMargins(0, 0, 0, 0)
            return rows

        def port(default, hint):
            box = QSpinBox()
            box.setRange(1, 65535)
            box.setValue(default)
            box.setToolTip('[NEW] {} Діапазон 1..65535, {} (за замовчуванням).'.format(hint, default))
            return box

        udp = fields()
        self.local_port = port(14550, 'Порт приймання й надсилання на цьому ПК. Має збігатися з портом призначення.')
        self.remote = QLineEdit()
        self.remote.setToolTip('[NEW] IP або ім’я вузла без порту. Порожньо (за замовчуванням), коли робот сам надсилає дані.')
        self.remote_port = port(14550, '[ПРИПУЩЕННЯ] Порт робота або сервера для запиту за відсутності даних.')
        udp.addRow('Порт на цьому ПК', self.local_port)
        udp.addRow("Адреса робота або сервера (необов'язково)", self.remote)
        udp.addRow('Порт адреси', self.remote_port)
        tcp = fields()
        self.tcp_host = QLineEdit()
        self.tcp_host.setToolTip('[NEW] IP або ім’я TCP-сервера без порту. Порожньо (за замовчуванням), потрібно заповнити.')
        self.tcp_port = port(5760, '[ПРИПУЩЕННЯ] Порт TCP-сервера. Вкажіть значення з його налаштувань.')
        tcp.addRow('Адреса', self.tcp_host)
        tcp.addRow('Порт', self.tcp_port)
        serial = fields()
        self.device = QLineEdit()
        self.device.setToolTip('[NEW] Назва послідовного порту, наприклад COM5. Порожньо (за замовчуванням), потрібно заповнити.')
        self.baud = QSpinBox()
        self.baud.setRange(*SERIAL_BAUD_RANGE)
        self.baud.setValue(57600)
        self.baud.setToolTip('[NEW] [ПРИПУЩЕННЯ] Має збігатися зі швидкістю пристрою. '
                             'Діапазон {}..{} бод, 57600 бод (за замовчуванням).'.format(*SERIAL_BAUD_RANGE))
        serial.addRow('Порт', self.device)
        serial.addRow('Швидкість', self.baud)
        self.sysid = QSpinBox()
        self.sysid.setRange(0, 255)
        self.sysid.setToolTip('[NEW] Ідентифікатор робота від 0 до 255. 0 (за замовчуванням) — перший, хто відповість.')
        self.notes = QLineEdit()
        self.notes.setToolTip('[NEW] Примітка до профілю. Порожньо за замовчуванням. Не вводьте паролі.')
        details = QFormLayout()
        details.addRow('Ідентифікатор робота (sysid)', self.sysid)
        details.addRow('Примітка', self.notes)
        layout.addLayout(details)
        self.camera_editor = CameraListEditor()
        self.camera_editor.save_button.hide()
        layout.addWidget(self.camera_editor)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addStretch()
        cancel = QPushButton('Скасувати')
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.save = QPushButton('Зберегти')
        self.save.setDefault(True)
        self.save.clicked.connect(self.accept)
        buttons.addWidget(self.save)
        self.kind.currentIndexChanged.connect(stack.setCurrentIndex)
        self.kind.currentIndexChanged.connect(self._update)
        for field in (self.name, self.remote, self.tcp_host, self.device):
            field.textChanged.connect(self._update)
        if profile:
            self.name.setText(profile.name)
            self.sysid.setValue(profile.sysid)
            self.notes.setText(profile.notes)
            self.camera_editor.set_cameras(profile.cameras)
            if profile.transport == 'serial':
                self.kind.setCurrentIndex(2)
                self.device.setText(profile.host)
                self.baud.setValue(profile.port)
            elif profile.transport == 'tcp_client':
                self.kind.setCurrentIndex(1)
                self.tcp_host.setText(profile.host)
                self.tcp_port.setValue(profile.port)
            else:
                self.local_port.setValue(profile.local_port)
                self.remote.setText(profile.host)
                if profile.port:
                    self.remote_port.setValue(profile.port)
            self.eye = QToolButton()
            self.eye.setText('👁 Показати й змінити підключення')
            self.eye.setCheckable(True)
            self.eye.setToolTip('Показати адреси й порти цього профілю для редагування.')
            self.eye.toggled.connect(stack.setVisible)
            self.eye.toggled.connect(self.kind.setEnabled)
            stack.hide()
            self.kind.setEnabled(False)
            layout.insertWidget(1, self.eye)
        self.initial_words = self.words()
        self._update()
        self.resize(830, 620)

    def accept(self):
        try:
            self.typed_cameras = self.camera_editor.cameras()
            name = self.name.text().strip()
            if self.original and self.words() == self.initial_words:
                profile = dataclasses.replace(self.original, name=name, sysid=self.sysid.value(), notes=self.notes.text())
            else:
                profile = profile_from_words(name, self.words(), self.sysid.value(), self.notes.text())
                if self.original:
                    profile = dataclasses.replace(profile, control=self.original.control, macros=self.original.macros,
                                                  stream_options=self.original.stream_options,
                                                  bind_host=self.original.bind_host if profile.transport == 'udp'
                                                  else profile.bind_host)
            profile.settings()
            if (not self.original or name != self.original.name) and name in ProfileStore().names():
                raise ValueError('профіль «{}» уже є'.format(name))
            self.profile = profile
        except ValueError as error:
            self.camera_editor.error_label.setText(privacy.mask(error))
            return
        super().accept()

    def _update(self):
        self.remote_port.setEnabled(bool(self.remote.text().strip()))
        endpoint = (self.remote, self.tcp_host, self.device)[self.kind.currentIndex()].text().strip()
        valid = (self.kind.currentIndex() == 0 or bool(endpoint)) and len(endpoint.split()) <= 1
        try:
            check_name(self.name.text().strip())
        except ValueError as error:
            self.save.setToolTip(str(error))
            self.save.setEnabled(False)
            return
        self.save.setToolTip('Зберегти профіль без підключення.' if valid else 'Перевірте адресу або назву порту.')
        self.save.setEnabled(valid)

    def words(self):
        if self.kind.currentIndex() == 0:
            words = ['udp', str(self.local_port.value())]
            if self.remote.text().strip():
                words.extend([self.remote.text().strip(), str(self.remote_port.value())])
            return words
        if self.kind.currentIndex() == 1:
            return ['tcp_client', self.tcp_host.text().strip(), str(self.tcp_port.value())]
        return ['serial', self.device.text().strip(), str(self.baud.value())]


class ProfilePage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_PROFILE,
                         'Назва робота замість адреси: усі кроки нижче й «Підключити робота» беруть адресу звідси. '
                         'Адресу показано приховано; «👁» — показати на цьому екрані (не в журналі й не у файлах). '
                         'Камери поточного профілю, зокрема «без робота», — у списку нижче.')
        self.profile_combo = QComboBox()
        self.profile_combo.setObjectName('sessionProfile')
        self.profile_combo.setToolTip('Робот цього сеансу, його камери й параметри. Змінюйте після відключення робота.')
        self.profile_combo.activated.connect(lambda _index: pages.window._ip_profile_chosen(self.profile_combo.currentData()))
        self.layout_.insertWidget(1, self.profile_combo)
        self.eye = QToolButton()
        self.eye.setObjectName('profileEye')
        self.eye.setText('👁 Показати адресу')
        self.eye.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.eye.setCheckable(True)
        self.eye.setToolTip('Показати справжню адресу й порт на цьому екрані (журнал і файли — завжди приховано).')
        self.eye.toggled.connect(lambda _on: self.refresh())
        self.eye.toggled.connect(self.runner.eye.setChecked)
        self.layout_.insertWidget(3, self.eye, 0, Qt.AlignmentFlag.AlignLeft)
        self.runner.eye.hide()
        name = lambda: self.pages.profile           # noqa: E731
        self.button('Визначити підключення знову', 'Знайти tcp / udp / порт ще раз (після зміни мережі); збережене '
                    'замінюється лише після «Так». Консоль: pixi run robot_profile detect НАЗВА',
                    lambda: self.pages.need_profile() and self.run('robot_profile', ['detect', name()]),
                    name='redetectProfile')
        self.button('Що відомо про робота', 'Профіль, ідентифікатор плати, мапінг RC. Консоль: pixi run robot_profile show НАЗВА',
                    lambda: self.pages.need_profile() and self.run('robot_profile', ['show', name()]))
        self.button('Усі профілі', 'Консоль: pixi run robot_profile list', lambda: self.run('robot_profile', ['list']))
        self.button('Створити профіль…', 'Назва та підключення через UDP, TCP або COM-порт. '
                    'Консоль: pixi run robot_profile add НАЗВА udp ПОРТ [АДРЕСА ПОРТ]', self.add, row=2)
        self.button('Редагувати профіль…', 'Назва, підключення, ідентифікатор робота, примітка й камери. '
                    'Схема коліс зберігається.',
                    self.edit, row=2)
        self.button('Видалити…', 'Питає «Так»; мапінг робота лишається. Консоль: pixi run robot_profile remove НАЗВА',
                    self.remove, row=2)
        self.button('Експорт…', 'Профілі у файл; адреси — лише якщо дозволите. Консоль: pixi run robot_profile export ФАЙЛ', self.export,
                    row=2)
        self.button('Імпорт…', 'Профілі з файлу експорту. Консоль: pixi run robot_profile import ФАЙЛ', self.import_, row=2)
        self.finish_rows()
        self.options('robot_profile', skip=('command',))
        self.cameras_slot = QVBoxLayout()
        self.layout_.insertLayout(self.layout_.count() - 1, self.cameras_slot)
        self.runner.finished.connect(lambda _code: self.pages.profiles_changed())

    def set_profiles(self, names, current):
        self.profile_combo.clear()
        self.profile_combo.addItem('без робота, лише камери', '')
        for name in names:
            self.profile_combo.addItem(name, name)
        self.profile_combo.setCurrentIndex(max(0, self.profile_combo.findData(current)))

    def refresh(self):
        name = self.pages.profile
        if not name:
            self.live.setText('Робота не вибрано («без робота»): лише камери. Додайте профіль кнопкою нижче.')
            return
        try:
            profile = ProfileStore().get(name)
        except (KeyError, ValueError) as error:
            self.live.setText('Профіль «{}» не прочитано: {}'.format(name, error))
            return
        lines = ['<b>{}</b>: {}'.format(name, profile.connection(show=self.eye.isChecked())),
                 'sysid: {}'.format(profile.sysid or 'перший, що відповість')]
        if profile.detected:
            lines.append(privacy.mask(profile.detected_text(show=self.eye.isChecked()), show=self.eye.isChecked()))
        if profile.notes:
            lines.append('примітка: ' + escape(privacy.mask(profile.notes, show=self.eye.isChecked())))
        if profile.control:
            lines.append('параметри керування: {}'.format(len(profile.control)))
        self.live.setText('<br>'.join(lines))

    def add(self):
        self._form(None)

    def _video_busy(self, *, importing=False):
        window = self.pages.window
        if window.ip_video_connected() and (importing or window.cameras.profile == self.pages.profile):
            message = 'Спершу натисніть „Відключити відео“'
            self.live.setText(message)
            self.pages.say(message)
            return True
        return False

    def remove(self):
        if self.pages.need_profile() and not self._video_busy():
            self.run('robot_profile', ['remove', self.pages.profile])

    def edit(self):
        if self.pages.need_profile() and not self._video_busy():
            if self.pages.robot_connected():
                self.pages.say(BUSY)
                return
            self._form(self.pages.profile)

    def _form(self, name):
        store = ProfileStore()
        window = self.pages.window
        dialog = None
        try:
            original = store.get(name) if name else None
            dialog = ConnectionDialog(self, original)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            setup = window.cameras.prepare_setup((original or dialog.profile).camera_setup, dialog.typed_cameras)
            profile = dialog.profile.with_camera_setup(setup)
            if not original:
                connection, env = by_env(' '.join(dialog.words()), 'FRAMEGUARD_TOOL_SECRET_1')
                env['FRAMEGUARD_PROFILE_DETAILS'] = json.dumps(dict(notes=profile.notes,
                                                                    cameras=[c.to_json() for c in profile.cameras]))
                self.run('robot_profile', ['add', profile.name, connection, '--sysid', str(profile.sysid)], env=env)
                return
            store.add(profile, previous=original)
            window._fill_start_choices()
            window._ip_profile_chosen(profile.name, renamed=original.name == window.ip_profile)
        except (OSError, KeyError, ValueError) as error:
            self.runner._line('Профіль не збережено: {}'.format(error))
        finally:
            if dialog:
                dialog.deleteLater()

    def export(self):
        path, _filter = QFileDialog.getSaveFileName(self, 'Експорт профілів', 'robot_profiles_export.json',
                                                    'JSON (*.json)')
        if not path:
            return
        words = ['export', path]
        if confirm(self, 'Експорт', 'Записати у файл і справжні адреси та порти роботів (і URL камер)?\n«Так» — '
                   'файл покаже, де роботи: не публікуйте його. «Скасувати» — без адрес.'):
            words.append('--with-addresses')
        self.run('robot_profile', words)

    def import_(self):
        if self._video_busy(importing=True):
            return
        path, _filter = QFileDialog.getOpenFileName(self, 'Імпорт профілів', '', 'JSON (*.json)')
        if path:
            self.run('robot_profile', ['import', path])


def _choices(items):
    combo = QComboBox()
    for text, value in items:
        combo.addItem(text, value)
    return combo


def _action(text, slot, help_text):
    button = QPushButton(text)
    button.setToolTip(help_text)
    button.clicked.connect(lambda _checked=False: slot())
    return button


class StepOptions(ArgForm):
    """Keep the tool's parser, including advanced controls, but send only this step's options."""
    COMMON = {'sysid', 'mapping_dir', 'show_addresses', 'redetect_hint_s'}

    def __init__(self, page, tool, skip):
        super().__init__(parser_of(tool), skip=skip)
        page.forms[tool] = self
        page.extra.addWidget(self)
        self.active = None
        for key, text in {'kind': 'Режим керування', 'import_file': 'Файл імпорту',
                          'export': 'Файл експорту', 'copy_from': 'Профіль або файл'}.items():
            if key in self.controls:
                widget = self.controls[key][1]
                self.basic.labelForField(widget).setText(text)
                if key == 'kind':
                    for value, title in ((None, 'Як на пульті'), ('toggle', 'Перемикач'), ('hold', 'Утримання'),
                                         ('levels', 'Рівні'), ('analog', 'Плавно')):
                        widget.setItemText(widget.findData(value), title)

    def select(self, keys=(), common=True):
        active = set(keys) | (self.COMMON if common else set())
        if active == self.active:
            return
        self.active = active
        for key, (_, widget) in self.controls.items():
            form = self.advanced if self.advanced.indexOf(widget) >= 0 else self.basic
            form.setRowVisible(widget, key in self.active)
        self.setVisible(bool(self.active))

    def values(self):
        return {key: value for key, value in super().values().items() if key in self.active}


class LinkPage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_LINK,
                         "Зв'язок з автопілотом: стан, RTT, втрати, тунель, інші програми керування. «Перевірити "
                         "зв'язок» слухає робота й нічого не надсилає; «MTU шляху» — чи проходять великі пакети "
                         "(відео) тунелем.")
        self.find_button = self.button('Знайти робота', 'Перевірити варіанти підключення поточного профілю. '
                                       'Заміна підключення лише після підтвердження.', self.find)
        self.button("Перевірити зв'язок", 'Сигнал життя, RTT, втрати, хто ще керує (лише слухає). Консоль: pixi run mav_probe НАЗВА',
                    lambda: self.pages.need_profile() and self.run('mav_probe', [self.pages.profile]))
        self.button('Перевірити MTU шляху', 'Найбільший пакет без фрагментації до робота. Консоль: pixi run path_mtu_check НАЗВА',
                    lambda: self.pages.need_profile() and self.run('path_mtu_check', [self.pages.profile]))
        self.finish_rows()
        self.results = QTableWidget(0, 5)
        self.requested_profile = None
        self.results.setHorizontalHeaderLabels(['Варіант', 'Відповідь', 'Робот', 'RTT', 'Пояснення'])
        self.results.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.results.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.results.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.results.setMinimumHeight(160)
        self.results.hide()
        self.extra.addWidget(self.results)
        self.runner.rowsReceived.connect(self._results)
        self.runner.finished.connect(lambda _code: self.pages.profile_page.refresh())
        self.options('mav_probe', title="Параметри перевірки зв'язку")
        self.options('path_mtu_check', skip=('targets',), title='Параметри перевірки MTU')

    def find(self):
        if self.pages.need_profile() and not self.runner.running:
            self.requested_profile = self.pages.profile
            self.run('robot_profile', ['detect', self.pages.profile], drives=True)

    def _results(self, rows):
        if self.requested_profile != self.pages.profile:
            return
        self.results.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, text in enumerate(row):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.results.setItem(index, column, item)
        self.results.show()
        self.results.resizeRowsToContents()

    def run(self, *args, **kwargs):
        if not self.runner.running:
            self.results.hide()
            self.results.setRowCount(0)
        return super().run(*args, **kwargs)

    def set_status(self, s):
        if s is None:
            self.live.setText('Робот не підключений («Підключити робота» у Керуванні): живих даних немає.')
            return
        lines = [view.link_chip(s)[0].lstrip('● '),
                 'RTT p95: {} · втрати: {} · heartbeat: {} · повідомлень/с: {} · підключень: {}'.format(
                     _value(s, 'rtt_p95_ms', '{} мс'), _value(s, 'loss', '{} %'), _value(s, 'hb_age_s', '{} с тому'),
                     _value(s, 'rx_per_s'), _value(s, 'connects')),
                 'тунель: {}'.format(_value(s, 'tunnel', missing='невідомо')),
                 'інші програми керування: {}'.format(', '.join(s.get('foreign') or []) or 'не видно'),
                 'стік → мотор: {}'.format(_value(s, 'motor_delay', missing='ще не виміряно'))]
        if s.get('hint'):
            lines.append('підказка: ' + s['hint'])
        self.live.setText('<br>'.join(lines))


class RemotePage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_REMOTE,
                         'Пульт (TX12 у режимі джойстика): який орган що робить, центр і хід осей, SF = ARM. '
                         'Налаштування пульта зберігаються для цього ПК (за GUID пристрою).')
        self.button('Пристрої', 'Консоль: pixi run joy_probe --list', lambda: self.run('joy_probe', ['--list'], with_options=False))
        self.button('Перевірити (30 с)', 'Показати, що пульт надсилає. Консоль: pixi run joy_probe', lambda: self.run('joy_probe', []))
        self.button('Призначити органи…', 'Рух кожним органом по черзі, потім зберегти. Консоль: pixi run joy_probe --learn',
                    lambda: self.run('joy_probe', ['--learn']))
        self.button('Калібрувати…', 'Центр і хід кожної осі. Консоль: pixi run joy_probe --calibrate',
                    lambda: self.run('joy_probe', ['--calibrate']))
        self.finish_rows()
        self.options('joy_probe')

    def set_status(self, s):
        if s is None:
            self.live.setText('Робот не підключений: стан пульта — кнопкою «Перевірити».')
            return
        self.live.setText('<br>'.join([
            view.remote_chip(s)[0], 'газ: {} · кермо: {} · реверс: {}'.format(
                _value(s, 'throttle'), _value(s, 'steering'), 'так' if s.get('reverse') else 'ні'),
            'згладжування: {}'.format(_value(s, 'smoothing'))]))


class FailsafePage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_FAILSAFE,
                         "Що робить робот, коли зв'язок обірвався: зупиняється, чи їде далі з останньою командою. "
                         "«Виправити» змінює параметри автопілота (дії при обриві): спершу питає.")
        self.action = _choices([('Перевірити без змін', 'check'), ('Переглянути й виправити', 'fix')])
        self.buttons.addWidget(self.action)
        self.options_form = StepOptions(self, 'robot_audit', ('connection', 'check'))
        self.warning = QLabel('Спершу перегляньте перелік змін. Щоб записати параметри, введіть «так» у відповідь '
                              'на запит. Програма не змінює дію при обриві автоматично.')
        self.warning.setWordWrap(True)
        self.check_button = _action('Перевірити (без змін)', self.check, 'Лише аудит. Нічого не записується.')
        self.fix_button = _action('Виправити…', self.fix, 'Переглянути пропозиції перед записом в автопілот.')
        self.fix_button.setObjectName('failsafeFix')
        for widget in (self.warning, self.check_button, self.fix_button):
            self.extra.addWidget(widget)
        self.action.currentIndexChanged.connect(self._fields)
        self._fields()

    def _fields(self):
        fix = self.action.currentData() == 'fix'
        self.options_form.select(common=not (fix and self.pages.robot_connected()))
        self.check_button.setVisible(not fix)
        self.warning.setVisible(fix)
        self.fix_button.setVisible(fix)

    def check(self):
        if self.pages.need_profile():
            self.run('robot_audit', [self.pages.profile, '--check'])

    def fix(self):
        if not self.pages.need_profile():
            return
        if not confirm(self, 'Безпека обриву', 'Змінити параметри автопілота так, щоб обрив зв’язку зупиняв робота?\n'
                       'Перед записом буде показано кожну зміну й запропоновано ввести «так».'):
            return
        if self.pages.robot_connected():
            self.pages.send('fix')                         # the control process: its question becomes a dialog
            return
        self.run('robot_audit', [self.pages.profile], drives=True)

    def set_status(self, s):
        self._fields()
        if s is None or s.get('audit_level') is None:
            self.live.setText('Аудит ще не зроблено: «Перевірити» або «Підключити робота».')
            return
        level = {'safe': '✓ безпечно', 'rearm': '⚠ зупиниться, потім новий ARM', 'critical': '✗ КРИТИЧНО',
                 'unknown': '⚠ невідомо'}.get(s['audit_level'], s['audit_level'])
        lines = [level, _value(s, 'audit_text', missing='')]
        if s.get('audit_receiver'):
            lines.append('з приймачем: ' + s['audit_receiver'])
        if s.get('audit_fix'):
            lines.append('є виправлення: «Виправити…»')
        self.live.setText('<br>'.join(x for x in lines if x))


class WheelsPage(Page):
    CHANNELS = {'throttle': 'Газ', 'steering': 'Кермо', 'left': 'Лівий бік', 'right': 'Правий бік'}

    def __init__(self, pages):
        super().__init__(pages, view.STEP_WHEELS,
                         'Читання параметрів і ручне введення не рухають коліс. Перед перевіркою на підставці '
                         'підніміть колеса над землею.')
        self.button('Показати мапінг', 'Переглянути збережену схему.', lambda: self._stored('--show'))
        self.button('Забути мапінг…', 'Потрібне підтвердження.', lambda: self._stored('--forget'))
        self.transfer = _choices([('Налаштувати схему', ''), ('Копіювати схему з профілю', 'copy_from'),
                                  ('Імпорт із файлу', 'import_file'), ('Експорт до файлу', 'export')])
        self.buttons.addWidget(self.transfer)
        self.finish_rows()
        self.fields = QFormLayout()
        self.extra.addLayout(self.fields)
        self.method = _choices([('З параметрів робота', 'params'), ('Вручну', 'manual'),
                                ('Перевірка на підставці', 'stand')])
        self.fields.addRow('1. Спосіб', self.method)
        self.scheme = _choices([('Газ + кермо', 'direct'), ('Танк (лівий + правий)', 'tank')])
        self.fields.addRow('2. Схема', self.scheme)
        self.channels = {}
        for key, title in self.CHANNELS.items():
            edit = QLineEdit()
            edit.setPlaceholderText('Канал RC або кілька через кому, наприклад 1,3')
            edit.textChanged.connect(self._summary)
            self.fields.addRow(title, edit)
            self.channels[key] = edit
        self.reverse = QLineEdit()
        self.reverse.setPlaceholderText('Номери каналів через кому, якщо потрібен реверс')
        self.reverse.textChanged.connect(self._summary)
        self.fields.addRow('Реверс', self.reverse)
        self.read_button = _action('Зчитати параметри', self.read, 'Показати до трьох варіантів без руху коліс.')
        self.fields.addRow(self.read_button)
        self.candidates = QComboBox()
        self.candidates.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.candidates.setMinimumContentsLength(20)
        self.fields.addRow('2. Схема', self.candidates)
        self.accept_button = _action('Прийняти', self.accept, 'Переглянути підсумок вибраного варіанта.')
        self.fields.addRow(self.accept_button)
        self.stand_button = _action('Перевірити збережену схему…', self.stand, 'Перевірити напрямки по черзі.')
        self.stand_button.setObjectName('standCheck')
        self.wizard_button = _action('Пошук каналів…', self.wizard, 'Визначити ролі каналів із піднятими колесами.')
        self.options_form = StepOptions(self, 'robot_setup', ('connection', 'manual', *self.CHANNELS, 'reverse',
                                                             'from_params', 'check', 'show', 'forget'))
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.save_button = _action('Зберегти', self.save, 'Зберегти схему цього робота без перевірки напрямків.')
        self.save_button.setObjectName('primaryButton')
        self.transfer_button = _action('Виконати', self._transfer, 'Виконати обрану операцію зі схемою.')
        for widget in (self.summary, self.save_button, self.stand_button, self.wizard_button, self.transfer_button):
            self.extra.addWidget(widget)
        self.accepted = None
        self.requested_profile = None
        self.runner.rowsReceived.connect(self._candidates)
        self.runner.finished.connect(self._clear)
        self.method.currentIndexChanged.connect(self._fields)
        self.transfer.currentIndexChanged.connect(self._fields)
        self.scheme.currentIndexChanged.connect(self._fields)
        self.candidates.currentIndexChanged.connect(self._selection)
        self._fields()

    def _stored(self, flag):
        if self.pages.need_profile():
            self.run('robot_setup', [self.pages.profile, flag], with_options=False)

    def _transfer(self):
        key = self.transfer.currentData()
        if not self.options_form.values().get(key):
            self.runner.state.setText('Введіть джерело або шлях до файлу.')
        elif self.pages.need_profile():
            self.run('robot_setup', [self.pages.profile])

    def _fields(self):
        from robot.rc_override import ROLES
        transfer = self.transfer.currentData()
        method = None if transfer else self.method.currentData()
        manual, stand = method == 'manual', method == 'stand'
        self.fields.setRowVisible(self.method, not transfer)
        self.fields.setRowVisible(self.scheme, manual)
        self.fields.setRowVisible(self.reverse, manual)
        for key, edit in self.channels.items():
            self.fields.setRowVisible(edit, manual and key in ROLES[self.scheme.currentData()])
        has_choices = method == 'params' and self.candidates.count() > 0
        self.read_button.setVisible(method == 'params' and not has_choices)
        self.fields.setRowVisible(self.candidates, has_choices)
        self.accept_button.setVisible(has_choices)
        self.stand_button.setVisible(stand)
        self.wizard_button.setVisible(stand)
        self.transfer_button.setVisible(bool(transfer))
        self.summary.setVisible(manual or has_choices)
        self.save_button.setVisible(manual or has_choices)
        if transfer:
            keys = [transfer] + (['with_identity'] if transfer == 'export' else [])
        elif manual:
            keys = ['pwm', 'deadband', 'allow_special']
        elif stand:
            keys = ['channels', 'pulse', 'amplitude', 'rc_arm']
        else:
            keys = []
        self.options_form.select(keys)
        self._summary()

    def read(self):
        if self.pages.need_profile() and not self.runner.running:
            self.requested_profile = self.pages.profile
            if self.run('robot_setup', [self.pages.profile, '--from-params']):
                for widget in (self.method, self.transfer, self.options_form, self.read_button):
                    widget.setEnabled(False)

    def _candidates(self, rows):
        self.candidates.clear()
        for index, (text,) in enumerate(rows, 1):
            self.candidates.addItem('{}. {}'.format(index, text), index)
        self._fields()

    def _selection(self):
        self.accepted = None
        self.candidates.setToolTip(self.candidates.currentText())
        self._summary()

    def accept(self):
        self.accepted = self.candidates.currentData()
        self._summary()

    def _clear(self):
        self.requested_profile = None
        self.candidates.clear()
        for widget in (self.method, self.transfer, self.options_form, self.read_button):
            widget.setEnabled(True)
        self._fields()

    def _manual(self):
        from robot.rc_override import ROLES, manual_mapping
        from tools.robot_setup import channel_list
        scheme = self.scheme.currentData()
        args = ['--manual', scheme]
        roles = {}
        for role in ROLES[scheme]:
            text = self.channels[role].text().strip()
            if not text:
                raise ValueError('Укажіть канал для «{}».'.format(self.CHANNELS[role]))
            try:
                roles[role] = channel_list(text)
            except ValueError:
                raise ValueError('Введіть номери каналів через кому.') from None
            args.extend(['--' + role, text])
        reverse = self.reverse.text().strip()
        if reverse:
            args.extend(['--reverse', reverse])
        try:
            reversed_channels = channel_list(reverse)
        except ValueError:
            raise ValueError('Введіть номери каналів реверсу через кому.') from None
        mapping, _warnings = manual_mapping(scheme, roles, reversed_channels)
        return args, mapping.describe().partition(': ')[2]

    def _summary(self):
        if self.method.currentData() == 'manual':
            try:
                _, description = self._manual()
            except ValueError as error:
                self.save_button.setEnabled(False)
                self.summary.setText('3. Підсумок · {}'.format(error))
                return
            self.save_button.setEnabled(True)
            text = '{} · {}'.format(self.scheme.currentText(), description)
        else:
            self.save_button.setEnabled(self.accepted is not None)
            text = self.candidates.currentText()
            if self.accepted is None:
                text += ' · натисніть «Прийняти»'
        self.summary.setText('3. Підсумок · ' + text)

    def save(self):
        if not self.pages.need_profile():
            return
        if self.method.currentData() == 'manual':
            args, _ = self._manual()
            self.run('robot_setup', [self.pages.profile] + args)
        elif self.requested_profile != self.pages.profile:
            self.runner.state.setText('Вибрано інший профіль. Скасуйте попередній пошук і зчитайте параметри знову.')
        elif self.accepted is not None:
            self.runner.reply('так' if self.accepted == 1 else str(self.accepted))

    def _wheels_up(self):
        return confirm(self, 'Перевірка на підставці', WHEELS_UP)

    def stand(self):
        if not self.pages.need_profile() or not self._wheels_up():
            return
        if self.pages.robot_connected():
            self.pages.send('stand')                       # S of the running control process
            return
        self.run('robot_setup', [self.pages.profile, '--check'], drives=True)

    def wizard(self):
        if self.pages.need_profile() and self._wheels_up():
            self.run('robot_setup', [self.pages.profile], drives=True)

    def set_status(self, s):
        if s is None or s.get('mapping') is None:
            self.live.setText('Мапінг: «Показати мапінг» (або «Підключити робота»).')
            return
        mark = '✓' if s.get('mapping_verified') else '⚠'
        self.live.setText('<br>'.join(x for x in [
            '{} {} ({})'.format(mark, s['mapping'], _value(s, 'mapping_origin', missing='?')),
            'спосіб керування: {}'.format(_value(s, 'method')), _value(s, 'plan_why', missing='')] if x))


class FunctionsPage(Page):
    TRANSFER = ('copy_from', 'import_file', 'export')
    NAMED = ('add', 'show', 'remove', 'check', 'learn')

    def __init__(self, pages):
        super().__init__(pages, view.STEP_FUNCTIONS,
                         'Виберіть дію з функцією робота. Перевірка вмикає вихід лише після підтвердження.')
        self.action = _choices([('Що є на роботі', 'discover'), ('Список', 'list'), ('Показати функцію', 'show'),
                                ('Додати функцію', 'add'), ('Перевірити функцію…', 'check'),
                                ('Кнопка на пульті…', 'learn'), ('Видалити функцію…', 'remove'),
                                ('Скопіювати з профілю', 'copy_from'), ('Імпорт із файлу', 'import_file'),
                                ('Експорт до файлу', 'export')])
        self.fields = QFormLayout()
        self.extra.addLayout(self.fields)
        self.fields.addRow('Дія', self.action)
        self.function_name = QLineEdit()
        self.function_name.setPlaceholderText('Наприклад, лампа')
        self.fields.addRow('Назва функції', self.function_name)
        self.output_type = _choices([('Виберіть вихід', ''), ('Канал RC', 'rc'), ('Сервопривід', 'servo'),
                                     ('Реле', 'relay'), ('Команда MAVLink', 'command')])
        self.fields.addRow('Вихід', self.output_type)
        self.number = QSpinBox()
        self.number_label = QLabel()
        self.fields.addRow(self.number_label, self.number)
        self.pwm = QLineEdit()
        self.pwm.setPlaceholderText('Два або три значення через пробіл, наприклад 1100 1900')
        self.fields.addRow('PWM, мкс', self.pwm)
        self.commands = QLineEdit()
        self.commands.setPlaceholderText('Набір параметрів для кожного стану, наприклад 0,0 1,0')
        self.fields.addRow('Параметри команди', self.commands)
        self.options_form = StepOptions(self, 'robot_aux', ('words',))
        self.execute = _action('', self._run, 'Запустити вибрану дію з видимими параметрами.')
        self.execute.setObjectName('primaryButton')
        self.extra.addWidget(self.execute)
        self.action.currentIndexChanged.connect(self._fields)
        self.output_type.currentIndexChanged.connect(self._output_changed)
        self._fields()
        self.bindings_slot = QVBoxLayout()
        self.layout_.insertLayout(self.layout_.count() - 1, self.bindings_slot)

    def _output_changed(self):
        self.options_form.controls['allow_special'][1].setChecked(False)
        self._fields()
        if self.output_type.currentData():
            self.number.setValue(self.number.minimum())

    def _fields(self):
        action = self.action.currentData()
        adding = action == 'add'
        output = self.output_type.currentData() if adding else ''
        self.fields.setRowVisible(self.function_name, action in self.NAMED)
        self.fields.setRowVisible(self.output_type, adding)
        self.fields.setRowVisible(self.number, bool(output))
        self.fields.setRowVisible(self.pwm, output in ('rc', 'servo'))
        self.fields.setRowVisible(self.commands, output == 'command')
        keys = []
        if output:
            lo, hi = aux_outputs.NUMBER_RANGE[output]
            self.number.setRange(lo - 1, hi)
            self.number.setSpecialValueText('Виберіть номер')
            self.number.setToolTip('Діапазон від {} до {}. Виберіть номер для цієї функції.'.format(lo, hi))
            self.number_label.setText('Номер · ' + self.output_type.currentText())
            keys = ['stop_off', 'not_when_disarmed', 'on_link_loss', 'startup']
            if output in ('rc', 'servo'):
                keys.extend(['kind', 'allow_special'])
        elif action == 'check':
            keys = ['pause']
        elif action in self.TRANSFER:
            keys = [action] + ([] if action == 'export' else ['allow_special'])
        self.options_form.select(keys, common=action != 'learn' and (not adding or bool(output)))
        self.execute.setVisible(not adding or bool(output))
        self.execute.setText(self.action.currentText())

    def _run(self):
        action = self.action.currentData()
        if action != 'learn' and not self.pages.need_profile():
            return
        args = [self.pages.profile]
        options = self.options_form.values()
        if action in self.TRANSFER:
            if not options.get(action):
                self.runner.state.setText('Введіть джерело або шлях до файлу.')
                return
        else:
            args.append(action)
        if action in self.NAMED:
            try:
                name = aux_outputs.check_name(self.function_name.text().strip())
                args.append(name)
                if action == 'add':
                    output = self.output_type.currentData()
                    if self.number.value() == self.number.minimum():
                        self.runner.state.setText('Виберіть номер виходу.')
                        return
                    words = [output, str(self.number.value())]
                    if output in ('rc', 'servo'):
                        words.extend(self.pwm.text().split())
                    elif output == 'command':
                        words.extend(self.commands.text().split())
                    aux_outputs.parse_output(name, words, kind=options.get('kind'))
                    args.extend(words)
            except ValueError as error:
                self.runner.state.setText(privacy.mask(error))
                return
            if action == 'learn':
                self.run('joy_probe', ['--learn-aux', name], with_options=False)
                return
            if action == 'check' and not confirm(self, 'Перевірка функції',
                                                  'Увімкнути «{}» на роботі по черзі в кожному стані?'.format(name)):
                return
        self.run('robot_aux', args, drives=action == 'check')

    def set_status(self, s):
        rows = (s or {}).get('aux_rows') or []
        if not rows:
            self.live.setText('Функцій ще немає (або робот не підключений).')
            return
        self.live.setText('<br>'.join('{}: {}'.format(r.get('name', '?'), r.get('text', r.get('state', '')))
                                      for r in rows))


class ParamsPage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_PARAMS,
                         'Параметри керування цього робота (частота команд, згладжування, ARM, батарея, ...). '
                         'Зберігаються в профілі робота й діють з наступного «Підключити робота» (і в консольному '
                         'керуванні). Ключ, введений у консолі, переважає для того запуску.')
        self.form = None
        try:
            self.form = ArgForm(parser_of('teleop'), skip=CONTROL_SKIP)
            self.form.setObjectName('controlForm')
            self.layout_.insertWidget(self.layout_.count() - 1, self.form)
        except (ImportError, RuntimeError) as error:
            log.warning('control parameters not shown: %s', error)
            self.live.setText('Параметри керування недоступні: {}'.format(error))
        self.save_button = self.button('Зберегти для цього робота', 'Записати в профіль; діє з наступного '
                                       'підключення.', self.save, name='saveControl')
        self.button('Скинути до типових', 'Прибрати збережені параметри цього робота.', self.reset)
        self.finish_rows()
        if self.form is not None:                  # most control keys are the console's advanced ones
            self.form.more.setChecked(True)
            self.layout_.removeWidget(self.form)
            self.layout_.insertWidget(self.layout_.count() - 1, self.form)
        self.runner.hide()
        self.layout_.addStretch(1)

    def load(self):
        if self.form is None:
            return
        for _dest, (_action, widget) in self.form.controls.items():
            if isinstance(widget, QCheckBox):
                widget.setChecked(False)
            elif hasattr(widget, 'setCurrentIndex'):
                widget.setCurrentIndex(0)
            else:
                widget.clear()
        name = self.pages.profile
        if not name:
            self.live.setText('Робота не вибрано: параметри керування зберігаються в профілі робота.')
            return
        try:
            profile = ProfileStore().get(name)
        except (KeyError, ValueError) as error:
            self.live.setText('Профіль «{}» не прочитано: {}'.format(name, error))
            return
        self.form.set_values(dict(profile.control))
        self.live.setText('Збережено для «{}»: {}'.format(name, ', '.join(
            '{}={}'.format(k, v) for k, v in profile.control) or 'нічого (типові значення)'))

    def save(self, values=None):
        if not self.pages.need_profile() or self.form is None:
            return False
        values = self.form.values() if values is None else values
        from tools import teleop
        try:                                  # the same checks as a teleop run (types, choices and ranges)
            teleop.parse_args([self.pages.profile] + self.form.argv(values))
        except SystemExit:
            self.live.setText('Не збережено: значення не підходить (див. підказку параметра; діапазони — як у '
                              'консолі).')
            return False
        store = ProfileStore()
        try:
            profile = store.get(self.pages.profile)
            store.add(dataclasses.replace(profile, control=tuple(sorted(values.items()))), overwrite=True)
        except (KeyError, OSError, ValueError) as error:
            self.live.setText('Не збережено: {}'.format(error))
            return False
        self.pages.journal.operator(SOURCE_SCREEN, 'параметри керування {}: {}'.format(
            self.pages.profile, ', '.join('{}={}'.format(k, v) for k, v in sorted(values.items())) or 'типові'))
        self.load()
        if self.pages.robot_connected():
            self.pages.say('параметри керування — з наступного «Підключити робота»')
        return True

    def reset(self):
        if self.pages.need_profile() and confirm(self, 'Параметри керування', 'Прибрати всі збережені параметри '
                                                 'керування робота «{}»?'.format(self.pages.profile)):
            self.save({})


class RobotPages(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.journal = window.journal
        self.profile = ''
        self.bindings_section = None
        page = window.ip_page
        self.profile_page = ProfilePage(self)
        self.pages = {view.STEP_PROFILE: self.profile_page, view.STEP_LINK: LinkPage(self),
                      view.STEP_REMOTE: RemotePage(self), view.STEP_FAILSAFE: FailsafePage(self),
                      view.STEP_WHEELS: WheelsPage(self), view.STEP_FUNCTIONS: FunctionsPage(self),
                      view.STEP_PARAMS: ParamsPage(self)}
        for step, widget in self.pages.items():
            page.set_robot_page(step, widget)
        self.profile_page.cameras_slot.addWidget(page.camera_editor)

    def attach_bindings(self, section):
        """S10 U6: «Дії програми» and «Макроси» under the robot's functions."""
        self.bindings_section = section
        self.pages[view.STEP_FUNCTIONS].bindings_slot.addWidget(section)

    # -- shared ------------------------------------------------------------------------------------------------
    def robot_connected(self):
        return self.window.robot_ui.controller.client is not None

    def send(self, command, **fields):
        if not self.window.robot_ui.controller.send(command, **fields):
            self.say('робот не відповідає: команду «{}» не надіслано'.format(command))

    def say(self, text):
        self.journal.add(WARNING, SOURCE, text)

    def need_profile(self):
        if not self.profile:
            self.say(NO_PROFILE)
            return False
        return True

    def profiles_changed(self):
        """Refresh the only profile selector after a change to the store."""
        window = self.window
        window._fill_start_choices()
        if self.profile and self.profile not in window._profile_names:
            window._ip_profile_chosen('')
        window._show_session_profile(window.ip_profile)
        self.profile_page.refresh()

    # -- the window's events -----------------------------------------------------------------------------------
    def set_profile(self, profile):
        self.profile = profile or ''
        link = self.pages[view.STEP_LINK]
        if link.requested_profile != self.profile:
            link.results.hide()
        self.profile_page.refresh()
        self.pages[view.STEP_PARAMS].load()
        if self.bindings_section is not None:
            self.bindings_section.refresh()

    def set_status(self, status):
        for step, page in self.pages.items():
            if step != view.STEP_PROFILE:
                page.set_status(status)

    def redetect(self):
        self.window.ip_page.show_robot_step(view.STEP_PROFILE)
        if self.need_profile():
            self.profile_page.run('robot_profile', ['detect', self.profile])

    def stop_tools(self, origin=None, control=None):
        """STOP (Space, СТОП, Pause): every running tool of these pages gets Ctrl+C. True when one ran."""
        stopped = []
        for page in self.pages.values():
            if page.runner.stop():
                stopped.append(page.runner.tool or '?')
        if stopped and origin is not None:
            self.journal.operator(origin, '{} → СТОП ({}: Ctrl+C)'.format(control, ', '.join(stopped)))
        return bool(stopped)

    def shutdown(self):
        """The window closes: every tool gets Ctrl+C at once, then each is waited for (bounded) or killed."""
        runners = [page.runner for page in self.pages.values() if page.runner.running]
        for runner in runners:
            runner.stop()
        return all([runner.shutdown(stopped=True) for runner in runners])
