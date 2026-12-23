"""S10 U5: the seven steps of the Робот tab (Профіль, Зв'язок, Пульт, Безпека обриву, Схема коліс, Функції і кнопки,
Параметри керування). Each page shows what the robot process reports live (RobotController.status) and runs the
console tools of the robot work in their own process (ui.tool_runner): the same code and the same answers as in the
console, every key reachable (the tool's own options under «Параметри інструмента»).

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
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from robot import privacy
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
                         'Камери робота — у списку нижче (для режиму «без робота» — Налаштування → Камери).')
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
        self.button('Редагувати профіль…', 'Назва, підключення, sysid, примітка й камери. Схема коліс зберігається.',
                    self.edit, row=2)
        self.button('Видалити…', 'Питає «Так»; мапінг робота лишається. Консоль: pixi run robot_profile remove НАЗВА',
                    lambda: self.pages.need_profile() and self.run('robot_profile', ['remove', name()]), row=2)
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

    def edit(self):
        if self.pages.need_profile():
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
            window._ip_profile_chosen(profile.name)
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
        path, _filter = QFileDialog.getOpenFileName(self, 'Імпорт профілів', '', 'JSON (*.json)')
        if path:
            self.run('robot_profile', ['import', path])


class LinkPage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_LINK,
                         "Зв'язок з автопілотом: стан, RTT, втрати, тунель, інші програми керування. «Перевірити "
                         "зв'язок» слухає робота й нічого не надсилає; «MTU шляху» — чи проходять великі пакети "
                         "(відео) тунелем.")
        self.button("Перевірити зв'язок", 'Сигнал життя, RTT, втрати, хто ще керує (лише слухає). Консоль: pixi run mav_probe НАЗВА',
                    lambda: self.pages.need_profile() and self.run('mav_probe', [self.pages.profile]))
        self.button('Перевірити MTU шляху', 'Найбільший пакет без фрагментації до робота. Консоль: pixi run path_mtu_check НАЗВА',
                    lambda: self.pages.need_profile() and self.run('path_mtu_check', [self.pages.profile]))
        self.finish_rows()
        self.options('mav_probe')
        self.options('path_mtu_check', skip=('targets',))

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
        self.button('Перевірити (без змін)', 'Аудит і пропоновані зміни, нічого не пише. Консоль: pixi run robot_audit НАЗВА --check',
                    lambda: self.pages.need_profile() and self.run('robot_audit', [self.pages.profile, '--check']))
        self.fix_button = self.button('Виправити…', 'Як P у консолі: показати зміни, «Так» — записати в автопілот.',
                                      self.fix, name='failsafeFix')
        self.finish_rows()
        self.options('robot_audit')

    def fix(self):
        if not self.pages.need_profile():
            return
        if not confirm(self, 'Безпека обриву', 'Змінити параметри автопілота так, щоб обрив зв’язку зупиняв робота?\n'
                       'Перед записом буде показано кожну зміну й ще раз спитано «Так».'):
            return
        if self.pages.robot_connected():
            self.pages.send('fix')                         # the control process: its question becomes a dialog
            return
        self.run('robot_audit', [self.pages.profile], drives=True)

    def set_status(self, s):
        if s is None or s.get('audit_level') is None:
            self.live.setText('Аудит ще не зроблено: «Перевірити» або «Підключити робота».')
            return
        level = {'safe': '✓ безпечно', 'critical': '✗ КРИТИЧНО', 'unknown': '⚠ невідомо'}.get(s['audit_level'],
                                                                                              s['audit_level'])
        lines = [level, _value(s, 'audit_text', missing='')]
        if s.get('audit_receiver'):
            lines.append('з приймачем: ' + s['audit_receiver'])
        if s.get('audit_fix'):
            lines.append('є виправлення: «Виправити…»')
        self.live.setText('<br>'.join(x for x in lines if x))


class WheelsPage(Page):
    def __init__(self, pages):
        super().__init__(pages, view.STEP_WHEELS,
                         'Який канал RC крутить які колеса. «Із параметрів» читає автопілот і нічого не рухає; '
                         '«Перевірка на підставці» крутить колеса — лише з піднятими колесами.')
        name = lambda: self.pages.profile           # noqa: E731
        self.button('Показати мапінг', 'Консоль: pixi run robot_setup НАЗВА --show',
                    lambda: self.pages.need_profile() and self.run('robot_setup', [name(), '--show'],
                                                                   with_options=False))
        self.button('Із параметрів', 'Кандидати з параметрів, колеса не рухаються. Консоль: pixi run robot_setup НАЗВА --from-params',
                    lambda: self.pages.need_profile() and self.run('robot_setup', [name(), '--from-params'],
                                                                   with_options=False))
        self.stand_button = self.button('Перевірка на підставці…', 'Колеса крутяться по черзі; спершу питає '
                                        '«Колеса підняті?». Консоль: S у керуванні або pixi run robot_setup НАЗВА --check', self.stand,
                                        name='standCheck')
        self.button('Пошук каналів…', 'Майстер на підставці — які канали крутять колеса (колеса '
                    'крутяться). Консоль: pixi run robot_setup НАЗВА', self.wizard, row=2)
        self.button('Забути мапінг…', 'Питає «Так». Консоль: pixi run robot_setup НАЗВА --forget',
                    lambda: self.pages.need_profile() and self.run('robot_setup', [name(), '--forget'],
                                                                   with_options=False), row=2)
        self.finish_rows()
        self.options('robot_setup')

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
    def __init__(self, pages):
        super().__init__(pages, view.STEP_FUNCTIONS,
                         'Додаткові функції робота (лампа, сирена, ...): куди кожна йде на цьому роботі, і якою '
                         'кнопкою вмикається. «Перевірити» вмикає функцію на роботі — спершу питає.')
        name = lambda: self.pages.profile           # noqa: E731
        self.button('Що є на роботі', 'Читає параметри, нічого не пише. Консоль: pixi run robot_aux НАЗВА discover',
                    lambda: self.pages.need_profile() and self.run('robot_aux', [name(), 'discover'],
                                                                   with_options=False))
        self.button('Список', 'Консоль: pixi run robot_aux НАЗВА list', lambda: self.pages.need_profile() and self.run(
            'robot_aux', [name(), 'list'], with_options=False))
        self.button('Перевірити функцію…', 'Стани по черзі, «спрацювало?». Консоль: pixi run robot_aux НАЗВА check ФУНКЦІЯ', self.check)
        self.button('Додати функцію…', 'Канал RC, реле, вихід сервоприводу або команда. Консоль: pixi run robot_aux '
                    'НАЗВА add ФУНКЦІЯ rc 9 1100 1900', self.add, row=2)
        self.button('Кнопка на пульті…', 'Яким органом пульта вмикати. Консоль: pixi run joy_probe --learn-aux ФУНКЦІЯ',
                    self.learn, row=2)
        self.finish_rows()
        self.options('robot_aux', skip=('words',))
        self.bindings_slot = QVBoxLayout()                  # U6: the action catalog and its bindings
        self.layout_.insertLayout(self.layout_.count() - 1, self.bindings_slot)

    def _ask_name(self, title):
        name, ok = QInputDialog.getText(self, title, 'Назва функції (наприклад лампа):')
        return name.strip() if ok else ''

    def check(self):
        if not self.pages.need_profile():
            return
        name = self._ask_name('Перевірити функцію')
        if name and confirm(self, 'Перевірка функції', 'Функцію «{}» буде ввімкнено на роботі по черзі в кожному '
                                                         'стані. Продовжити?'.format(name)):
            self.run('robot_aux', [self.pages.profile, 'check', name], drives=True)

    def add(self):
        if not self.pages.need_profile():
            return
        words, ok = QInputDialog.getText(self, 'Додати функцію', 'НАЗВА ВИХІД ... (наприклад «лампа rc 9 1100 1900»):')
        if ok and words.strip():
            self.run('robot_aux', [self.pages.profile, 'add'] + words.split())

    def learn(self):
        name = self._ask_name('Кнопка на пульті')
        if name:
            self.run('joy_probe', ['--learn-aux', name], with_options=False)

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
        self.camera_hint = QWidget()
        hint = QVBoxLayout(self.camera_hint)
        label = QLabel('Камери робота налаштовуються в Робот → Профіль. Тут — камери режиму «без робота» (оберіть '
                       '«без робота» у Робот → Профіль).')
        label.setWordWrap(True)
        go = QPushButton('Відкрити Робот → Профіль')
        go.clicked.connect(lambda: page.show_robot_step(view.STEP_PROFILE))
        hint.addWidget(label)
        hint.addWidget(go, 0, Qt.AlignmentFlag.AlignLeft)
        hint.addStretch(1)
        self.camera_hint.setObjectName('robotCamerasHint')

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
        self.profile_page.refresh()
        self.pages[view.STEP_PARAMS].load()
        self.place_cameras()
        if self.bindings_section is not None:
            self.bindings_section.refresh()

    def place_cameras(self):
        """The camera list: Робот → Профіль for a robot, Налаштування → Камери for «без робота»."""
        page = self.window.ip_page
        editor = page.camera_editor
        tabs = page.settings_tabs
        index = max(tabs.indexOf(editor), tabs.indexOf(self.camera_hint))
        if self.profile:
            if tabs.indexOf(editor) >= 0:
                tabs.removeTab(index)
                tabs.insertTab(index, self.camera_hint, 'Камери')
                self.profile_page.cameras_slot.addWidget(editor)
                editor.show()
        elif tabs.indexOf(self.camera_hint) >= 0:
            tabs.removeTab(index)
            self.profile_page.cameras_slot.removeWidget(editor)
            tabs.insertTab(index, editor, 'Камери')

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
