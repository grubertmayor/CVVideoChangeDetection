"""S10 U2: the top bar of the IP-camera / robot window (Appendix A §2), on every tab.

    [Робот: robot2 ▾] ● Відео: 2/3 · 240 мс ● Зв'язок: … ● Пульт: … | ARM … | … ● ЗАПИС · Детекція · Тривога [ СТОП ]

Each indicator is a QLabel chip with a `state` property (ok / warn / bad / off) the stylesheet colours. The robot
indicators come from the robot process (S10 U4, ui.robot_view); a click on one leads to its place in the Робот tab. The profile list ends with «Керувати профілями…».
"""
from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton

NO_ROBOT = 'без робота, лише камери'
MANAGE_PROFILES = 'Керувати профілями…'
MANAGE = '__manage__'
OK, WARN, BAD, OFF = 'ok', 'warn', 'bad', 'off'

STYLE = """
QFrame#topBar { background: #0f192a; border: 1px solid #24334a; border-radius: 10px; }
QLabel[chip="true"] { background: transparent; color: #8da0ba; font-size: 12px; padding: 2px 3px; }
QLabel[chip="true"][state="ok"] { color: #83e1bd; }
QLabel[chip="true"][state="warn"] { color: #ffd34d; }
QLabel[chip="true"][state="bad"] { color: #ff8a8a; font-weight: 700; }
QPushButton#stopButton { background: #a3192b; border: 2px solid #ff5a6e; color: white; font-weight: 800;
                          font-size: 15px; min-width: 110px; text-align: center; }
QPushButton#stopButton:hover { background: #c41f34; }
"""


def chip(text, name, tooltip):
    label = QLabel(text)
    label.setObjectName(name)
    label.setProperty('chip', True)
    label.setProperty('state', OFF)
    label.setToolTip(tooltip)
    return label


def set_chip(label, text, state):
    if label.text() != text:
        label.setText(text)
    if label.property('state') != state:
        label.setProperty('state', state)
        label.style().unpolish(label)
        label.style().polish(label)


class _Clicks(QObject):
    """A click on a robot chip leads to its place in the Робот tab (S10 U4)."""

    def __init__(self, bar):
        super().__init__(bar)
        self.bar = bar

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            name = watched.property('chipName')
            if name:
                self.bar.chipClicked.emit(name)
                return True
        return False


class TopBar(QFrame):
    stopClicked = Signal()
    chipClicked = Signal(str)            # link / remote / arm / battery: S10 U4
    profileChosen = Signal(str)          # profile name, '' = no robot
    manageProfiles = Signal()
    startScreen = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('topBar')
        self.setStyleSheet(STYLE)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)
        self.start_button = QPushButton('⟵ Старт')
        self.start_button.setObjectName('topStartButton')
        self.start_button.setToolTip('Повернутися на стартовий екран (вибір джерела). Відео спершу треба зупинити.')
        self.start_button.clicked.connect(self.startScreen)
        layout.addWidget(self.start_button)
        layout.addWidget(QLabel('Робот:'))
        self.profile_combo = QComboBox()
        self.profile_combo.setObjectName('topProfileCombo')
        self.profile_combo.setToolTip('Профіль робота цього сеансу: його камери, зв’язок і параметри. '
                                      '«{}» — лише камери.'.format(NO_ROBOT))
        self.profile_combo.setMinimumWidth(130)
        self.profile_combo.activated.connect(self._profile_activated)
        layout.addWidget(self.profile_combo)
        self.video_chip = chip('● Відео: —', 'topVideo', 'Скільки показаних камер мають відео, і затримка потоку.')
        self.link_chip = chip("● Зв'язок: —", 'topLink', "Зв'язок із роботом і RTT (після підключення робота).")
        self.remote_chip = chip('● Пульт: —', 'topRemote', 'Пульт (джойстик), який читає програма.')
        self.arm_chip = chip('ARM —', 'topArm', 'Чи озброєний робот і його режим.')
        self.battery_chip = chip('', 'topBattery', 'Напруга батареї робота.')
        self.battery_chip.hide()
        self.record_chip = chip('', 'topRecord', 'Іде запис поїздки або відео.')
        self.record_chip.hide()
        self.detection_chip = chip('Детекція: вимк', 'topDetection', 'Стан детектора на камері детекції.')
        self.alarm_chip = chip('Тривога: немає', 'topAlarm', 'Підтверджені нові об’єкти, поки трекер їх тримає.')
        for widget in (self.video_chip, self.link_chip, self.remote_chip, _separator(), self.arm_chip,
                       self.battery_chip, self.record_chip, _separator(), self.detection_chip, self.alarm_chip):
            layout.addWidget(widget)
        self._clicks = _Clicks(self)
        for name, label in (('link', self.link_chip), ('remote', self.remote_chip), ('arm', self.arm_chip),
                            ('battery', self.battery_chip)):
            label.setProperty('chipName', name)
            label.setCursor(Qt.CursorShape.PointingHandCursor)
            label.setToolTip(label.toolTip() + ' Натисніть — відповідне місце у вкладці «Робот».')
            label.installEventFilter(self._clicks)
        layout.addStretch(1)
        self.stop_button = QPushButton('СТОП')
        self.stop_button.setObjectName('stopButton')
        self.stop_button.setToolTip('Зупинити робота: нейтраль + DISARM. Те саме — Пробіл у цьому вікні '
                                    'та Pause будь-де у Windows.')
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)     # Space must never «click» a focused button
        self.stop_button.clicked.connect(self.stopClicked)
        layout.addWidget(self.stop_button)

    def set_profiles(self, names, current):
        """names: the saved profiles; current: the session's profile ('' = no robot)."""
        blocked = self.profile_combo.blockSignals(True)
        try:
            self.profile_combo.clear()
            self.profile_combo.addItem(NO_ROBOT, '')
            for name in names:
                self.profile_combo.addItem(name, name)
            self.profile_combo.addItem(MANAGE_PROFILES, MANAGE)
            index = self.profile_combo.findData(current)
            self.profile_combo.setCurrentIndex(index if index >= 0 else 0)
            self._current = self.profile_combo.currentData()
        finally:
            self.profile_combo.blockSignals(blocked)

    def _profile_activated(self, _index):
        data = self.profile_combo.currentData()
        if data == MANAGE:
            # the choice stays as it was: managing is a separate place (Робот → Профіль, U5)
            blocked = self.profile_combo.blockSignals(True)
            self.profile_combo.setCurrentIndex(max(0, self.profile_combo.findData(self._current)))
            self.profile_combo.blockSignals(blocked)
            self.manageProfiles.emit()
            return
        if data != self._current:
            self._current = data
            self.profileChosen.emit(data)


def _separator():
    line = QLabel('|')
    line.setObjectName('topSeparator')
    line.setStyleSheet('color: #30445f;')
    return line
