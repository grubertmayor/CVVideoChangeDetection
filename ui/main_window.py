"""S10 U2: the IP-camera and robot window: top bar + tabs Керування | Робот | Детектор | Налаштування | Журнал.

It is a page of app.MainWindow (the webcam / video-file window is the other one): the detector, video and parameter
panels are the window's own widgets, moved here by ui.panels.PanelMover and back when the operator returns to the
start screen. Nothing is copied: one detector, one parameter set, one worker.

STOP: Space anywhere in this page (any tab, any focused control: a text field still gets its space), the top bar's
button, and Pause anywhere in Windows (ui.global_hotkey).
"""
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QAbstractSpinBox,
    QFrame,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ui.actions import STOP_BUTTON, STOP_SPACE
from ui.journal_tab import JournalTab, LastLines
from ui.top_bar import TopBar

TAB_CONTROL, TAB_ROBOT, TAB_DETECTOR, TAB_SETTINGS, TAB_JOURNAL = range(5)
TAB_TITLES = ('Керування', 'Робот', 'Детектор', 'Налаштування', 'Журнал')
TEXT_INPUTS = (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)


def _scroll(widget, width=None):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(widget)
    if width:
        area.setFixedWidth(width)
    return area


def _column(spacing=12):
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 4, 0)
    layout.setSpacing(spacing)
    return widget, layout


class SpaceStop(QObject):
    """Space on this page = STOP, whatever has the focus. A text field still types its space (STOP comes first);
    any other control does not see the key, so Space never «clicks» a focused button."""

    def __init__(self, page, on_stop):
        super().__init__(page)
        self.page = page
        self.on_stop = on_stop

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Space
                and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
                and self.page.isVisible() and isinstance(watched, QWidget)
                and self._ours(watched.window())):
            # the key reaches the focus widget first, then its parents: act once, at the focus widget (or at
            # the window when the key was sent to the window itself). The press never travels on to a parent:
            # it is consumed here, except in an editable text field, which takes the space itself
            focus = QApplication.focusWidget()
            if watched is not focus and watched is not watched.window():
                return False
            if not event.isAutoRepeat():
                self.on_stop()
            typing = (watched is focus and isinstance(focus, TEXT_INPUTS)
                      and not (hasattr(focus, 'isReadOnly') and focus.isReadOnly()))
            return not typing
        return False

    def _ours(self, window):
        """The IP window itself, or a modal dialog over it (a message box): Space is STOP there too."""
        main = self.page.window()
        if window is main:
            return True
        parent = window.parentWidget()
        return window.isModal() and parent is not None and parent.window() is main


class IpPage(QWidget):
    def __init__(self, window, journal, actions, parent=None):
        super().__init__(parent)
        self.setObjectName('page:ip')
        self.window_ = window
        self.journal = journal
        self.actions = actions
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)
        self.top_bar = TopBar()
        self.top_bar.stopClicked.connect(lambda: actions.stop(*STOP_BUTTON))
        root.addWidget(self.top_bar)
        self.tabs = QTabWidget()
        self.tabs.setObjectName('ipTabs')
        root.addWidget(self.tabs, 1)
        self.control_tab = self._build_control_tab()
        self.robot_tab = self._build_robot_tab()
        self.detector_tab = self._build_detector_tab()
        self.settings_tab = self._build_settings_tab()
        self.journal_tab = JournalTab(journal)
        self.journal_tab.setObjectName('tab:journal')
        for widget, title in zip((self.control_tab, self.robot_tab, self.detector_tab, self.settings_tab,
                                  self.journal_tab), TAB_TITLES):
            self.tabs.addTab(widget, title)
        self.space_stop = SpaceStop(self, lambda: actions.stop(*STOP_SPACE))
        QApplication.instance().installEventFilter(self.space_stop)

    # -- tabs ----------------------------------------------------------------------------------------
    def _build_control_tab(self):
        tab = QWidget()
        tab.setObjectName('tab:control')
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        self.camera_area = QVBoxLayout()         # the camera(s); U3 puts the layouts here
        self.camera_area.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self.camera_area, 1)
        bottom = QFrame()
        bottom.setObjectName('card')
        bottom_layout = QHBoxLayout(bottom)
        bottom_layout.setContentsMargins(12, 8, 12, 8)
        self.connect_video_button = QPushButton('Підключити відео')
        self.connect_video_button.setObjectName('primaryButton')
        self.connect_video_button.setToolTip('Підключити камеру з налаштувань (Налаштування → Відео). '
                                             'Детекція лишається вимкненою, доки ви її не ввімкнете.')
        self.disconnect_video_button = QPushButton('Відключити відео')
        self.disconnect_video_button.setObjectName('dangerButton')
        self.disconnect_video_button.setToolTip('Зупинити відео (і детекцію на ньому). Робота це не зупиняє.')
        for button in (self.connect_video_button, self.disconnect_video_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            bottom_layout.addWidget(button)
        bottom_layout.addSpacing(12)
        self.last_lines = LastLines(self.journal)
        self.last_lines.setObjectName('hintLabel')
        bottom_layout.addWidget(self.last_lines, 1)
        layout.addWidget(bottom)
        return tab

    def _build_robot_tab(self):
        tab = QWidget()
        tab.setObjectName('tab:robot')
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        self.robot_placeholder = QLabel(
            'Тут будуть кроки налаштування робота: профіль, зв’язок, пульт, безпека обриву, схема коліс, '
            'функції і кнопки, параметри керування. Поки що робота налаштовують консольні програми '
            '(robot_profile, robot_setup, robot_audit, joy_probe, robot_aux).')
        self.robot_placeholder.setObjectName('hintLabel')
        self.robot_placeholder.setWordWrap(True)
        layout.addWidget(self.robot_placeholder)
        layout.addStretch(1)
        return tab

    def _build_detector_tab(self):
        tab = QWidget()
        tab.setObjectName('tab:detector')
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)
        self.detector_header = QHBoxLayout()
        self.detector_header.setSpacing(10)
        layout.addLayout(self.detector_header)
        body = QHBoxLayout()
        body.setSpacing(16)
        left, self.detector_left = _column(14)
        right, self.detector_right = _column(14)
        body.addWidget(_scroll(left, 380))
        body.addWidget(_scroll(right), 1)
        layout.addLayout(body, 1)
        return tab

    def _build_settings_tab(self):
        tab = QWidget()
        tab.setObjectName('tab:settings')
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        self.settings_tabs = QTabWidget()
        self.settings_tabs.setObjectName('settingsTabs')
        video, self.settings_video = _column(10)
        self.settings_video.setContentsMargins(12, 12, 12, 12)
        self.settings_tabs.addTab(_scroll(video), 'Відео')
        layout.addWidget(self.settings_tabs, 1)
        return tab

    def close_filters(self):
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self.space_stop)
