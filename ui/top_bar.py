"""S10 U2: the top bar of the IP-camera / robot window (Appendix A §2), on every tab.

    [Робот: robot2] ● Відео: 2/3 · 240 мс ● Зв'язок: … ● Пульт: … | ARM … | … ● ЗАПИС · Детекція · Тривога [ СТОП ]

Each indicator is a QLabel chip with a `state` property (ok / warn / bad / off) the stylesheet colours. The robot
indicators come from the robot process. A click on the session name opens the profile page.
"""
from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QSizePolicy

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


class ElidedLabel(QLabel):
    """Let Qt shrink the row while retaining the full accessible text."""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self._hint = ''

    def setToolTip(self, hint):
        self._hint = hint
        super().setToolTip(self.text() + '\n' + hint)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(self._hint)

    def paintEvent(self, event):
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        if text == self.text():
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(rect, self.alignment(), text)
        painter.end()


def chip(text, name, tooltip):
    label = ElidedLabel(text)
    label.setObjectName(name)
    label.setProperty('chip', True)
    label.setProperty('state', OFF)
    if name in ('topLink', 'topRemote', 'topArm', 'topBattery'):
        tooltip += ' Натисніть, щоб відкрити відповідний крок у вкладці «Робот».'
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
            if name == 'profile':
                self.bar.manageProfiles.emit()
                return True
            if name:
                self.bar.chipClicked.emit(name)
                return True
        return False


class TopBar(QFrame):
    stopClicked = Signal()
    chipClicked = Signal(str)            # link / remote / arm / battery: S10 U4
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
        self.profile_label = chip('без робота', 'topProfile', 'Відкрити Робот → Профіль, щоб змінити робота сеансу.')
        self.profile_label.setMaximumWidth(160)
        layout.addWidget(self.profile_label)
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
        indicators = QGridLayout()
        indicators.setVerticalSpacing(2)
        indicators.setHorizontalSpacing(8)
        for column, (control, video) in enumerate(((self.link_chip, self.video_chip),
                                                   (self.remote_chip, self.detection_chip),
                                                   (self.arm_chip, self.alarm_chip),
                                                   (self.battery_chip, self.record_chip))):
            indicators.addWidget(control, 0, column)
            indicators.addWidget(video, 1, column)
            indicators.setColumnStretch(column, (3, 3, 4, 2)[column])
        layout.addLayout(indicators, 1)
        self._clicks = _Clicks(self)
        for name, label in (('profile', self.profile_label), ('link', self.link_chip), ('remote', self.remote_chip),
                            ('arm', self.arm_chip),
                            ('battery', self.battery_chip)):
            label.setProperty('chipName', name)
            label.setCursor(Qt.CursorShape.PointingHandCursor)
            label.installEventFilter(self._clicks)
        self.stop_button = QPushButton('СТОП')
        self.stop_button.setObjectName('stopButton')
        self.stop_button.setToolTip('Зупинити робота: нейтраль + DISARM. Те саме — Пробіл у цьому вікні '
                                    'та Pause будь-де у Windows.')
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)     # Space must never «click» a focused button
        self.stop_button.clicked.connect(self.stopClicked)
        layout.addWidget(self.stop_button)
