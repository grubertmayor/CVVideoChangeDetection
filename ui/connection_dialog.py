"""S17: the form of a robot profile and its «Перевірити підключення».

    dialog = ConnectionDialog(parent, profile=None, connected=pages.robot_connected, may_list=robot_ui.list_allowed)
    if dialog.exec(): dialog.profile, dialog.typed_cameras

The robot is the device behind the typed address, so the form asks for the type, the IP and one port only; a sysid or a
second port is never asked. «Зберегти» needs no connection. «Перевірити підключення» searches with the values of the form
(robot.autodetect.check_connection: HEARTBEATs and numbers only, never a stick, ARM or a parameter) in a thread of its
own, so the window stays usable; it ends within 0.5 s when it is stopped or the form is closed. «Показати роботів» (ui.robot_list)
puts the picked address into the form and checks it at once.
"""
import dataclasses
import logging
import re
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from robot import autodetect, privacy
from robot.heard import vehicle_name
from robot.robot_profiles import ProfileStore, RobotProfile, check_name
from robot.settings import LISTEN_TRANSPORTS, METHOD_TITLES, SERIAL_BAUD_RANGE
from ui.camera_list import CameraListEditor
from ui.robot_list import SEVERAL_S, RobotListDialog

log = logging.getLogger(__name__)
HOST_RE = re.compile(r'^[\w.-]+$')
KINDS = ('auto', 'udp_client', 'udp_listen', 'tcp_client', 'tcp_listen', 'serial')
PORT_TIPS = {
    'auto': 'Порт робота. Програма пробує всі способи одразу, тому такий самий порт вона відкриває й на цьому ПК.',
    'udp_client': 'Порт робота, на який програма надсилає. Такий самий порт вона відкриває й на цьому ПК для відповіді.',
    'udp_listen': 'Порт на цьому ПК, на який робот сам надсилає дані.',
    'tcp_client': 'Порт робота, до якого програма підключається.',
    'tcp_listen': 'Порт на цьому ПК, до якого робот підключається сам.',
}
HOST_TIP = 'IP або ім’я пристрою, без порту: робот — це той, хто за цією адресою. '
HOST_NEEDED = HOST_TIP + 'Потрібно заповнити.'
HOST_FREE = HOST_TIP + 'Можна лишити порожнім: тоді свого робота ви виберете зі списку «Показати роботів».'
WHILE_CONNECTED = 'Робот зараз підключений і порт зайнятий: спершу «Відключити робота».'
NOT_FOR_COM = 'Для COM-порту: збережіть профіль і натисніть «Визначити підключення знову».'
NO_LIST_FOR_COM = 'COM-порт не має адрес: список роботів лише для мережі.'
WHILE_CHECKING = 'Спершу дочекайтеся кінця перевірки або зупиніть її.'
LIST_TIP = 'Показує, які роботи зараз самі пишуть на цей порт. Клацання вибирає робота: його IP стає в поле «IP робота».'
CHECK_TIP = ('Шукає робота за цими значеннями й показує, яким способом він відповідає або чому ні. Не керує, не робить ARM '
             'і нічого не змінює в роботі. До 15 с, на поганому зв’язку до 30 с; можна зупинити.')


class ConnectionCheck(QObject):
    """One search in a thread; `done` brings its text and the method found (in the window's thread)."""
    done = Signal(object, str, bool)        # text, method, several robots behind the address

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop = threading.Event()
        self._thread = None

    def start(self, settings, auto):
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(settings, auto, self._stop), name='robot-check', daemon=True)
        self._thread.start()

    def _run(self, settings, auto, stop):
        method, several = '', False
        try:
            found = autodetect.check_connection(settings, stop=stop)
            several = found.needs_sysid
            if found.found:
                method = found.settings().method
            text = result_text(found, auto) if not stop.is_set() else 'Перевірку зупинено.'
        except (OSError, ValueError) as exc:
            text = 'Перевірка не вдалася: {}'.format(exc)
        except Exception as exc:
            log.exception('connection check failed')
            text = 'Перевірка не вдалася: {}'.format(exc)
        try:
            self.done.emit(text, method, several)
        except RuntimeError:                 # the form was closed and deleted meanwhile
            log.debug('the form is gone, the result is not shown')

    def stop(self, wait_s=0.0):
        self._stop.set()
        if self._thread is not None and wait_s:
            self._thread.join(wait_s)


def result_text(found, auto):
    """What a check found, in the operator's words (the caller masks it)."""
    def names(vehicles):
        return ', '.join('{}, №{}'.format(vehicle_name(v.autopilot, v.mav_type), v.sysid) if v.mav_type is not None else
                         '№{}'.format(v.sysid) for v in vehicles)
    if found.found:
        method = METHOD_TITLES[found.settings().method]
        lines = ['Робот відповідає: {}. Спосіб: {}.'.format(names(v for v in found.vehicles if v.sysid == found.sysid),
                                                          'Auto · знайдено: ' + method if auto else method)]
        return '\n'.join(lines + found.notes)
    if found.needs_sysid and found.chosen is not None:
        return 'За цією адресою кілька роботів: {}. Натисніть «Показати роботів» і виберіть свого.'.format(
            '; '.join(names([v]) for v in found.vehicles))
    if found.refusal == 'several_same':
        return found.failure_text() + '.'
    if not found.probes[0].host:                                        # a listen type without an address
        heard = found.probes[0].why
        return 'IP робота не вказано. На цьому порту: {}. Натисніть «Показати роботів» або впишіть IP.'.format(heard)
    return '\n'.join(['Робота не знайдено.'] + ['• {}.'.format(reason.text.rstrip('.')) for reason in found.reasons])


class ConnectionDialog(QDialog):
    """Name, type, IP, port, note and cameras of a profile. Saving never starts a network probe."""

    def __init__(self, parent=None, profile=None, connected=lambda: False, may_list=lambda _parent: True):
        super().__init__(parent)
        self.original, self.connected, self.may_list = profile, connected, may_list
        self._sysid = None                  # of the robot picked in the list
        self._several = False               # the check found several robots behind this address
        self.checking = False
        self._method = None                  # what the check of these very values found
        self._answer = ''
        self._store = ProfileStore()
        try:
            self._others = self._store.all()
        except (OSError, ValueError) as exc:
            log.warning('other profiles not read: %s', exc)
            self._others = {}
        self.setWindowTitle('Редагувати профіль' if profile else 'Створити профіль')
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.name = QLineEdit()
        self.name.setPlaceholderText('До 40 символів — літери, цифри, точка, дефіс або _')
        self.name.setMaxLength(40)
        form.addRow('Назва профілю', self.name)
        self.kind = QComboBox()
        for kind in KINDS:
            self.kind.addItem(METHOD_TITLES[kind], kind)
        self.kind.setToolTip('[NEW] Хто до кого підключається. Auto (за замовчуванням) пробує всі мережеві способи одразу й '
                             'лишає той, що відповів. Client: програма звертається до робота. Listen: робот сам звертається до '
                             'цього ПК. COM-порт: кабель або радіомодем.')
        form.addRow('Тип підключення', self.kind)
        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout.addWidget(self.stack)
        network = self._page()
        self.host = QLineEdit()
        network.addRow('IP робота', self.host)
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(14550)
        network.addRow('Порт', self.port)
        self.old_port = QLabel()
        self.old_port.setToolTip('Старий профіль мав два порти. Цей лишається, доки ви не зміните тип або порт.')
        network.addRow(self.old_port)
        serial = self._page()
        self.device = QLineEdit()
        self.device.setToolTip('[NEW] Назва послідовного порту, наприклад COM5. Порожньо (за замовчуванням), потрібно заповнити.')
        self.baud = QSpinBox()
        self.baud.setRange(*SERIAL_BAUD_RANGE)
        self.baud.setValue(57600)
        self.baud.setToolTip('[NEW] [ПРИПУЩЕННЯ] Має збігатися зі швидкістю пристрою. '
                             'Діапазон {}..{} бод, 57600 бод (за замовчуванням).'.format(*SERIAL_BAUD_RANGE))
        serial.addRow('Порт', self.device)
        serial.addRow('Швидкість', self.baud)
        self.notes = QLineEdit()
        self.notes.setToolTip('[NEW] Примітка до профілю. Порожньо за замовчуванням. Не вводьте паролі.')
        details = QFormLayout()
        details.addRow('Примітка', self.notes)
        layout.addLayout(details)
        self.warning = QLabel()
        self.result_text = QLabel()
        for label in (self.warning, self.result_text):
            label.setWordWrap(True)
            layout.addWidget(label)
        self.camera_editor = CameraListEditor()
        self.camera_editor.save_button.hide()
        layout.addWidget(self.camera_editor)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.check = QPushButton('Перевірити підключення')
        self.check.setAutoDefault(False)
        self.check.clicked.connect(self._check_clicked)
        buttons.addWidget(self.check)
        self.robots = QPushButton('Показати роботів')
        self.robots.setAutoDefault(False)
        self.robots.clicked.connect(self._show_robots)
        buttons.addWidget(self.robots)
        buttons.addStretch()
        cancel = QPushButton('Скасувати')
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.save = QPushButton('Зберегти')
        self.save.setDefault(True)
        self.save.clicked.connect(self.accept)
        buttons.addWidget(self.save)
        self.eye = None
        if profile:
            self._show_profile(profile)
            self.eye = QToolButton()
            self.eye.setText('👁 Показати й змінити підключення')
            self.eye.setCheckable(True)
            self.eye.setToolTip('Показати адресу й порт цього профілю для редагування.')
            self.eye.toggled.connect(self._update)
            layout.insertWidget(1, self.eye)
        self._search = ConnectionCheck(self)
        self._search.done.connect(self._checked)
        self._clock = QTimer(self)           # the time of a running check; whether a robot is connected
        self._clock.timeout.connect(self._tick)
        self._clock.start(300)
        self._was_connected = bool(connected())
        self.kind.currentIndexChanged.connect(self._edited)
        self.port.valueChanged.connect(self._edited)
        for field in (self.host, self.device):
            field.textChanged.connect(self._edited)
        self.name.textChanged.connect(self._update)
        self._update()
        self.resize(830, 620)

    def _page(self):
        page = QWidget()
        self.stack.addWidget(page)
        rows = QFormLayout(page)
        rows.setContentsMargins(0, 0, 0, 0)
        return rows

    def _show_profile(self, profile):
        self.name.setText(profile.name)
        self.notes.setText(profile.notes)
        self.camera_editor.set_cameras(profile.cameras)
        self.kind.setCurrentIndex(KINDS.index(profile.type))
        if profile.type == 'serial':
            self.device.setText(profile.host)
            self.baud.setValue(profile.port)
        else:
            self.host.setText(profile.host)
            self.port.setValue(profile.port)

    # -- the values ------------------------------------------------------------------------------------------
    @property
    def type(self):
        return self.kind.currentData()

    def words(self):
        """The connection as the console tool takes it."""
        if self.type == 'serial':
            return ['serial', self.device.text().strip(), str(self.baud.value())]
        return [word for word in (self.type, self.host.text().strip(), str(self.port.value())) if word]

    def typed_profile(self):
        """The profile these fields describe (without its cameras). ValueError if they are not usable."""
        name = self.name.text().strip()
        host, port = (self.device.text(), self.baud.value()) if self.type == 'serial' else (self.host.text(), self.port.value())
        base = self.original or RobotProfile('new', self.type, host.strip(), port)
        profile = base.with_connection(self.type, host, port)
        if self._sysid:
            profile = dataclasses.replace(profile, sysid=self._sysid)
        if self._method and self.type == 'auto':
            profile = dataclasses.replace(profile, method=self._method)
        return dataclasses.replace(profile, name=name or 'new', notes=self.notes.text())

    def accept(self):
        try:
            self.typed_cameras = self.camera_editor.cameras()
            profile = self.typed_profile()
            if not self.original or profile.name != self.original.name:
                check_name(profile.name)
                if profile.name in ProfileStore().names():
                    raise ValueError('профіль «{}» уже є'.format(profile.name))
            profile.settings()
            self.profile = profile
        except ValueError as error:
            self.camera_editor.error_label.setText(privacy.mask(error))
            return
        super().accept()

    def done(self, result):
        self._clock.stop()
        self._search.stop(wait_s=1.0)
        super().done(result)

    # -- what may be pressed ---------------------------------------------------------------------------------
    def _edited(self):
        """Another connection: what the check said was about the old one."""
        self._method, self._answer, self._sysid, self._several = None, '', None, False
        self._update()

    def _address_problem(self):
        """Why the connection fields cannot be used yet, else ''."""
        if self.type == 'serial':
            words = self.device.text().split()
            return '' if len(words) == 1 else 'Впишіть назву порту, наприклад COM5.'
        host = self.host.text().strip()
        if not host:
            return '' if self.type in LISTEN_TRANSPORTS else 'Впишіть IP робота.'
        return '' if HOST_RE.match(host) else 'IP робота: лише адреса або ім’я, без порту й пробілів.'

    def _update(self):
        network = self.type != 'serial'
        shown = self.eye is None or self.eye.isChecked()
        self.stack.setCurrentIndex(0 if network else 1)
        self.stack.setVisible(shown)
        for widget in (self.kind, self.host, self.port, self.device, self.baud):
            widget.setEnabled(not self.checking)
        self.kind.setEnabled(shown and not self.checking)
        if network:
            self.port.setToolTip('[NEW] {} Діапазон 1..65535, 14550 (за замовчуванням).'.format(PORT_TIPS[self.type]))
            self.host.setToolTip('[NEW] ' + (HOST_FREE if self.type in LISTEN_TRANSPORTS else HOST_NEEDED))
            self.host.setPlaceholderText('можна лишити порожнім' if self.type in LISTEN_TRANSPORTS else 'наприклад 100.64.0.12')
        problem = self._address_problem()
        old = 0
        if self.original and network and not problem:
            old = self.original.with_connection(self.type, self.host.text(), self.port.value()).old_local_port
        self.old_port.setText('Порт на цьому ПК: {} (зі старого профілю)'.format(old))
        self.old_port.setVisible(bool(old))
        twins = [] if problem else self._twins()
        self.warning.setText('Таке саме підключення вже є в профілі {}. Зберегти можна.'.format(
            ', '.join('«{}»'.format(name) for name in twins)))
        self.warning.setVisible(bool(twins))
        self.result_text.setText(privacy.redact(self._answer) if shown else privacy.mask(self._answer))
        self.result_text.setVisible(bool(self._answer))
        self._update_check(problem)
        try:
            if not self.original or self.name.text().strip() != self.original.name:
                check_name(self.name.text().strip())
        except ValueError as error:
            problem = problem or str(error)
        self.save.setToolTip(problem or 'Зберегти профіль без підключення.')
        self.save.setEnabled(not problem)

    def _twins(self):
        host, port = (self.device.text(), self.baud.value()) if self.type == 'serial' else (self.host.text(), self.port.value())
        key = self.type, host.strip().lower(), port
        return sorted(name for name, p in self._others.items()
                      if (p.type, p.host.lower(), p.port) == key and not (self.original and name == self.original.name))

    def _update_check(self, problem):
        self.check.setText('Зупинити перевірку' if self.checking else 'Перевірити підключення')
        reason = '' if self.checking else (NOT_FOR_COM if self.type == 'serial' else WHILE_CONNECTED if self.connected() else problem)
        self.check.setEnabled(not reason)
        self.check.setToolTip(reason or CHECK_TIP)
        reason = NO_LIST_FOR_COM if self.type == 'serial' else WHILE_CONNECTED if self.connected() else \
            WHILE_CHECKING if self.checking else ''
        self.robots.setEnabled(not reason)
        self.robots.setToolTip(reason or LIST_TIP)

    # -- «Перевірити підключення» ------------------------------------------------------------------------------
    def _check_clicked(self):
        if self.checking:
            self._search.stop()
            return
        if self.connected():
            self._update()
            return
        self._method = None
        try:
            settings = self.typed_profile().settings()
        except ValueError as error:
            self._answer = str(error)
            self._update()
            return
        self.checking, self._started = True, time.perf_counter()
        self._answer = 'Шукаю робота…'
        self._search.start(settings, self.type == 'auto')
        self._update()

    def _checked(self, text, method, several=False):
        self.checking, self._several = False, several
        self._answer, self._method = text, method or None
        self._update()

    # -- «Показати роботів» --------------------------------------------------------------------------------------
    def _show_robots(self):
        if self.connected() or not self.may_list(self):
            self._update()
            return
        host = '' if self._address_problem() else self.host.text()
        base = self.original or RobotProfile('new', self.type, host.strip(), self.port.value())
        profile = base.with_connection(self.type, host, self.port.value())
        listing = RobotListDialog(self, profile.local_port or profile.port, profile.type, profile.bind_host, self._store,
                                  self.original.name if self.original else '', typed=profile.settings() if self._several else None,
                                  typed_s=SEVERAL_S if self._several else 0.0, take=False)
        listing.picked.connect(self._picked)
        listing.exec()
        listing.deleteLater()

    def _picked(self, row):
        """Its IP goes into the form, then the connection is checked for that robot."""
        privacy.register(row.ip)
        self.host.setText(row.ip)
        self._sysid = row.sysid
        QTimer.singleShot(0, self._check_picked)              # after the list has closed

    def _check_picked(self):
        if self.isVisible() and not self.checking and self.check.isEnabled():
            self._check_clicked()

    def _tick(self):
        connected = bool(self.connected())
        if self.checking:
            if connected:
                self._search.stop()                  # the robot is being connected: it needs the port
            self._answer = 'Шукаю робота… {:.0f} с'.format(time.perf_counter() - self._started)
            self._update()
        elif connected != self._was_connected:
            self._update()
        self._was_connected = connected
