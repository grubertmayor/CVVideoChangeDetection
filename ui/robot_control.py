"""S10 U4: the robot part of the IP window wired together: RobotController (the process), the top bar's robot chips,
the HUD over the main camera, the robot row of Керування, the readiness panel, the questions, G = readiness.

    robot = RobotControl(window)      # window: app.MainWindow with its ip_page, journal, actions, settings_store
    robot.attach_hud()                # after the camera tiles change
    robot.disconnect()                # leaving the IP window / closing
"""
from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QKeySequence, QShortcut

from ui import robot_view as view
from ui.journal_model import SOURCE_KEYBOARD, SOURCE_SCREEN, WARNING
from ui.robot_panel import HUD_DEFAULTS, QuestionDialog, RobotController, RobotHud, hud_menu_button
from ui.top_bar import set_chip

HUD_KEYS = {'visible': 'ui/hud_visible', 'size': 'ui/hud_size', 'opacity': 'ui/hud_opacity'}


class RobotControl(QObject):
    def __init__(self, window, controller=None):
        super().__init__(window)
        self.window = window
        self.page = window.ip_page
        self.journal = window.journal
        self.controller = controller or RobotController(self.journal, parent=self)
        self.status = None
        self.dialog = None
        self.pages = None                     # ui.robot_pages.RobotPages (U5), set by attach_pages()
        self.hud = RobotHud()
        self.hud_settings = self._load_hud()
        self.hud.set_style(self.hud_settings['size'], self.hud_settings['opacity'])
        self.hud.setVisible(self.hud_settings['visible'])
        page = self.page
        page.hud_button_slot.addWidget(hud_menu_button(self._hud_changed, self.hud_settings))
        page.connect_robot_button.clicked.connect(self.connect)
        page.disconnect_robot_button.clicked.connect(lambda: self.disconnect(SOURCE_SCREEN))
        page.redetect_button.clicked.connect(self._redetect)
        page.record_ride_button.toggled.connect(self._record_toggled)
        page.readiness_button.clicked.connect(lambda: self.readiness(SOURCE_SCREEN))
        page.readiness_panel.refresh.connect(lambda: self.controller.send('readiness'))
        page.readiness_panel.stepChosen.connect(page.show_robot_step)
        page.functions_bar.changed.connect(self._function)
        page.top_bar.chipClicked.connect(lambda name: page.show_robot_step(view.CHIP_STEP.get(name, view.STEP_LINK)))
        self.shortcut = QShortcut(QKeySequence('G'), page)
        self.shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut.activated.connect(lambda: self.readiness(SOURCE_KEYBOARD))
        window.actions.stop_handlers.append(self.controller.stop)
        self.controller.status.connect(self._status)
        self.controller.question.connect(self._question)
        self.controller.questionClosed.connect(self._question_closed)
        self.controller.readiness.connect(self._readiness)
        self.controller.exited.connect(self._exited)
        self.update_buttons()

    def attach_pages(self, pages):
        """S10 U5: the Робот tab's pages get the status, STOP stops their tools too."""
        self.pages = pages
        self.controller.status.connect(pages.set_status)
        self.controller.exited.connect(lambda *_a: pages.set_status(None))
        self.window.actions.stop_handlers.append(pages.stop_tools)
        pages.set_status(None)

    # -- the operator's buttons ---------------------------------------------------------------------------------
    def connect(self):
        profile = self.window.ip_profile
        if not profile:
            self.journal.add(WARNING, 'робот', 'робота не вибрано: оберіть профіль у Робот → Профіль')
            return False
        self.journal.operator(SOURCE_SCREEN, 'підключити робота {}'.format(profile))
        ok = self.controller.connect_robot(profile)
        self.update_buttons()
        return ok

    def disconnect(self, origin=None):
        if not self.controller.connected and self.controller.client is None:
            return
        if origin:
            self.journal.operator(origin, 'відключити робота (нейтраль, без роззброєння)')
        self.controller.disconnect_robot()
        self._question_closed()
        self.update_buttons()

    def readiness(self, origin):
        panel = self.page.readiness_panel
        panel.show()
        if self.controller.connected:
            self.controller.send('readiness')
        else:
            panel.verdict.setText('робот не підключений')
            if origin == SOURCE_KEYBOARD:
                self.journal.operator(origin, 'G → готовність (робот не підключений)')

    def _redetect(self):
        """The robot never answered: stop trying with the saved connection, detect it again (Робот → Профіль)."""
        self.journal.operator(SOURCE_SCREEN, 'визначити підключення знову')
        if self.controller.client is not None:
            self.disconnect()
        if self.pages is not None:
            self.pages.redetect()
        else:
            self.page.show_robot_step(view.STEP_PROFILE)

    def _record_toggled(self, on):
        if not self.controller.send('record', on=on):
            blocked = self.page.record_ride_button.blockSignals(True)
            self.page.record_ride_button.setChecked(False)
            self.page.record_ride_button.blockSignals(blocked)
            return
        self.journal.operator(SOURCE_SCREEN, 'запис поїздки {}'.format('почати' if on else 'зупинити'))

    def _function(self, name, share):
        self.controller.send('aux', name=name, share=share, source=SOURCE_SCREEN)

    def update_buttons(self):
        page = self.page
        connected = self.controller.client is not None
        page.connect_robot_button.setEnabled(not connected and bool(self.window.ip_profile))
        page.disconnect_robot_button.setEnabled(connected)
        page.record_ride_button.setEnabled(connected)
        page.redetect_button.setVisible(view.needs_redetect(self.status))
        if not connected:
            page.functions_bar.set_rows([])

    # -- the process' events ------------------------------------------------------------------------------------
    def _status(self, status):
        self.status = status
        bar = self.page.top_bar
        video = getattr(self.window, 'video_record', None)          # built after this one
        chips = view.robot_chips(status, video.time_text() if video is not None else '')
        for name, label in (('link', bar.link_chip), ('remote', bar.remote_chip), ('arm', bar.arm_chip),
                            ('battery', bar.battery_chip), ('record', bar.record_chip)):
            text, state = chips[name]
            set_chip(label, text, state)
            if name in ('battery', 'record'):
                label.setVisible(bool(text))
        self.hud.set_status(status)
        recording = bool(status and status.get('recording'))
        if self.page.record_ride_button.isChecked() != recording and status is not None:
            blocked = self.page.record_ride_button.blockSignals(True)
            self.page.record_ride_button.setChecked(recording)
            self.page.record_ride_button.blockSignals(blocked)
        if status is not None:
            self.page.functions_bar.set_rows(status.get('aux_rows') or [])
        self.update_buttons()

    def _question(self, event):
        self._question_closed()
        dialog = QuestionDialog(event, self.window)
        dialog.answered.connect(lambda prompt, text: self._answered(prompt, text))
        self.dialog = dialog
        dialog.show()
        dialog.raise_()

    def _answered(self, prompt, text):
        self.journal.operator(SOURCE_SCREEN, 'відповідь: {}'.format('так' if text == 'так' else text or 'скасувати'))
        self.controller.send('answer', prompt=prompt, text=text)
        self.dialog = None

    def _question_closed(self):
        dialog, self.dialog = self.dialog, None
        if dialog is not None:
            dialog.dismiss()

    def _readiness(self, event):
        panel = self.page.readiness_panel
        panel.set_lines(event.get('lines') or [])
        panel.show()

    def _exited(self, code, summary):
        self._question_closed()
        self.update_buttons()

    # -- HUD ----------------------------------------------------------------------------------------------------
    def _load_hud(self):
        store = self.window.settings_store
        out = {}
        for key, name in HUD_KEYS.items():
            value = store.value(name, HUD_DEFAULTS[key])
            if key == 'visible':
                value = value if isinstance(value, bool) else str(value).lower() in ('true', '1')
            elif key == 'opacity':
                try:
                    value = min(1.0, max(0.1, float(value)))
                except (TypeError, ValueError):
                    value = HUD_DEFAULTS[key]
            out[key] = value
        return out

    def _hud_changed(self, key, value):
        self.hud_settings[key] = value
        self.window.settings_store.setValue(HUD_KEYS[key], value)
        self.hud.set_style(self.hud_settings['size'], self.hud_settings['opacity'])
        self.hud.setVisible(bool(self.hud_settings['visible']))

    def attach_hud(self):
        """Over the main camera's tile (it may change: «Зробити основною», another profile)."""
        view_ = self.page.cameras_view
        tile = view_.tiles.get(view_.main)
        host = tile.canvas if tile is not None else None
        if host is not None and host.isAncestorOf(self.window.canvas):
            host = self.window.canvas          # the detector camera: over its picture, not its hint lines
        self.hud.attach(host)
        self.hud.setVisible(bool(self.hud_settings['visible']))   # shown only while over a tile (RobotHud)
