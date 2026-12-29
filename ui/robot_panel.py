"""S10 U4: the robot in Керування: the robot process' client on the window's timer (RobotController), the HUD over the
main camera, the readiness side panel, the questions as dialogs over the video, the function buttons.

Everything the robot does is decided in the robot process (robot.teleop_process, the console teleop's code); this
module only shows its status and sends the operator's commands.
"""
import logging

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from robot.aux_functions import NOT_CONFIGURED
from robot.link_loss_audit import WRITE_PROMPT
from ui import robot_view as view
from ui.journal_model import ERROR, INFO, WARNING
from ui.robot_client import RobotClient
from ui.top_bar import ElidedLabel

log = logging.getLogger(__name__)
POLL_MS = 100
COLORS = {'ok': '#83e1bd', 'warn': '#ffd34d', 'bad': '#ff8a8a', 'info': '#dce6f5', 'off': '#8da0ba'}
HUD_SIZES = {'small': 0.8, 'medium': 1.0, 'large': 1.35}
HUD_SIZE_TEXT = {'small': 'малий', 'medium': 'середній', 'large': 'великий'}
HUD_OPACITIES = (0.4, 0.6, 0.8)
HUD_DEFAULTS = {'visible': True, 'size': 'medium', 'opacity': 0.6}       # [ПРИПУЩЕННЯ] readable over most video
LEVEL = {'ІНФО': INFO, 'INFO': INFO, 'ПОПЕРЕДЖЕННЯ': WARNING, 'WARNING': WARNING, 'ПОМИЛКА': ERROR, 'ERROR': ERROR}


class RobotController(QObject):
    """The robot process of this window: started by «Підключити робота», stopped by «Відключити» / leaving."""
    status = Signal(object)              # the status dict, None when not connected
    question = Signal(dict)
    questionClosed = Signal()
    readiness = Signal(dict)
    exited = Signal(int, list)           # its last line; the process itself still ends
    gone = Signal()                      # ended by itself: the port is free
    joy = Signal(str, bool, bool)        # control, down, already mapped to camera swap
    cameraSwap = Signal(str)
    _joy_ready = Signal()

    def __init__(self, journal, client_factory=None, parent=None):
        super().__init__(parent)
        self.journal = journal
        self._joy_ready.connect(self.poll, Qt.ConnectionType.QueuedConnection)
        self._factory = client_factory or (lambda argv: RobotClient(argv, joy_ready=self._joy_ready.emit))
        self.client = None
        self.profile = ''
        self.gave_up = None                  # S17: robot.link.HINTS code with which the process ended
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)

    @property
    def connected(self):
        return self.client is not None and self.client.running

    def connect_robot(self, profile, extra=()):
        """The profile's saved connection (never another transport during the session); extra: console keys."""
        if self.client is not None:
            self.disconnect_robot()
        self.profile, self.gave_up = profile, None
        argv = [profile, '--journal'] + list(extra)
        try:
            self.client = self._factory(argv).start()
        except RuntimeError as error:
            self.client = None
            self.journal.add(ERROR, 'робот', str(error))
            return False
        self.journal.add(INFO, 'робот', 'керування роботом {}: окремий процес запущено'.format(profile))
        self.timer.start(POLL_MS)
        return True

    def disconnect_robot(self):
        client, self.client = self.client, None
        if client is None:
            return
        client.stop()
        for event in client.poll():
            self._event(event)
        self.timer.stop()
        self.status.emit(None)

    def send(self, cmd, **fields):
        return self.client is not None and self.client.send(cmd, **fields)

    def stop(self, origin, control):
        """STOP: True when a robot process got it (it journals «… → СТОП» itself)."""
        return bool(self.send('stop', source='{}: {}'.format(origin, control)))

    def poll(self):
        client = self.client
        if client is None:
            return
        last_status = None
        for event in client.poll():
            if event.get('ev') == 'status':
                last_status = event
            else:
                self._event(event)
        if last_status is not None:
            self.status.emit(last_status)
        if not client.running and client.exit_code is not None and self.client is client:
            self.client = None
            self.timer.stop()
            self.status.emit(None)
            self.gone.emit()

    def _event(self, event):
        kind = event.get('ev')
        if kind == 'journal':
            self.journal.add(LEVEL.get(event.get('level'), INFO), event.get('source') or 'робот', event.get('text'))
        elif kind == 'line':
            self.journal.add(INFO, 'робот', event.get('text'))
        elif kind == 'question':
            self.question.emit(event)
        elif kind == 'question_closed':
            self.questionClosed.emit()
            if event.get('result'):
                self.journal.add(INFO, 'робот', event['result'])
        elif kind == 'readiness':
            self.readiness.emit(event)
        elif kind == 'joy':
            self.joy.emit(str(event.get('control', '')), bool(event.get('down')), bool(event.get('camera_swap')))
        elif kind == 'camera_swap':
            self.cameraSwap.emit(event.get('source') or 'Пульт')
        elif kind == 'exit':
            code = int(event.get('code') or 0)
            summary = list(event.get('summary') or [])
            self.gave_up = event.get('hint_code')
            self.journal.add(INFO if code in (0, 3) else WARNING, 'робот', 'керування завершено (код {}){}'.format(
                code, ': ' + summary[-1] if summary and code not in (0, 3) else ''))
            self.exited.emit(code, summary)


class RobotHud(QWidget):
    """The HUD over the main camera: state lines, stick bars; size, opacity, hidden (the operator's choice)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('robotHud')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.status = None
        self.video_text = ''
        self.scale = HUD_SIZES['medium']
        self.opacity = HUD_DEFAULTS['opacity']
        self._host = None
        self.wanted = True                   # the operator's choice; shown only while over a camera

    def setVisible(self, visible):
        """Never a window of its own: without a camera to sit on it stays hidden (a parentless visible HUD was a
        top-level window over everything, taking the mouse of whatever was below)."""
        self.wanted = bool(visible)
        super().setVisible(self.wanted and self._host is not None)

    def set_status(self, status, video_text=''):
        self.status, self.video_text = status, video_text
        self._fit()
        self.update()

    def set_style(self, size, opacity):
        self.scale = HUD_SIZES.get(size, 1.0)
        self.opacity = float(opacity)
        self._fit()
        self.update()

    def attach(self, host):
        """Over `host` (the main camera's canvas), bottom-left; follows its size."""
        if host is self._host:
            return
        if self._host is not None:
            self._host.removeEventFilter(self)
        self._host = host
        if host is None:
            QWidget.setVisible(self, False)
            self.setParent(None)
            return
        self.setParent(host)                 # setParent hides it: shown again below if wanted
        host.installEventFilter(self)
        self._fit()
        QWidget.setVisible(self, self.wanted)
        self.raise_()

    def eventFilter(self, watched, event):
        if watched is self._host and event.type() == QEvent.Type.Resize:
            self._fit()
        return False

    def lines(self):
        return view.hud_lines(self.status, self.video_text)

    def _font(self):
        font = QFont(self.font())
        font.setPixelSize(max(9, round(12 * self.scale)))
        font.setBold(True)
        return font

    def _fit(self):
        host = self._host
        if host is None:
            return
        line_h = round(16 * self.scale)
        bars = round(34 * self.scale) if self.status is not None else 0
        height = min(host.height(), line_h * len(self.lines()) + bars + 12)
        width = min(host.width(), round(360 * self.scale))
        self.setGeometry(6, max(0, host.height() - height - 6), width, height)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(self.opacity)
        painter.fillRect(self.rect(), QColor(8, 14, 24, 220))
        painter.setOpacity(1.0)
        painter.setFont(self._font())
        line_h = round(16 * self.scale)
        y = 6
        for text, kind in self.lines():
            painter.setPen(QColor(COLORS.get(kind, COLORS['info'])))
            painter.drawText(QRectF(8, y, self.width() - 16, line_h), Qt.AlignmentFlag.AlignVCenter, text)
            y += line_h
        if self.status is not None:
            self._bars(painter, y + 4)
        painter.end()

    def _bars(self, painter, y):
        """газ ▮ (vertical, centre 0) and кермо ◀━●━▶ (horizontal)."""
        s = self.status
        h = round(26 * self.scale)
        painter.setPen(QPen(QColor(COLORS['off']), 1))
        painter.drawRect(QRectF(8, y, 12, h))
        throttle = max(-1.0, min(1.0, float(s.get('throttle') or 0.0)))
        mid = y + h / 2
        painter.fillRect(QRectF(9, min(mid, mid - throttle * h / 2), 10, abs(throttle) * h / 2),
                         QColor(COLORS['ok'] if throttle >= 0 else COLORS['warn']))
        width = self.width() - 60
        painter.drawRect(QRectF(30, mid - 5, width, 10))
        steering = max(-1.0, min(1.0, float(s.get('steering') or 0.0)))
        x = 30 + width / 2 + steering * width / 2
        painter.setBrush(QColor(COLORS['info']))
        painter.drawEllipse(QRectF(x - 5, mid - 5, 10, 10))
        painter.setBrush(Qt.BrushStyle.NoBrush)


def hud_menu_button(on_change, settings):
    """«HUD ▾»: show / hide, size, opacity. settings: {'visible', 'size', 'opacity'} (the window keeps them)."""
    from PySide6.QtWidgets import QMenu
    button = QToolButton()
    button.setObjectName('hudMenuButton')
    button.setText('HUD ▾')
    button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    button.setToolTip('[NEW] Стан робота поверх основної камери: зв’язок і RTT, ARM, РЕВЕРС, згладжування, '
                      '«(не перевірено)», газ і кермо, затримка стік → мотор, функції, чому робот не їде. '
                      'Показувати: так / ні, так (за замовчуванням); розмір: малий / середній / великий, середній (за замовчуванням); '
                      'прозорість фону: 40 / 60 / 80 % (60 % (за замовчуванням) [ПРИПУЩЕННЯ]).')
    menu = QMenu(button)
    menu.setObjectName('hudMenu')
    visible = menu.addAction('Показувати HUD')
    visible.setCheckable(True)
    visible.setChecked(bool(settings['visible']))
    visible.toggled.connect(lambda on: on_change('visible', on))
    menu.addSeparator()
    for size in HUD_SIZES:
        action = menu.addAction('Розмір: {}'.format(HUD_SIZE_TEXT[size]))
        action.setCheckable(True)
        action.setChecked(settings['size'] == size)
        action.triggered.connect(lambda _c=False, size=size: on_change('size', size))
    menu.addSeparator()
    for opacity in HUD_OPACITIES:
        action = menu.addAction('Фон: {:.0f} %'.format(opacity * 100))
        action.setCheckable(True)
        action.setChecked(abs(settings['opacity'] - opacity) < 0.01)
        action.triggered.connect(lambda _c=False, opacity=opacity: on_change('opacity', opacity))
    button.setMenu(menu)
    return button


class ReadinessLine(ElidedLabel):
    """A readiness line with details on hover and a click leading to its step."""
    clicked = Signal(str)

    def __init__(self, text, step, parent=None):
        super().__init__(text, parent)
        self.setObjectName('readinessLine')
        self.step = step
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.step)
        super().mouseReleaseEvent(event)

    def click(self):
        self.clicked.emit(self.step)


class ReadinessPanel(QFrame):
    """«Готовність до поїздки» at the side of the video: opens by itself on connect and before the first ARM; never
    blocks driving; a line leads to where it is fixed (Робот tab step)."""
    stepChosen = Signal(str)
    refresh = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('readinessPanel')
        self.setStyleSheet('QFrame#readinessPanel { background: #0f192a; border: 1px solid #24334a; }')
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFixedWidth(300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)
        head = QHBoxLayout()
        self.title = QLabel('Готовність до поїздки')
        self.title.setObjectName('cardHeading')
        head.addWidget(self.title, 1)
        again = QToolButton()
        again.setText('⟳')
        again.setToolTip('Перевірити ще раз (клавіша G, якщо її не призначено іншій дії).')
        again.clicked.connect(self.refresh)
        close = QToolButton()
        close.setObjectName('readinessClose')
        close.setText('×')
        close.setToolTip('Сховати панель (кнопка «Готовність» відкриє її знову). Їхати вона не заважає.')
        close.clicked.connect(self.hide)
        head.addWidget(again)
        head.addWidget(close)
        layout.addLayout(head)
        self.verdict = QLabel('')
        self.verdict.setObjectName('hintLabel')
        layout.addWidget(self.verdict)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        self.rows = QVBoxLayout(content)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.rows.setSpacing(2)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        self.buttons = []
        self.hide()

    def set_lines(self, lines):
        for button in self.buttons:
            self.rows.removeWidget(button)
            button.hide()
            button.deleteLater()
        self.buttons = []
        verdict, state = view.readiness_verdict(lines)
        self.verdict.setText(verdict)
        self.verdict.setStyleSheet('color: {};'.format(COLORS[state]))
        for mark, name, text in lines:
            step = view.readiness_step(name)
            button = ReadinessLine('{} {}: {}'.format(mark, name, text), step)
            button.setStyleSheet('color: {}; padding: 3px 2px;'.format(
                COLORS['ok' if mark == '✓' else 'warn' if mark == '⚠' else 'bad']))
            button.setToolTip('Натисніть: де це виправити (Робот → {}).'.format(view.STEP_TITLES[step]))
            button.clicked.connect(self.stepChosen)
            self.rows.addWidget(button)
            self.buttons.append(button)


class QuestionDialog(QDialog):
    """A console question of the robot process as a dialog over the video: «Так» / «Скасувати» (or a typed answer for
    the stand test). Not modal: STOP (button, Space, Pause) keeps working; the robot gets neutral meanwhile."""
    answered = Signal(str, str)              # prompt, answer

    def __init__(self, event, parent=None):
        super().__init__(parent)
        self.setObjectName('robotQuestion')
        self.setWindowTitle('Питання керування роботом')
        self.setModal(False)
        self.prompt = event.get('prompt') or ''
        layout = QVBoxLayout(self)
        for line in list(event.get('lines') or []) + [self.prompt]:
            label = QLabel(line)
            label.setWordWrap(True)
            layout.addWidget(label)
        if event.get('hold', True):
            hold = QLabel('Поки питання відкрите, робот стоїть: нейтраль, ARM заблоковано.')
            hold.setObjectName('hintLabel')
            hold.setWordWrap(True)
            layout.addWidget(hold)
        self.text = None
        buttons = QHBoxLayout()
        if event.get('yes_no', True) and self.prompt != WRITE_PROMPT:
            self.yes = QPushButton(event.get('yes') or 'Так')
            self.yes.setObjectName('primaryButton')
            self.yes.clicked.connect(lambda: self._answer('так'))
        else:
            self.text = QLineEdit()
            self.text.setObjectName('questionAnswer')
            self.text.setPlaceholderText(event.get('label') or 'Відповідь')
            layout.addWidget(self.text)
            self.yes = QPushButton('Відповісти')
            self.yes.setObjectName('primaryButton')
            self.yes.clicked.connect(lambda: self._answer(self.text.text()))
            self.text.returnPressed.connect(self.yes.click)
        self.no = QPushButton('Скасувати')
        self.no.clicked.connect(lambda: self._answer(''))
        for button in (self.yes, self.no):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.setMinimumWidth(460)

        self._done = False

    def _answer(self, text):
        if not self._done:
            self._done = True
            self.answered.emit(self.prompt, text)
        QDialog.done(self, QDialog.DialogCode.Accepted if text else QDialog.DialogCode.Rejected)

    def dismiss(self):
        """The robot process closed the question itself (answered elsewhere, no longer needed): no answer sent."""
        self._done = True
        QDialog.done(self, QDialog.DialogCode.Rejected)

    def reject(self):                         # Esc / the window's ×: «Скасувати»
        self._answer('')


class _LevelsBox(QComboBox):
    """The wheel scrolls the row and never switches a robot function."""

    def wheelEvent(self, event):
        event.ignore()


class _LevelSlider(QSlider):
    def wheelEvent(self, event):
        event.ignore()


class FunctionsBar(QWidget):
    """S8 user functions (AuxSender.rows()): a button per on/off function, a level list, a slider for analog; a click
    is `aux` (AuxSender.set(name, share, 'Екран')) in the robot process."""
    changed = Signal(str, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('functionsBar')
        self.layout_ = QHBoxLayout(self)
        self.layout_.setContentsMargins(0, 0, 0, 0)
        self.layout_.setSpacing(4)
        self._key = None
        self.controls = {}

    def set_rows(self, rows):
        key = tuple((r['name'], r['kind'], r['output']) for r in rows)
        if key != self._key:
            self._rebuild(rows)
            self._key = key
        for row in rows:
            control = self.controls.get(row['name'])
            if isinstance(control, QPushButton):
                on = row['state'] not in ('off', '?', '')
                if control.isChecked() != on:
                    blocked = control.blockSignals(True)
                    control.setChecked(on)
                    control.blockSignals(blocked)

    def _rebuild(self, rows):
        for control in self.controls.values():
            self.layout_.removeWidget(control)
            control.deleteLater()
        self.controls = {}
        for row in rows:
            if row['output'] == NOT_CONFIGURED:          # a control on this PC, no output on this robot
                continue
            tip = '{} → {}{}. При обриві: {}'.format(row['name'], row['output'],
                                                      '' if row['verified'] else ' (не перевірено)',
                                                      row['link_loss'] or '—')
            if row['kind'] == 'analog':
                control = _LevelSlider(Qt.Orientation.Horizontal)
                control.setRange(0, 100)
                control.setFixedWidth(90)
                control.sliderReleased.connect(lambda c=control, n=row['name']: self.changed.emit(n, c.value() / 100))
            elif row['kind'] == 'levels':
                control = _LevelsBox()
                for share, text in ((0.0, 'вимк'), (0.5, 'середній'), (1.0, 'повний')):
                    control.addItem('{}: {}'.format(row['name'], text), share)
                control.activated.connect(lambda _i, c=control, n=row['name']: self.changed.emit(n, c.currentData()))
            else:
                control = QPushButton(row['name'])
                control.setCheckable(True)
                control.toggled.connect(lambda on, n=row['name']: self.changed.emit(n, 1.0 if on else 0.0))
            control.setObjectName('functionControl')
            control.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            control.setToolTip(tip)
            self.layout_.addWidget(control)
            self.controls[row['name']] = control
