"""S11 E6: Робот → Профіль: the cameras of the robot profile (or of «без робота»): name, HD / SD URL, role,
transport. A typed password is never kept in the list: robot.camera_secrets stores it (Windows DPAPI) and the table
shows the URL without it. S10 U3 review: the addresses are masked (robot.privacy) until the eye button is pressed;
that shows them on this screen only (the journal and the files stay masked) and makes them editable. S16 B3: the eye
stays as it is when the same profile is loaded again."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from robot import privacy
from robot.camera_secrets import split_password
from robot.cameras import ROLES, Camera
from ui.camera_layout import add_order_actions

COLUMNS = ('Назва', 'HD URL', 'SD URL', 'Роль')
ROLE_TEXT = {'main': 'основна', 'extra': 'додаткова'}
URL_COLUMNS = (1, 2)
REAL = Qt.ItemDataRole.UserRole          # the real URL (without its password) behind a masked cell
TRANSPORT = REAL + 1                     # of the name cell: the transport the profile holds for this camera (S13 U6)
TOOLTIPS = (
    'Назва камери: так вона підписана на екрані й у журналі.',
    'URL основного (повного) потоку камери, rtsp://… або srt://…. Пароль можна вписати в URL: він зберігається '
    'окремо, зашифрований Windows (DPAPI) для цього користувача, і не потрапляє ні в профіль, ні в експорт.',
    'URL другого (меншого) потоку тієї ж камери: менше трафіку, дрібніша картинка. За замовчуванням показується '
    'саме він; HD — правою кнопкою на камері → «HD / SD».',
    'Основна камера — велика в розкладці і, якщо не вибрано іншої, камера детектора.',
)


class CameraListEditor(QWidget):
    saved = Signal(tuple)                    # the cameras (passwords taken out by the owner)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('cameraListEditor')
        layout = QVBoxLayout(self)
        self.heading = QLabel('Камери')
        self.heading.setObjectName('cardHeading')
        top = QHBoxLayout()
        top.addWidget(self.heading)
        top.addStretch(1)
        self.show_button = QToolButton()
        self.show_button.setObjectName('showAddressesButton')
        self.show_button.setText('👁 Показати адреси')
        self.show_button.setCheckable(True)
        self.show_button.setToolTip('Показати адреси камер лише на цьому екрані (у журналі й файлах вони '
                                    'лишаються замасковані). Щоб змінити адресу, спершу натисніть цю кнопку. '
                                    'Пароль не показується ніколи: він зберігається окремо, зашифрований Windows.')
        self.show_button.toggled.connect(self._render_urls)
        top.addWidget(self.show_button)
        layout.addLayout(top)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setObjectName('cameraTable')
        self.table.setHorizontalHeaderLabels(COLUMNS)
        for column, tip in enumerate(TOOLTIPS):
            self.table.horizontalHeaderItem(column).setToolTip(tip)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.arrange = None                  # S14 C2: (can(name), bring(name, front)) of the camera area
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_menu)
        layout.addWidget(self.table, 1)
        buttons = QHBoxLayout()
        self.add_button = QPushButton('Додати камеру')
        self.add_button.setToolTip('Новий рядок: назва, HD і (за бажанням) SD URL, роль. Транспорт (TCP / UDP) — '
                                   'у «Налаштування → Відео».')
        self.add_button.clicked.connect(lambda: self.add_row(None))
        self.remove_button = QPushButton('Видалити вибрану')
        self.remove_button.setToolTip('Прибрати вибрану камеру зі списку (збережеться з «Зберегти камери» або '
                                      'з наступним «Підключити відео»).')
        self.remove_button.clicked.connect(self._remove_selected)
        self.save_button = QPushButton('Зберегти камери')
        self.save_button.setObjectName('primaryButton')
        self.save_button.setToolTip('Зберегти список у профіль робота (або у список «без робота»). Паролі — '
                                    'окремо, зашифровані Windows.')
        self.save_button.clicked.connect(self._save)
        for button in (self.add_button, self.remove_button, self.save_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.error_label = QLabel('')
        self.error_label.setObjectName('hintLabel')
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        self._shown = {}                     # row -> (stream, plate) of an existing camera: not columns of the table
        self._loaded = ()                    # the list as last set: dirty() compares with it
        self.owner = None                    # the profile it belongs to
        self._rendering = False
        self.new_transport = 'tcp'           # the transport of the video settings
        self.table.itemChanged.connect(self._typed)

    def menu_for(self, name):
        """Which camera lies on which: here also a camera that another one hides completely can be reached."""
        menu = QMenu(self)
        can, bring = self.arrange or (lambda _name: False, lambda _name, _front: None)
        actions = add_order_actions(menu, lambda front: bring(name, front))
        if not can(name):
            for action in actions:
                action.setEnabled(False)
            menu.addAction('Порядок камер є лише в розкладці «Власна»').setEnabled(False)
        return menu

    def _show_menu(self, position):
        row = self.table.rowAt(position.y())
        if row >= 0:
            self.menu_for(self._cell(row, 0)).exec(self.table.viewport().mapToGlobal(position))

    def set_cameras(self, cameras, title='Камери', owner=None):
        """``owner``: whose list it is; another one's (or an unnamed one) starts masked."""
        self.heading.setText(title)
        if owner is None or owner != self.owner:
            self.show_button.setChecked(False)
        self.owner = owner
        self.table.setRowCount(0)
        self._shown = {}
        for camera in cameras:
            self.add_row(camera)
        self.error_label.setText('')
        self._loaded = self._rows()

    def _rows(self):
        return tuple((self._cell(row, 0), self._cell(row, 1), self._cell(row, 2),
                      self.table.cellWidget(row, 3).currentData(), self._transport(row))
                     for row in range(self.table.rowCount()))

    def dirty(self):
        """Edited since it was loaded and not saved (S13 A4: «Підключити відео» saves it first)."""
        return self._rows() != self._loaded

    def add_row(self, camera):
        new = camera is None
        if new:
            self.show_button.setChecked(True)       # a new camera: its addresses are typed, so they are shown
        row = self.table.rowCount()
        self.table.insertRow(row)
        camera = camera or Camera('камера {}'.format(row + 1), role='main' if row == 0 else 'extra')
        self._rendering = True
        try:
            for column, text in enumerate((camera.name, split_password(camera.hd_url)[0],
                                           split_password(camera.sd_url)[0])):
                item = QTableWidgetItem(text)
                if column in URL_COLUMNS:
                    item.setData(REAL, text)
                self.table.setItem(row, column, item)
        finally:
            self._rendering = False
        self._render_row(row)
        role = QComboBox()
        for value in ROLES:
            role.addItem(ROLE_TEXT[value], value)
        role.setCurrentIndex(role.findData(camera.role))
        role.setToolTip(TOOLTIPS[3])
        self.table.setCellWidget(row, 3, role)
        self.table.item(row, 0).setData(TRANSPORT, None if new else camera.transport)
        self._shown[row] = camera.shown, camera.show_data

    def _transport(self, row):
        """S13 U6: srt:// is known from the link; else what the profile holds; a new camera: the video settings'."""
        if any(self._cell(row, column).lower().startswith('srt://') for column in URL_COLUMNS):
            return 'srt'
        stored = self.table.item(row, 0).data(TRANSPORT) if self.table.item(row, 0) is not None else None
        return stored if stored in ('tcp', 'udp') else self.new_transport

    def set_transport(self, name, transport):
        """Reflect a tile choice without discarding edits to other fields."""
        for row in range(self.table.rowCount()):
            if self._cell(row, 0) == name:
                self.table.item(row, 0).setData(TRANSPORT, transport)
                self._loaded = tuple(r[:4] + (transport,) if r[0] == name else r for r in self._loaded)
                return

    def set_show_data(self, name, on):
        """S15 V4: the check mark of the camera's menu; saving the list must not take it back."""
        for row in range(self.table.rowCount()):
            if self._cell(row, 0) == name and row in self._shown:
                self._shown[row] = self._shown[row][0], on

    def _render_row(self, row):
        show = self.show_button.isChecked()
        self._rendering = True
        try:
            for column in URL_COLUMNS:
                item = self.table.item(row, column)
                if item is None:
                    continue
                real = item.data(REAL) or ''
                item.setText(split_password(real)[0] if show else privacy.mask(real))
                flags = item.flags()
                item.setFlags(flags | Qt.ItemFlag.ItemIsEditable if show else flags & ~Qt.ItemFlag.ItemIsEditable)
        finally:
            self._rendering = False

    def _render_urls(self, _checked=None):
        for row in range(self.table.rowCount()):
            self._render_row(row)

    def _typed(self, item):
        """A URL typed while the addresses are shown is the real one."""
        if not self._rendering and item.column() in URL_COLUMNS and self.show_button.isChecked():
            self._rendering = True
            try:
                item.setData(REAL, item.text())
                item.setText(split_password(item.data(REAL))[0])
            finally:
                self._rendering = False

    def _remove_selected(self):
        row = self.table.currentRow()
        if row >= 0:
            was_main = self.table.cellWidget(row, 3).currentData() == 'main'
            self.table.removeRow(row)
            self._shown = {r if r < row else r - 1: v for r, v in self._shown.items() if r != row}
            roles = [self.table.cellWidget(r, 3) for r in range(self.table.rowCount())]
            if was_main and roles and not any(role.currentData() == 'main' for role in roles):
                roles[0].setCurrentIndex(roles[0].findData('main'))     # S13 A4: the list stays valid

    def cameras(self):
        """The cameras as typed (the URLs may still hold a password). ValueError (Ukrainian) for a bad row."""
        cameras, names = [], set()
        for row in range(self.table.rowCount()):
            text = [self._cell(row, c) for c in range(3)]
            name, hd, sd = text
            if not (name or hd or sd):
                continue
            if name in names:
                raise ValueError('дві камери з назвою «{}»'.format(name))
            for url in (hd, sd):
                if url and not url.lower().startswith(('rtsp://', 'rtsps://', 'srt://')):
                    raise ValueError('камера «{}»: URL має починатися з rtsp://, rtsps:// або srt://'.format(name))
            names.add(name)
            cameras.append(Camera(name, hd, self.table.cellWidget(row, 3).currentData(), sd,
                                  self._transport(row), *self._shown.get(row, ('sd', None))))
        if cameras and not any(c.role == 'main' for c in cameras):
            raise ValueError('позначте одну камеру як основну')
        return tuple(cameras)

    def _cell(self, row, column):
        item = self.table.item(row, column)
        if item is None:
            return ''
        return ((item.data(REAL) or '') if column in URL_COLUMNS else item.text()).strip()

    def _save(self):
        self.save()

    def save(self):
        """«Зберегти камери»; False when a row is wrong (the reason is in error_label)."""
        try:
            cameras = self.cameras()
        except ValueError as error:
            self.error_label.setText('Не збережено: {}'.format(error))
            return False
        self.error_label.setText('')
        self.saved.emit(cameras)
        return True
