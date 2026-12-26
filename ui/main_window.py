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
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QAbstractSpinBox,
    QFrame,
    QTabWidget,
    QToolButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from robot.cameras import LAYOUT_NAMES, LAYOUTS
from ui.actions import STOP_BUTTON, STOP_SPACE
from ui.camera_layout import CameraArea
from ui.camera_list import CameraListEditor
from ui.journal_tab import JournalTab, LastLines
from ui.robot_panel import FunctionsBar, ReadinessPanel
from ui.robot_view import STEP_TITLES, STEPS
from ui.top_bar import TopBar
from ui.waiting_changes import ApplyBar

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
        """The IP window itself, a modal dialog over it (a message box), or a robot question (S10 U4: not modal, so
        the STOP button stays clickable): Space is STOP there too."""
        main = self.page.window()
        if window is main or window.objectName() == 'cameraWindow':      # S13 U3: a camera in its own window
            return True
        parent = window.parentWidget()
        return ((window.isModal() or window.objectName() == 'robotQuestion') and parent is not None
                and parent.window() is main)


class VideoHost(QWidget):
    """The camera area with a panel over its right side: showing the panel never moves or resizes a video
    (S13 A6)."""

    def __init__(self, area, panel):
        super().__init__()
        self.panel = panel
        self.top_line = None                     # the line of «Режим їзди» lies over the top of the video (S13 U4)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(area)
        panel.setParent(self)
        panel.setAutoFillBackground(True)
        panel.installEventFilter(self)
        panel.hide()

    def eventFilter(self, watched, event):
        if watched is self.panel and event.type() == QEvent.Type.Show:
            self._place()
        return False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()

    def _place(self):
        width = self.panel.maximumWidth()
        self.panel.setGeometry(max(0, self.width() - width), 0, width, self.height())
        self.place_line()
        self.panel.raise_()

    def place_line(self):
        line = self.top_line
        if line is not None and not line.isHidden():
            line.setGeometry(0, 0, self.width(), line.sizeHint().height())
            line.raise_()
            if not self.panel.isHidden():
                self.panel.raise_()


class FixedRow(QScrollArea):
    """One row of controls that come and go: scrolls sideways, its height never changes (S13 A6)."""

    def __init__(self, widget, height):
        super().__init__()
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(height)
        self.setMinimumWidth(40)
        self.setWidget(widget)
        self.arrows = []
        for text, step in (('‹', -120), ('›', 120)):         # shown only when there is more on that side
            arrow = QToolButton(self)
            arrow.setObjectName('rowArrow')
            arrow.setText(text)
            arrow.setToolTip('Показати решту функцій робота')
            arrow.setAutoRepeat(True)
            arrow.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            arrow.setFixedSize(18, max(16, height - 4))
            arrow.clicked.connect(lambda _on=False, step=step: self._scroll(step))
            arrow.hide()
            self.arrows.append(arrow)
        bar = self.horizontalScrollBar()
        bar.rangeChanged.connect(lambda *_range: self._show_arrows())
        bar.valueChanged.connect(lambda _value: self._show_arrows())

    def _scroll(self, step):
        bar = self.horizontalScrollBar()
        bar.setValue(bar.value() + step)

    def _show_arrows(self):
        bar = self.horizontalScrollBar()
        left, right = self.arrows
        right.move(self.width() - right.width(), 2)
        left.move(0, 2)
        for arrow, more in ((left, bar.value() > bar.minimum()), (right, bar.value() < bar.maximum())):
            arrow.setVisible(more)
            arrow.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._show_arrows()

    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        bar.setValue(bar.value() - (event.angleDelta().y() or event.angleDelta().x()) // 2)
        event.accept()


class IpPage(QWidget):
    def __init__(self, window, journal, actions, parent=None):
        super().__init__(parent)
        self.setObjectName('page:ip')
        self.window_ = window
        self.journal = journal
        self.actions = actions
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)          # S13 U1: the picture gets the room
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
        self.cameras_view = CameraArea()         # S10 U3: one tile per shown camera, by the chosen layout
        self.readiness_panel = ReadinessPanel()  # S10 U4: over the right side, never in the way of driving
        self.video_host = VideoHost(self.cameras_view, self.readiness_panel)
        layout.addWidget(self.video_host, 1)
        bottom = self.bottom_panel = QFrame()
        bottom.setObjectName('card')
        rows = QVBoxLayout(bottom)
        rows.setContentsMargins(8, 3, 8, 3)
        rows.setSpacing(3)
        bottom_layout = QHBoxLayout()
        rows.addLayout(bottom_layout)
        rows.addLayout(self._build_robot_row())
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
        self.layout_combo = QComboBox()
        self.layout_combo.setObjectName('cameraLayoutCombo')
        for preset in LAYOUTS:
            self.layout_combo.addItem(LAYOUT_NAMES[preset], preset)
        self.layout_combo.setToolTip('[NEW] Розкладка камер: основна велика + смуга збоку, сітка 2×2, окремі '
                                     'вікна або власна (тягніть камеру за будь-яке місце, щоб перемістити, за край '
                                     'або кут — щоб змінити розмір; форма відео зберігається). За замовчуванням: основна велика + смуга збоку.')
        self.save_layout_button = QPushButton('Зберегти як розкладку цього робота')
        self.save_layout_button.setToolTip('Запам’ятати те, що зараз на екрані, як власну розкладку профілю робота або '
                                           'режиму «без робота»; «окремі вікна» лишаються окремими вікнами. Клавіша C '
                                           'робить те саме, якщо її не призначено іншій дії.')
        self.reset_layout_button = QPushButton('Скинути')
        self.reset_layout_button.setToolTip('Повернути розкладку за замовчуванням (основна велика + смуга збоку).')
        self.pause_extras_box = QCheckBox('Пауза додаткових камер')
        self.pause_extras_box.setObjectName('pauseExtraCameras')
        self.pause_extras_box.setToolTip('[NEW] Додаткові камери не підключаються (нуль трафіку від них); '
                                         'основна і камера детектора працюють. Для слабкого зв’язку. Зберігається '
                                         'для робота. Варіанти: так / ні. За замовчуванням: ні.')
        self.driving_button = QPushButton('Режим їзди (Q)')
        self.driving_button.setObjectName('drivingButton')
        self.driving_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.driving_button.setToolTip('[NEW] На весь екран: лише камери в поточній розкладці й один рядок стану зверху. '
                                       'Відео, детекція та керування не перериваються; Q або Esc повертає вікно. '
                                       'Якщо клавішу Q призначено іншій дії, діє ваше призначення, а режим вмикає ця кнопка.')
        for widget in (self.driving_button, self.layout_combo, self.save_layout_button, self.reset_layout_button,
                       self.pause_extras_box):
            widget.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            bottom_layout.addWidget(widget)
        bottom_layout.addSpacing(12)
        self.last_lines = LastLines(self.journal)
        self.last_lines.setObjectName('hintLabel')
        bottom_layout.addWidget(self.last_lines, 1)
        layout.addWidget(bottom)
        return tab

    def _build_robot_row(self):
        """S10 U4: the robot's row of Керування."""
        row = QHBoxLayout()
        row.setSpacing(6)
        self.connect_robot_button = QPushButton('Підключити робота')
        self.connect_robot_button.setObjectName('primaryButton')
        self.connect_robot_button.setToolTip(
            'Підключити робота з профілю (зверху ліворуч): пульт, зв’язок, телеметрія, журнал — в окремому процесі, '
            'щоб детектор не збивав частоту команд. Транспорт — збережений у профілі; під час сеансу програма '
            'його не міняє.')
        self.disconnect_robot_button = QPushButton('Відключити робота')
        self.disconnect_robot_button.setObjectName('dangerButton')
        self.disconnect_robot_button.setToolTip('Зупинити керування: нейтраль 3 рази й тиша. Робота НЕ роззброєно '
                                                '(його власний таймаут зупиняє його), як q у консолі.')
        self.redetect_button = QPushButton('Визначити підключення знову')
        self.redetect_button.setObjectName('redetectButton')
        self.redetect_button.setToolTip('Робот не відповідає вже 10 с: можливо, змінилась мережа. Відкриває '
                                        'Робот → Профіль, де можна знову знайти робота. Транспорт сам не '
                                        'змінюється.')
        self.redetect_button.hide()
        self.record_ride_button = QPushButton('Запис поїздки')
        self.record_ride_button.setObjectName('recordRideButton')
        self.record_ride_button.setCheckable(True)
        self.record_ride_button.setToolTip('CSV кожні 50 мс (вхід пульта, надіслане, ARM, режим, швидкість, RTT…) '
                                           'у logs/robot/{дата}_{час}_{робот}.csv, як --record у консолі. «Звіт '
                                           'поїздки» з нього — у вкладці «Журнал».')
        self.record_video_button = QPushButton('Почати запис відео')
        self.record_video_button.setObjectName('recordVideoButton')
        self.record_video_button.setEnabled(False)          # ui.recording.VideoRecordControl drives it
        self.readiness_button = QPushButton('Готовність')
        self.readiness_button.setObjectName('readinessButton')
        self.readiness_button.setToolTip('Панель «Готовність до поїздки» збоку від відео (G, якщо клавішу не призначено іншій дії). Відкривається '
                                         'сама після підключення і перед першим ARM; їхати не заважає.')
        for button in (self.connect_robot_button, self.disconnect_robot_button, self.redetect_button,
                       self.record_ride_button, self.record_video_button, self.readiness_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            row.addWidget(button)
        self.hud_button_slot = QHBoxLayout()     # the HUD menu (the window owns its settings)
        row.addLayout(self.hud_button_slot)
        row.addSpacing(12)
        self.functions_bar = FunctionsBar()
        row.addWidget(FixedRow(self.functions_bar, self.connect_robot_button.sizeHint().height() + 8), 1)
        self.disconnect_robot_button.setEnabled(False)
        return row

    def _build_robot_tab(self):
        tab = QWidget()
        tab.setObjectName('tab:robot')
        layout = QHBoxLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        self.robot_steps = QListWidget()
        self.robot_steps.setObjectName('robotSteps')
        self.robot_steps.setFixedWidth(220)
        for number, step in enumerate(STEPS, 1):
            item = QListWidgetItem('{} {}'.format(number, STEP_TITLES[step]))
            item.setData(Qt.ItemDataRole.UserRole, step)
            self.robot_steps.addItem(item)
        layout.addWidget(self.robot_steps)
        self.robot_pages = QStackedWidget()
        self.robot_pages.setObjectName('robotPages')
        self.robot_page_widgets = {}
        for step in STEPS:
            page = QLabel('Робот → {}: сторінка цього кроку з’явиться в U5. Поки що — консольні програми '
                          '(robot_profile, mav_probe, joy_probe, robot_audit, robot_setup, robot_aux).'.format(
                              STEP_TITLES[step]))
            page.setObjectName('hintLabel')
            page.setWordWrap(True)
            page.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            self.robot_pages.addWidget(page)
            self.robot_page_widgets[step] = page
        layout.addWidget(self.robot_pages, 1)
        self.robot_steps.currentRowChanged.connect(self.robot_pages.setCurrentIndex)
        self.robot_steps.setCurrentRow(0)
        return tab

    def set_robot_page(self, step, widget):
        """U5: a step's real page in place of its placeholder."""
        index = STEPS.index(step)
        old = self.robot_page_widgets[step]
        self.robot_pages.removeWidget(old)
        old.deleteLater()
        self.robot_pages.insertWidget(index, widget)
        self.robot_page_widgets[step] = widget
        self.robot_pages.setCurrentIndex(self.robot_steps.currentRow())

    def show_robot_step(self, step):
        """A readiness line or a top bar chip: the Робот tab at that step."""
        self.tabs.setCurrentIndex(TAB_ROBOT)
        self.robot_steps.setCurrentRow(STEPS.index(step) if step in STEPS else 0)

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
        self.detector_apply = ApplyBar()                 # S16 B5: under the columns, never scrolled away
        layout.addWidget(self.detector_apply)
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
        self.camera_editor = CameraListEditor()      # S10 U3: the cameras of the robot / «без робота»
        layout.addWidget(self.settings_tabs, 1)
        return tab

    def add_settings_tab(self, title, widget):
        """A page of Налаштування (U7 Вивід, U8 the others), scrolled, with the usual margins."""
        holder, layout = _column(10)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(widget)
        layout.addStretch(1)
        index = self.settings_tabs.addTab(_scroll(holder), title)
        return index

    def showEvent(self, event):
        """The bars around the video get their height once: what they show later never moves it (S13 A6)."""
        super().showEvent(event)
        for bar in (self.top_bar, self.bottom_panel):
            if bar.minimumHeight() != bar.maximumHeight():
                bar.ensurePolished()
                bar.setFixedHeight(bar.sizeHint().height())

    def close_filters(self):
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self.space_stop)
