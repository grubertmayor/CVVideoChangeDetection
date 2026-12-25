"""S14 C3: Налаштування → Перевірка відео. The cameras of the open profile with check marks, HD or SD; backend and
transport are those of Налаштування → Відео (a camera's own transport wins, srt:// stays SRT) and are only shown. The
checks are the console tools (ui.settings_pages.ToolForm); several cameras go one after another, a table ends the run.
A camera's address goes to the tool by the environment (robot.secret_arg), never on its command line.
"""
import dataclasses
import json
import logging
import os
import tempfile

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from robot import privacy
from robot.secret_arg import by_env
from ui.settings_pages import CHECK_TOOLS, SECRET_ENV, ToolDialog, ToolForm, _hint
from ui.tool_runner import parser_of
import video_pairs
from params import PARAM_SPECS, PIPELINE_ORDER
from video_pairs import BACKEND_NAMES

log = logging.getLogger(__name__)

STREAMS = (('hd', 'HD (основний потік)'), ('sd', 'SD (менший потік)'))
COLUMNS = ('Камера', 'Відкрилась', 'Кадр/с', 'Затримка', 'Втрати пакетів', 'Висновок')
WITH_VIDEO = ('video_link_check', 'rtsp_check')          # tools that read the stream: they take backend and transport
FROM_SETTINGS = ('backend', 'transport', 'name', 'json', 'show_addresses', 'weak_link')      # never asked in the form
NOT_VALUES = {'capture_backend', 'rtsp_transport', 'rtsp_url', 'rtsp_sub_url', 'weak_link_mode'}    # words of their own or an address
MISSING = '—'
SHOWN_WARNING = ('Відео зараз показується: друга сесія перевірки додатково навантажує канал, тож результат може бути '
                 'гіршим, ніж без неї.')


@dataclasses.dataclass(frozen=True)
class Source:
    """What the window knows: cameras of the open profile, backend and transport of the video settings."""
    cameras: tuple = ()
    options: dict = dataclasses.field(default_factory=dict)         # the applied values of Налаштування → Відео
    transport: str = 'udp'
    shown: bool = False                      # the video is connected now
    full_url: object = staticmethod(lambda url: url)

    @property
    def backend(self):
        return self.options.get('capture_backend') or 'pyav'


def is_srt(camera):
    return camera.transport == 'srt' or any(str(u or '').lower().startswith('srt://') for u in (camera.hd_url, camera.sd_url))


def refusal(tool, backend, cameras=()):
    """Why this tool cannot do it with these settings, '' when it can."""
    if tool == 'rtsp_check' and backend not in _choices(tool, 'backend'):
        return 'Швидка перевірка не вміє {}. Скористайтеся повною перевіркою.'.format(BACKEND_NAMES.get(backend, backend))
    if tool in ('rtsp_check', 'onvif_read') and any(is_srt(camera) for camera in cameras):
        return 'Камери через SRT ({}) цей інструмент не перевіряє. Скористайтеся повною перевіркою.'.format(
            ', '.join(camera.name for camera in cameras if is_srt(camera)))
    return ''


def _choices(tool, dest):
    return next((a.choices for a in parser_of(tool)._actions if a.dest == dest), None) or ()


def setting_words(options, backend, transport):
    """The applied video values as the tools' words, those of this backend and transport over the common ones: the tools
    would read the last saved profile, and that may be another one."""
    values = {key: value for key, value in options.items() if key in PARAM_SPECS and value not in ('', None)
              and PARAM_SPECS[key].section == PIPELINE_ORDER[0] and key not in NOT_VALUES and key not in video_pairs.PAIR_KEYS}
    values.update(video_pairs.values(options, backend, transport))
    return [word for key, value in sorted(values.items()) for word in ('--set', '{}={}'.format(key, value))]


def camera_argv(tool, camera, url, source, variable):
    """(argv, env) for one camera; ``url``: its full address, a password included."""
    target, env = by_env(url, variable)
    argv = [target]
    if tool in WITH_VIDEO:
        argv += ['--backend', source.backend] + setting_words(source.options, source.backend, camera.transport)
        if tool == 'video_link_check':
            argv += ['--name', camera.name]
        if not is_srt(camera) and camera.transport in ('tcp', 'udp'):
            argv += ['--transport', camera.transport]
    return argv, env


# -- the table ------------------------------------------------------------------------------------------------
def _number(value, pattern='{:.1f}'):
    return MISSING if value is None else pattern.format(value).replace('.', ',')


def row_of(name, result, code):
    """(camera, opened, fps, delay, losses, verdict in plain words) from the tool's JSON and its exit code."""
    result = result or {}
    if 'opened' in result:                                   # rtsp_check
        frames, shown, sent = result.get('frames', 0), result.get('measured_fps'), result.get('stream_fps')
        delay, lost, frozen, tcp, damaged = None, None, 0.0, False, result.get('corrupted')
    else:                                                    # video_link_check
        part, packets = result.get('frames') or {}, result.get('packets') or {}
        frames, shown, sent = part.get('frames', 0), part.get('fps_shown'), packets.get('fps_in')
        delay = part.get('delay_p50_ms') if part.get('coded') else packets.get('delay_estimate_ms')
        lost = (result.get('logs') or {}).get('rtp_missed')
        frozen, tcp = part.get('frozen_s') or 0.0, 'prefer_tcp' in (result.get('warnings') or ())
        damaged = part.get('smeared')
    if not frames:
        opened = bool(result.get('opened'))
        return (name, 'так' if opened else 'ні', MISSING, MISSING, MISSING,
                'відкрилась, але жодного кадру не прийшло' if opened else
                'не працює: немає зв’язку, адреса чи пароль неправильні або інший транспорт (подробиці вище)')
    problems = []
    if result.get('ended_early'):
        problems.append('потік обірвався через {} с'.format(_number(result.get('watched_s'))))
    if result.get('reopens'):
        problems.append('відео переривалося (перепідключень {})'.format(result['reopens']))
    if damaged:
        problems.append('є биті кадри ({} із {})'.format(damaged, frames))
    if frozen >= 1.0:
        problems.append('є завмирання ({} с)'.format(_number(frozen)))
    if shown and sent and shown < 0.8 * sent:
        problems.append('приходить менше кадрів, ніж дає камера ({} із {})'.format(_number(shown), _number(sent)))
    if lost:
        problems.append('є втрати пакетів')
    if tcp:
        problems.append('на цьому каналі краще TCP')
    others = [w for w in result.get('warnings') or () if w != 'prefer_tcp']
    if others:
        problems.append('є поради щодо налаштувань камери (вище)')
    if code:
        problems.append('перевірка закінчилась з помилкою (вище)')
    return (name, 'так', _number(shown), MISSING if delay is None else '{:.0f} мс'.format(delay),
            MISSING if lost is None else str(lost), '; '.join(problems) or 'добре')


class CheckDialog(ToolDialog):
    """Several cameras one after another in one window, a table under the output at the end."""

    def __init__(self, tool, jobs, parent=None):
        """jobs: [(camera name, argv, env)]."""
        super().__init__('Перевірка: {}'.format(tool), parent)
        self.tool, self.jobs, self.rows = tool, list(jobs), []
        self._folder = tempfile.TemporaryDirectory(prefix='frameguard_check_', ignore_cleanup_errors=True)
        self._now, self._stopped = None, False
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setObjectName('videoCheckTable')
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        self.table.setWordWrap(True)
        self.table.hide()
        self.layout().addWidget(self.table)
        self.runner.finished.connect(self._one_finished)
        self.runner.stop_button.clicked.connect(self._stop)

    def begin(self):
        name, argv, env = self._now = self.jobs[len(self.rows)]
        if self.tool in WITH_VIDEO:
            argv = argv + ['--json', self._json()]
        self.runner._line('— камера {} ({} з {}) —'.format(name, len(self.rows) + 1, len(self.jobs)))
        self.runner.run(self.tool, argv, env=env)

    def _json(self):
        return os.path.join(self._folder.name, '{}.json'.format(len(self.rows)))

    def _stop(self):
        self._stopped = True                     # «Зупинити» ends the whole queue, not only this camera

    def _one_finished(self, code):
        if self._now is None:
            return
        name, self._now = self._now[0], None
        if self.tool in WITH_VIDEO:
            try:
                with open(self._json(), encoding='utf-8') as handle:
                    result = json.load(handle)
            except (OSError, ValueError) as error:
                log.info('no result of %s: %s', self.tool, error)
                result = None
            self.rows.append(row_of(name, result, code))
        else:
            self.rows.append((name, MISSING, MISSING, MISSING, MISSING,
                              'готово, результат вище' if code == 0 else 'не вдалося (подробиці вище)'))
        if len(self.rows) < len(self.jobs) and not self._stopped:
            QTimer.singleShot(0, self._next)     # the finished process is let go first
        else:
            self._show_table()

    def _next(self):
        if self._now is None and not self._stopped and self.isVisible():
            self.begin()

    def _show_table(self):
        self.table.setRowCount(len(self.rows))
        for r, row in enumerate(self.rows):
            for c, text in enumerate(row):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(r, c, item)
        self.table.show()
        self.layout().activate()                 # the widths first: the heights of wrapped lines follow them
        self.table.resizeRowsToContents()

    def done(self, result):
        self._now, self._stopped = None, True
        super().done(result)
        self._folder.cleanup()


class CameraToolForm(ToolForm):
    """A console tool on the checked cameras; its own address field only with «Інша адреса»."""

    def __init__(self, tool, about, page):
        super().__init__(tool, about, skip=FROM_SETTINGS)
        self.page = page
        self.refusal = _hint('')
        self.refusal.setObjectName('{}:refusal'.format(tool))
        self.full_check = QPushButton('Відкрити повну перевірку')
        self.full_check.setToolTip('Повна перевірка вміє всі бекенди та SRT.')
        self.full_check.clicked.connect(lambda: page.tabs.setCurrentWidget(page.forms['video_link_check']))
        self.what = QLabel('')
        self.what.setObjectName('{}:what'.format(tool))
        self.what.setToolTip('Бекенд і транспорт беруться з «Налаштування → Відео»; у камери може бути свій транспорт.')
        for widget in (self.refusal, self.full_check, self.what):
            self.layout().insertWidget(self.layout().indexOf(self.run_button), widget)

    def refresh(self):
        page, manual = self.page, self.page.other_address.isChecked()
        self.address_box.setVisible(manual)
        why = refusal(self.tool, page.source.backend, () if manual else page.checked_cameras())
        self.refusal.setText(why)
        self.refusal.setVisible(bool(why))
        self.full_check.setVisible(bool(why))
        self.what.setText(page.what_text() if self.tool in WITH_VIDEO else '')
        self.what.setVisible(self.tool in WITH_VIDEO)
        self.run_button.setEnabled(not why and (manual or bool(page.checked())))

    def run(self):
        page = self.page
        page.refresh()
        if not self.run_button.isEnabled():
            return None
        if page.other_address.isChecked():
            argv, env = self.command()
            if self.tool in WITH_VIDEO:
                argv += ['--backend', page.source.backend]
                argv += setting_words(page.source.options, page.source.backend, page.source.transport)
                if not any(str(v).lower().startswith('srt://') for v in env.values()):
                    argv += ['--transport', page.source.transport]
            jobs = [('інша адреса', argv, env)]
        else:
            jobs = []
            for camera in page.checked_cameras():
                argv, env = camera_argv(self.tool, camera, page.url_of(camera), page.source, SECRET_ENV.format(1))
                options, more = secret_options(self.options.values())
                jobs.append((camera.name, argv + self.options.argv(options), {**env, **more}))
        for _name, argv, env in jobs:
            privacy.register_arguments(list(env.values()), targets=True)
        if self.dialog is not None:
            self.dialog.done(0)                  # the previous run ends first: no process outlives its dialog
        self.dialog = CheckDialog(self.tool, jobs, self)
        self.dialog.runner.eye.setChecked(self.show_addresses)
        self.dialog.show()
        self.dialog.begin()
        return self.dialog


def secret_options(values):
    """As ui.settings_pages.split_secrets, with variable names that never meet the camera's own."""
    env, plain = {}, {}
    for dest, value in values.items():
        if dest == 'password' and isinstance(value, str) and value:
            plain[dest], extra = by_env(value, SECRET_ENV.format('PASSWORD'))
            env.update(extra)
        else:
            plain[dest] = value
    return plain, env


class VideoCheckPage(QWidget):
    def __init__(self, source=None, parent=None):
        """source(): a fresh Source; asked every time the page is shown and before every run."""
        super().__init__(parent)
        self._source = source or Source
        self.source = Source()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_hint('Перевірка камер відкритого профілю тими самими інструментами, що й у консолі. Бекенд і '
                               'транспорт — ті, що в «Налаштування → Відео». Також: ПКМ на камері → «Перевірити потік…».'))
        self.no_cameras = _hint('Немає камер для перевірки. Виберіть профіль робота або «Без робота» у верхньому рядку, '
                                'камери додаються в «Робот → Профіль». Або позначте «Інша адреса».')
        self.no_cameras.setObjectName('videoCheckNoCameras')
        layout.addWidget(self.no_cameras)
        self.camera_box = QWidget()
        box = QVBoxLayout(self.camera_box)
        box.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.check_all = QCheckBox('Усі камери')
        self.check_all.setObjectName('videoCheckAll')
        self.check_all.setTristate(True)
        self.check_all.setToolTip('[NEW] Перевірити всі камери профілю одну за одною.')
        self.check_all.clicked.connect(self._all_changed)
        self.check_all.toggled.connect(self._all_changed)          # set by a program too
        self.stream = QComboBox()
        self.stream.setObjectName('videoCheckStream')
        for value, text in STREAMS:
            self.stream.addItem(text, value)
        self.stream.setToolTip('[NEW] Який потік камери перевіряти. Камера без такого потоку перевіряється тим, який є.')
        row.addWidget(self.check_all)
        row.addStretch(1)
        row.addWidget(QLabel('Потік:'))
        row.addWidget(self.stream)
        box.addLayout(row)
        self.list = QListWidget()
        self.list.setObjectName('videoCheckCameras')
        self.list.setMaximumHeight(130)
        self.list.setToolTip('[NEW] Позначені камери перевіряються одна за одною.')
        self.list.itemChanged.connect(lambda _item: self._update())
        box.addWidget(self.list)
        layout.addWidget(self.camera_box)
        self.other_address = QCheckBox('Інша адреса')
        self.other_address.setObjectName('videoCheckOtherAddress')
        self.other_address.setToolTip('[NEW] Перевірити адресу, якої немає в профілі: поле з’явиться у формі нижче.')
        self.other_address.toggled.connect(lambda _on: self._update())
        layout.addWidget(self.other_address)
        self.busy = _hint(SHOWN_WARNING)
        self.busy.setObjectName('videoCheckBusy')
        layout.addWidget(self.busy)
        self.tabs = QTabWidget()
        self.tabs.setObjectName('videoCheckTabs')
        self.forms = {}
        for tool, about in CHECK_TOOLS:
            self.forms[tool] = CameraToolForm(tool, about, self)
            self.tabs.addTab(self.forms[tool], tool)
        layout.addWidget(self.tabs, 1)
        self.refresh()

    # -- the cameras -----------------------------------------------------------------------------------------
    def refresh(self):
        """The cameras and the video settings as they are now; check marks stay, new cameras are checked."""
        self.source = self._source()
        names, known, checked = [c.name for c in self.source.cameras], set(self.names()), set(self.checked())
        blocked = self.list.blockSignals(True)
        self.list.clear()
        for name in names:
            item = QListWidgetItem(name)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if name in checked or name not in known else Qt.CheckState.Unchecked)
            self.list.addItem(item)
        self.list.blockSignals(blocked)
        self._update()

    def _items(self):
        return [self.list.item(row) for row in range(self.list.count())]

    def names(self):
        return [item.text() for item in self._items()]

    def checked(self):
        return [item.text() for item in self._items() if item.checkState() == Qt.CheckState.Checked]

    def checked_cameras(self):
        wanted = set(self.checked())
        return [camera for camera in self.source.cameras if camera.name in wanted]

    def set_checked(self, names):
        blocked = self.list.blockSignals(True)
        for item in self._items():
            item.setCheckState(Qt.CheckState.Checked if item.text() in names else Qt.CheckState.Unchecked)
        self.list.blockSignals(blocked)
        self._update()

    def _all_changed(self, _on=False):
        self.set_checked([] if self.check_all.checkState() == Qt.CheckState.Unchecked else self.names())

    def url_of(self, camera):
        first, second = (camera.hd_url, camera.sd_url) if self.stream.currentData() == 'hd' else (camera.sd_url, camera.hd_url)
        return self.source.full_url(first or second)

    # -- what will be done -----------------------------------------------------------------------------------
    def _update(self):
        names, checked = self.names(), self.checked()
        blocked = self.check_all.blockSignals(True)
        self.check_all.setCheckState(Qt.CheckState.Unchecked if not checked else Qt.CheckState.Checked
                                     if len(checked) == len(names) else Qt.CheckState.PartiallyChecked)
        self.check_all.blockSignals(blocked)
        manual = self.other_address.isChecked()
        self.camera_box.setVisible(bool(names) and not manual)
        self.no_cameras.setVisible(not names and not manual)
        self.busy.setVisible(self.source.shown and not manual)
        for form in self.forms.values():
            form.refresh()

    @property
    def what(self):
        """The line above the button of the open tool: which backend and transport the check takes."""
        return self.tabs.currentWidget().what

    def what_text(self):
        return 'Перевірка: {} · {}'.format(BACKEND_NAMES.get(self.source.backend, self.source.backend),
                                           self._transports(self.other_address.isChecked()))

    def _transports(self, manual):
        used = [] if manual else [(c.name, 'SRT' if is_srt(c) else c.transport.upper()) for c in self.checked_cameras()]
        if len({transport for _name, transport in used}) > 1:
            return ', '.join('{}: {}'.format(*each) for each in used)
        return used[0][1] if used else self.source.transport.upper()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def shutdown(self):
        for form in self.forms.values():
            if form.dialog is not None:
                form.dialog.done(0)
