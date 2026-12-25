"""S13 U1-U3, U5, S14 C1, C2: the camera area of Керування. A tile is only the picture: it has the shape of its video, its
name and state are a small label over a corner.

Layouts: 'main_side' (main camera as big as possible, the others in a strip at the side), 'grid' (equal cells, the number
of columns that shows the most picture), 'windows' (the main camera here, each other one in a window of its own),
'custom' (hold the left button on a picture to move it, drag an edge or a corner to resize it; places and order are saved
per robot as fractions of the area). Only in 'custom' a camera may have any shape: the picture is stretched over its whole
window, Shift keeps the proportions, edges snap to the area and to other cameras. Which camera lies on which changes only
with «На передній план» / «На задній план». Right-click on any camera opens its menu. While ROI zones are edited the mouse
belongs to the zones. Double-click stays for ROI (on the detector camera's canvas).
"""
import math

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QFrame, QLabel, QMenu, QVBoxLayout, QWidget

from robot.cameras import Layout
from ui.video_plate import MENU_TEXT

GAP = 6
STRIP_SHARE = 0.2           # main_side: at least this share of the width for the other cameras
EDGE = 9                    # px: a press this close to an edge of the picture resizes it (custom)
MIN_WIDTH, MIN_HEIGHT = 120, 68
DRAG_START = 4              # px: less than this is a click, it moves nothing
SNAP = 8                    # px: an edge this close to the area's or another camera's edge goes onto it (custom)
DEFAULT_ASPECT = 16.0 / 9.0
SHAPE_CHECK_MS = 100
NEW_SHARE = 0.28            # custom: the width of a camera that has no place yet
MESSAGE_MS = 2500
STREAM_TEXT = {'hd': 'HD', 'sd': 'SD'}
TAG_STYLE = 'background: rgba(8, 13, 22, 150); color: #e8eef7; border-radius: 4px; padding: 1px 6px;'
ALERT_STYLE = ('background: rgba(190, 25, 25, 215); color: white; border-radius: 4px; padding: 3px 10px; '
               'font-weight: bold;')


def fit(aspect, cell):
    """The largest rectangle of this shape in the middle of the cell (x, y, w, h)."""
    x, y, w, h = cell
    width = min(w, h * aspect)
    height = width / aspect
    return x + (w - width) / 2.0, y + (h - height) / 2.0, width, height


def reshape(rect, aspect, width, height):
    """The same centre and area in another shape, inside the area of ``width`` x ``height``."""
    x, y, w, h = rect
    new_w = math.sqrt(max(1.0, w * h) * aspect)
    new_w = min(new_w, width, height * aspect)
    new_h = new_w / aspect
    left = min(max(0.0, x + (w - new_w) / 2.0), width - new_w)
    top = min(max(0.0, y + (h - new_h) / 2.0), height - new_h)
    return left, top, new_w, new_h


def snapped(edges, lines):
    """How far one of the ``edges`` has to move to lie on its nearest line, 0 when none is near."""
    near = min((line - edge for edge in edges for line in lines), key=abs, default=0)
    return near if abs(near) <= SNAP else 0


def _rounded(rects):
    """Whole pixels; the far edges are never rounded past themselves: nothing sticks out of the area."""
    return {name: (round(x), round(y), min(round(w), math.floor(x + w + 0.5) - round(x)),
                   min(round(h), math.floor(y + h + 0.5) - round(y))) for name, (x, y, w, h) in rects.items()}


def preset_rects(preset, names, main, width, height, gap=GAP, aspects=None):
    """{name: (x, y, w, h)} in pixels for a built-in layout; 'windows' places only the main camera."""
    names = list(names)
    if not names or width <= 0 or height <= 0:
        return {}
    shape = lambda name: (aspects or {}).get(name) or DEFAULT_ASPECT
    main = main if main in names else names[0]
    others = [name for name in names if name != main]
    if preset == 'windows' or not others:
        return _rounded({main: fit(shape(main), (0, 0, width, height))})
    if preset == 'grid':
        ordered, best = [main] + others, None
        for cols in range(1, len(ordered) + 1):
            rows = math.ceil(len(ordered) / cols)
            cell_w, cell_h = (width - gap * (cols - 1)) / cols, (height - gap * (rows - 1)) / rows
            if cell_w <= 0 or cell_h <= 0:
                continue
            rects = {}
            for i, name in enumerate(ordered):
                row, col = divmod(i, cols)
                in_row = min(cols, len(ordered) - row * cols)
                left = (cols - in_row) * (cell_w + gap) / 2.0            # a shorter last row stands in the middle
                rects[name] = fit(shape(name), (left + col * (cell_w + gap), row * (cell_h + gap), cell_w, cell_h))
            shown = sum(w * h for _x, _y, w, h in rects.values())
            if best is None or shown > best[0]:
                best = shown, rects
        return _rounded(best[1])
    main_w = min(height * shape(main), width - gap - width * STRIP_SHARE)
    cell_h = (height - gap * (len(others) - 1)) / len(others)
    strip = min(width - gap - main_w, max(cell_h * shape(name) for name in others))
    left = (width - main_w - gap - strip) / 2.0
    rects = {main: fit(shape(main), (left, 0, main_w, height))}
    for i, name in enumerate(others):
        rects[name] = fit(shape(name), (left + main_w + gap, i * (cell_h + gap), strip, cell_h))
    return _rounded(rects)


def free_place(taken, aspect, width, height):
    """A small rectangle where it covers the least of the others (a camera without a saved place)."""
    w = min(width * NEW_SHARE, height * NEW_SHARE * aspect * 1.5)
    h, best = w / aspect, None
    for row in range(7):
        for col in range(7):
            x, y = (width - w) * (6 - col) / 6.0, (height - h) * (6 - row) / 6.0
            covered = sum(max(0.0, min(x + w, a + c) - max(x, a)) * max(0.0, min(y + h, b + d) - max(y, b))
                          for a, b, c, d in taken)
            if best is None or covered < best[0] - 1e-6:
                best = covered, (x, y, w, h)
    return best[1]


def to_fractions(rect, width, height):
    x, y, w, h = rect
    return (x / width, y / height, w / width, h / height)


def from_fractions(fractions, width, height):
    x, y, w, h = fractions
    return (x * width, y * height, w * width, h * height)


def add_order_actions(menu, bring):
    """The two commands of S14 C2, the same for a camera's own menu and for the camera list."""
    actions = [menu.addAction('На передній план'), menu.addAction('На задній план')]
    for action, front in zip(actions, (True, False)):
        action.triggered.connect(lambda _checked=False, front=front: bring(front))
    return actions


class CameraTile(QFrame):
    """One camera: its canvas on the whole tile, labels over the picture."""
    menuRequested = Signal(str, QPoint)
    edited = Signal(str)                     # moved / resized by hand

    def __init__(self, name, canvas, parent=None):
        super().__init__(parent)
        self.name = name
        self.setObjectName('cameraTile')
        self.setFrameShape(QFrame.Shape.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.aspect = DEFAULT_ASPECT         # of the picture; the first frame corrects it
        self.editable = False
        self._drag = None                    # (mode, press global pos, start geometry)
        self.stream, self.state = 'sd', ''
        self._text = name
        self.title = self._overlay('cameraTileTitle', TAG_STYLE)
        self.alert = self._overlay('cameraTileAlert', ALERT_STYLE)
        self.hint = self._overlay('cameraTileHint', TAG_STYLE)
        self.canvas = None
        self.set_canvas(canvas)

    def _overlay(self, name, style):
        label = QLabel(self)
        label.setObjectName(name)
        label.setStyleSheet(style)
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        label.hide()
        return label

    # -- the canvas ------------------------------------------------------------------------------------------
    def holds(self, canvas):
        """The canvas is really inside this tile: another window may have taken it since (S13 A2)."""
        return self.canvas is canvas and canvas.parentWidget() is self

    def release_canvas(self):
        """Give the canvas back, unless it already lives elsewhere."""
        if self.canvas is not None:
            self.canvas.removeEventFilter(self)
            self.set_stretched(False)            # elsewhere it shows the video's own shape
            if self.canvas.parentWidget() is self:
                self.layout().removeWidget(self.canvas)
                self.canvas.setParent(None)
        self.canvas = None

    def set_canvas(self, canvas):
        self.release_canvas()
        self.canvas = canvas
        self.layout().addWidget(canvas, 1)
        canvas.installEventFilter(self)
        canvas.show()
        self._place_labels()

    def picture_shape(self):
        shape = getattr(self.canvas, 'picture_shape', None)
        return shape() if shape is not None else None

    def set_stretched(self, on):
        """The picture fills the tile whatever its shape (custom layout)."""
        change = getattr(self.canvas, 'set_stretched', None)
        if change is not None:
            change(on)

    def editing_zones(self):
        return bool(getattr(self.canvas, 'draw_mode', False))

    # -- labels ----------------------------------------------------------------------------------------------
    def set_info(self, stream=None, state=None, main=False, detector=False):
        if stream is not None:
            self.stream = stream
        if state is not None:
            self.state = state
        marks = [STREAM_TEXT.get(self.stream, self.stream)]
        if main:
            marks.append('основна')
        if detector:
            marks.append('детектор')
        self._text = '{} · {}'.format(self.name, ' · '.join(marks)) + (' · ' + self.state if self.state else '')
        self._place_labels()

    def set_alert(self, text):
        """The detector's alert over the picture ('' = none)."""
        if self.alert.text() != text:
            self.alert.setText(text)
            self._place_labels()

    def set_hint(self, text):
        """ROI help, only while zones are edited."""
        if self.hint.text() != text:
            self.hint.setText(text)
            self._place_labels()

    def _place_labels(self):
        room = max(20, self.width() - 12)
        shown = self.title.fontMetrics().elidedText(self._text, Qt.TextElideMode.ElideRight, room - 14)
        if self.title.text() != shown:
            self.title.setText(shown)
        self.title.setVisible(True)
        self.title.adjustSize()
        self.title.move(self.width() - self.title.width() - 6, 6)
        for label, y in ((self.alert, self.title.height() + 12), (self.hint, None)):
            label.setVisible(bool(label.text()))
            label.setWordWrap(label.sizeHint().width() > room)
            label.setMaximumWidth(room)
            label.adjustSize()
            label.move((self.width() - label.width()) // 2, self.height() - label.height() - 6 if y is None else y)
        for label in (self.title, self.alert, self.hint):
            label.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_labels()

    # -- the mouse -------------------------------------------------------------------------------------------
    def eventFilter(self, watched, event):
        """The canvas fills the tile, so its mouse is the tile's, except while zones are drawn on it."""
        if watched is not self.canvas or self.editing_zones():
            return False
        kind = event.type()
        if kind == QEvent.Type.ContextMenu:
            self.menuRequested.emit(self.name, event.globalPos())
            return True
        if not self.editable:
            return False
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._drag = (self._edge(event.position().toPoint()) or 'move', event.globalPosition().toPoint(),
                          QRect(self.geometry()))
            return True
        if kind == QEvent.Type.MouseMove:
            if self._drag is None:
                self._cursor(self._edge(event.position().toPoint()))
                return False
            self._dragged(event.globalPosition().toPoint(),
                          bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
            return True
        if kind == QEvent.Type.MouseButtonRelease and self._drag is not None:
            self._drag = None
            self.edited.emit(self.name)
            return True
        return False

    def contextMenuEvent(self, event):
        self.menuRequested.emit(self.name, event.globalPos())
        event.accept()

    def _edge(self, pos):
        return ''.join(side for side, hit in (
            ('t', pos.y() <= EDGE), ('b', pos.y() >= self.height() - EDGE),
            ('l', pos.x() <= EDGE), ('r', pos.x() >= self.width() - EDGE)) if hit)

    def _cursor(self, edge):
        shape = {'t': Qt.CursorShape.SizeVerCursor, 'b': Qt.CursorShape.SizeVerCursor,
                 'l': Qt.CursorShape.SizeHorCursor, 'r': Qt.CursorShape.SizeHorCursor,
                 'tl': Qt.CursorShape.SizeFDiagCursor, 'br': Qt.CursorShape.SizeFDiagCursor,
                 'tr': Qt.CursorShape.SizeBDiagCursor, 'bl': Qt.CursorShape.SizeBDiagCursor}.get(
            edge, Qt.CursorShape.ArrowCursor)
        if self.canvas.cursor().shape() != shape:
            self.canvas.setCursor(shape)

    def _lines(self):
        """(x, y) of the edges another edge may snap to: the area's and those of the other cameras."""
        area = self.parentWidget()
        others = [t.geometry() for t in area.findChildren(CameraTile, options=Qt.FindChildOption.FindDirectChildrenOnly)
                  if t is not self and t.isVisible()]
        return ([0, area.width()] + [x for g in others for x in (g.x(), g.x() + g.width())],
                [0, area.height()] + [y for g in others for y in (g.y(), g.y() + g.height())])

    def _dragged(self, position, keep_shape=False):
        mode, start, old = self._drag
        delta = position - start
        if self.geometry() == old and delta.manhattanLength() < DRAG_START:
            return
        area = self.parentWidget().rect()
        xs, ys = self._lines()
        if mode == 'move':
            x, y = old.x() + delta.x(), old.y() + delta.y()
            x += snapped((x, x + old.width()), xs)
            y += snapped((y, y + old.height()), ys)
            self.move(min(max(0, x), max(0, area.width() - old.width())),
                      min(max(0, y), max(0, area.height() - old.height())))
            return
        left, top, right, bottom = old.x(), old.y(), old.x() + old.width(), old.y() + old.height()
        if keep_shape:
            return self.setGeometry(*self._same_shape(mode, delta, old, area))
        if 'l' in mode:
            left = max(0, min(left + delta.x(), right - MIN_WIDTH))
            left += snapped((left,), [x for x in xs if x <= right - MIN_WIDTH])
        if 'r' in mode:
            right = min(area.width(), max(right + delta.x(), left + MIN_WIDTH))
            right += snapped((right,), [x for x in xs if x >= left + MIN_WIDTH])
        if 't' in mode:
            top = max(0, min(top + delta.y(), bottom - MIN_HEIGHT))
            top += snapped((top,), [y for y in ys if y <= bottom - MIN_HEIGHT])
        if 'b' in mode:
            bottom = min(area.height(), max(bottom + delta.y(), top + MIN_HEIGHT))
            bottom += snapped((bottom,), [y for y in ys if y >= top + MIN_HEIGHT])
        self.setGeometry(left, top, right - left, bottom - top)

    @staticmethod
    def _same_shape(mode, delta, old, area):
        """Shift: the edge under the mouse gives the size, the opposite one stays, the proportions stay."""
        shape = old.width() / max(1, old.height())
        wide = old.width() + (delta.x() if 'r' in mode else -delta.x() if 'l' in mode else 0)
        high = old.height() + (delta.y() if 'b' in mode else -delta.y() if 't' in mode else 0)
        if not {'l', 'r'} & set(mode):
            wide = high * shape
        elif {'t', 'b'} & set(mode):
            wide = max(wide, high * shape)
        right, bottom = old.x() + old.width(), old.y() + old.height()
        room_w = right if 'l' in mode else area.width() - old.x()
        room_h = bottom if 't' in mode else area.height() - old.y()
        wide = max(min(MIN_WIDTH, room_w), min(wide, room_w, room_h * shape))
        size = round(wide), round(wide / shape)
        return right - size[0] if 'l' in mode else old.x(), bottom - size[1] if 't' in mode else old.y(), *size


class CameraWindow(QWidget):
    """An extra camera in a normal window; the window takes the shape of its video after every resize."""
    closed = Signal(str)
    placed = Signal(str)

    def __init__(self, name):
        super().__init__(None, Qt.WindowType.Window)
        self.name, self.tile = name, None
        self.setObjectName('cameraWindow')
        self.setWindowTitle('Frameguard · камера {}'.format(name))
        self.setStyleSheet('#cameraWindow { background: #080d16; }')
        self.resize(640, 360)
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(200)
        self._settle.timeout.connect(self._settled)

    def take(self, tile):
        self.tile = tile
        tile.setParent(self)
        self.place()
        tile.show()

    def place(self):
        if self.tile is not None and self.tile.parentWidget() is self:
            self.tile.setGeometry(QRect(*(round(v) for v in fit(self.tile.aspect, (0, 0, self.width(), self.height())))))

    def take_shape(self):
        """Another picture shape: the centre and the area of the window stay, its title bar never leaves the screen."""
        if self.isMaximized() or self.isFullScreen():
            return self.place()
        old, aspect = self.geometry(), self.tile.aspect
        width = math.sqrt(old.width() * old.height() * aspect)
        size = QSize(round(width), round(width / aspect))
        corner = old.center() - QPoint(size.width() // 2, size.height() // 2)
        screen, frame = self.screen().availableGeometry(), self.frameGeometry()
        corner.setX(max(corner.x(), min(old.x(), screen.x() + old.x() - frame.x())))
        corner.setY(max(corner.y(), min(old.y(), screen.y() + old.y() - frame.y())))      # below the title bar
        self.setGeometry(QRect(corner, size))

    def _settled(self):
        if self.tile is None or not self.isVisible():
            return
        if not self.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
            height = round(self.width() / self.tile.aspect)
            if abs(height - self.height()) > 1:
                self.resize(self.width(), height)
        self.placed.emit(self.name)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.place()
        self._settle.start()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._settle.start()

    def closeEvent(self, event):
        self.closed.emit(self.name)
        super().closeEvent(event)


class CameraArea(QWidget):
    """Tiles placed by geometry (no QLayout: custom rectangles may overlap)."""
    makeMain = Signal(str)
    toggleStream = Signal(str)
    changeTransport = Signal(str, str)
    checkStream = Signal(str)
    showData = Signal(str, bool)             # S15 V4: the plate with ms, loss, kbit/s on this camera
    reconnect = Signal(str)
    layoutEdited = Signal()
    windowPlaced = Signal(str, tuple)        # 'windows': camera name, (x, y, w, h) on the screen

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('cameraArea')
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.tiles = {}                      # name -> CameraTile, in camera order
        self.transport_for = None            # read on menu open, including unsaved session cameras
        self.data_shown_for = None           # name -> (on, tooltip) or None: no such entry (a camera of no profile)
        self.windows = {}                    # 'windows' preset: name -> its top-level window
        self.window_places = {}              # name -> (x, y, w, h), where the user left it
        self._closed_windows = set()
        self.layout_ = Layout()
        self.main = ''
        self.reference = None                # driving mode: the size of the area before it; nothing is moved by hand
        self._custom = {}                    # name -> fractions, back to front
        self._guessed = set()                # cameras the program has placed: again when their real shape is known
        self._message = QLabel(self)
        self._message.setObjectName('cameraAreaMessage')
        self._message.setStyleSheet(TAG_STYLE)
        self._message.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._message.hide()
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.timeout.connect(self._message.hide)
        self._shapes = QTimer(self)
        self._shapes.timeout.connect(self.check_shapes)
        self._shapes.start(SHAPE_CHECK_MS)

    # -- tiles ---------------------------------------------------------------------------------------------
    def set_cameras(self, tiles, main):
        """tiles: [(name, canvas)] in order; existing tiles of the same name keep their tile widget."""
        names = [name for name, _canvas in tiles]
        for name in list(self.tiles):
            if name not in names:
                self._drop_window(name)
                tile = self.tiles.pop(name)
                tile.release_canvas()
                tile.setParent(None)
                tile.deleteLater()
        for name, canvas in tiles:
            tile = self.tiles.get(name)
            if tile is None:
                tile = CameraTile(name, canvas, self)
                tile.menuRequested.connect(self._show_menu)
                tile.edited.connect(self._tile_edited)
                self.tiles[name] = tile
            elif not tile.holds(canvas):
                tile.set_canvas(canvas)
            tile.show()
        self.tiles = {name: self.tiles[name] for name in names}
        self.main = main if main in self.tiles else (names[0] if names else '')
        self.check_shapes(place=False)
        self.relayout()

    def set_layout(self, layout):
        self.layout_ = layout
        self._custom, self._guessed = dict(layout.rects), set()
        self._closed_windows.clear()
        self.relayout()
        if any(self.tiles[n].picture_shape() for n in self._guessed if n in self.tiles):
            self.layoutEdited.emit()             # a new camera has got a place in front: it keeps it from now on

    def on_screen(self):
        """The arrangement as it is seen now, as a custom layout, back to front."""
        width, height = max(1, self.width()), max(1, self.height())
        order = [n for n in self._custom if n in self.tiles] + [n for n in self.tiles if n not in self._custom]
        if self.layout_.preset != 'custom':
            order = [self.main] + [n for n in self.tiles if n != self.main]
        return Layout('custom', tuple(
            (name, to_fractions((t.x(), t.y(), t.width(), t.height()), width, height))
            for name, t in ((n, self.tiles[n]) for n in order if n in self.tiles) if t.parentWidget() is self))

    def arrangement(self):
        """What «Зберегти як розкладку» stores: the picture as «власна»; windows of their own stay that layout."""
        if self.layout_.preset == 'windows':
            return self.layout_
        if self.layout_.preset == 'custom' and self.reference is not None:
            return Layout('custom', tuple(self._custom.items()))
        return self.on_screen()

    def current_layout(self):
        """The layout as shown; for 'custom', the rectangles as now placed (fractions of the area)."""
        return self.on_screen() if self.layout_.preset == 'custom' and self.reference is None else self.layout_

    def check_shapes(self, place=True):
        """Another picture shape (the first frame, HD <-> SD): the tile takes it, except in the custom layout."""
        changed = set()
        for tile in self.tiles.values():
            shape = tile.picture_shape()
            if shape and abs(shape / tile.aspect - 1.0) > 0.005:
                tile.aspect = shape
                changed.add(tile.name)
        if changed and place:
            self.relayout()
            for name in changed & set(self.windows):
                self.windows[name].take_shape()
            if changed & self._guessed:
                self.layoutEdited.emit()

    def _custom_rects(self, width, height):
        """Exactly the saved places, whatever the shape of the video; a camera without one gets a free one in front."""
        rects = {name: from_fractions(self._custom[name], width, height) for name in self._custom
                 if name in self.tiles and name not in self._guessed}
        for name in self.tiles:
            if name not in rects:                # until it is moved by hand it follows the shape of its video
                rects[name] = free_place(list(rects.values()), self.tiles[name].aspect, width, height)
                self._custom[name] = to_fractions(rects[name], width, height)
                self._guessed.add(name)
        return _rounded(rects)

    def relayout(self):
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return                           # not laid out yet (hidden tab, minimised): nothing to place
        preset = self.layout_.preset
        if preset == 'windows' and self.reference is not None:
            preset = 'main_side'             # «Режим їзди» covers the screen: every camera is in it
        custom = preset == 'custom'
        rects = self._custom_rects(width, height) if custom else preset_rects(
            preset, list(self.tiles), self.main, width, height,
            aspects={name: tile.aspect for name, tile in self.tiles.items()})
        for name, tile in self.tiles.items():
            tile.editable = custom and self.reference is None
            tile.set_stretched(custom)
            if not tile.editable and tile.canvas is not None and not tile.editing_zones():
                tile.canvas.unsetCursor()
            if name in rects:
                self._drop_window(name)
                if tile.parentWidget() is not self:
                    tile.setParent(self)
                tile.setGeometry(QRect(*rects[name]))
                tile.show()
            else:
                self._to_window(name, tile)
        for name in self._custom if custom else ():
            if name in self.tiles:
                self.tiles[name].raise_()
        self._message.raise_()

    # -- windows -------------------------------------------------------------------------------------------
    def _to_window(self, name, tile):
        window = self.windows.get(name)
        if window is None:
            window = CameraWindow(name)
            place = self.window_places.get(name)
            if place and QGuiApplication.screenAt(QPoint(place[0] + place[2] // 2, place[1] + 20)) is not None:
                window.setGeometry(*place)       # only while that screen is still there
            window.closed.connect(self._window_closed)
            window.placed.connect(self._window_placed)
            self.windows[name] = window
        if tile.parentWidget() is not window:
            window.take(tile)
        if self.isVisible() and name not in self._closed_windows:
            window.show()

    def _window_closed(self, name):
        """Its video goes on; the window comes back with «Показати вікна камер» or the next choice of a layout."""
        self._closed_windows.add(name)

    def _window_placed(self, name):
        rect = self.windows[name].geometry() if name in self.windows else None
        if rect is not None:
            self.window_places[name] = (rect.x(), rect.y(), rect.width(), rect.height())
            self.windowPlaced.emit(name, self.window_places[name])

    def show_windows(self):
        self._closed_windows.clear()
        for window in self.windows.values():
            window.show()

    def _drop_window(self, name):
        window = self.windows.pop(name, None)
        if window is not None:
            tile = self.tiles.get(name)
            if tile is not None and tile.parentWidget() is window:
                tile.setParent(self)
            window.tile = None
            window.closed.disconnect(self._window_closed)
            window.close()
            window.deleteLater()

    def close_windows(self):
        for name in list(self.windows):
            self._drop_window(name)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.relayout()
        self._place_message()

    def showEvent(self, event):
        super().showEvent(event)
        self.show_windows()

    def _tile_edited(self, name):
        tile = self.tiles[name]                  # its place among the others stays (S14 C2)
        self._place_custom(name, (tile.x(), tile.y(), tile.width(), tile.height()))

    def _place_custom(self, name, rect):
        self._custom[name] = to_fractions(rect, max(1, self.width()), max(1, self.height()))
        self._guessed.discard(name)
        self.relayout()
        self.layoutEdited.emit()

    def can_arrange(self, name):
        """The order and the free size belong to the custom layout, and not to the driving mode."""
        return self.layout_.preset == 'custom' and self.reference is None and name in self.tiles

    def bring(self, name, front):
        """«На передній план» / «На задній план»: the only thing that changes which camera lies on which."""
        if not self.can_arrange(name):
            return
        rect = self._custom.pop(name)
        self._custom = {**self._custom, name: rect} if front else {name: rect, **self._custom}
        self.relayout()
        self.layoutEdited.emit()

    def fill_area(self, name):
        if self.can_arrange(name):
            self._place_custom(name, (0, 0, self.width(), self.height()))

    def restore_shape(self, name):
        if self.can_arrange(name):
            tile = self.tiles[name]
            self._place_custom(name, reshape((tile.x(), tile.y(), tile.width(), tile.height()), tile.aspect,
                                             self.width(), self.height()))

    # -- a short word to the operator ------------------------------------------------------------------------
    def show_message(self, text):
        self._message.setText(text)
        self._message.adjustSize()
        self._message.show()
        self._place_message()
        self._message_timer.start(MESSAGE_MS)

    def _place_message(self):
        self._message.move((self.width() - self._message.width()) // 2, self.height() - self._message.height() - 14)
        self._message.raise_()

    # -- menu ----------------------------------------------------------------------------------------------
    def menu_for(self, name):
        tile = self.tiles[name]
        menu = QMenu(self)
        main = menu.addAction('Зробити основною')
        main.setEnabled(name != self.main)
        main.triggered.connect(lambda: self.makeMain.emit(name))
        other = 'SD' if tile.stream == 'hd' else 'HD'
        stream = menu.addAction('Показати {}'.format(other))
        stream.setObjectName('toggleStream')
        stream.triggered.connect(lambda: self.toggleStream.emit(name))
        transport = self.transport_for(name) if self.transport_for else None
        if transport in ('tcp', 'udp'):
            target = 'udp' if transport == 'tcp' else 'tcp'
            action = menu.addAction('Перейти на {} (лише ця камера)'.format(target.upper()))
            action.setObjectName('changeTransport')
            action.triggered.connect(lambda: self.changeTransport.emit(name, target))
        shown = self.data_shown_for(name) if self.data_shown_for else None
        if shown is not None:
            menu.setToolTipsVisible(True)
            data = menu.addAction(MENU_TEXT)
            data.setObjectName('showVideoData')
            data.setCheckable(True)
            data.setChecked(shown[0])
            data.setToolTip(shown[1])
            data.triggered.connect(lambda on: self.showData.emit(name, on))
        check = menu.addAction('Перевірити потік…')
        check.triggered.connect(lambda: self.checkStream.emit(name))
        again = menu.addAction('Перепідключити')
        again.triggered.connect(lambda: self.reconnect.emit(name))
        if self.can_arrange(name):
            menu.addSeparator()
            add_order_actions(menu, lambda front: self.bring(name, front))
            menu.addAction('На все полотно').triggered.connect(lambda: self.fill_area(name))
            menu.addAction('Повернути форму відео').triggered.connect(lambda: self.restore_shape(name))
        if self._closed_windows & set(self.windows):
            back = menu.addAction('Показати вікна камер')
            back.triggered.connect(self.show_windows)
        return menu

    def _show_menu(self, name, position):
        self.menu_for(name).exec(position)
