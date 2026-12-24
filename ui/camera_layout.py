"""S10 U3: the camera area of Керування: one tile per shown camera, laid out by a preset or by hand.

Presets: 'main_side' (main camera big, the others in a strip on the right), 'grid' (2×2 and up), 'windows' (the main
camera here, each other camera in a window of its own), 'custom' (drag a tile's title bar to move it, drag its edges
or corner to resize; saved per robot as fractions of the area). Right-click on a tile: «Зробити основною»,
«HD / SD», «Перевірити потік…», «Перепідключити». Double-click stays for ROI (on the detector camera's canvas).
"""
import math

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtWidgets import QFrame, QLabel, QMenu, QVBoxLayout, QWidget

from robot.cameras import Layout

GAP = 8
MAIN_SHARE = 0.75           # main_side: the main camera's share of the width
EDGE = 7                    # px: a press this close to a tile's edge resizes it (custom)
MIN_TILE = (160, 110)
STREAM_TEXT = {'hd': 'HD', 'sd': 'SD'}


def preset_rects(preset, names, main, width, height, gap=GAP):
    """{name: (x, y, w, h)} in pixels for a preset; 'windows' places only the main camera."""
    names = list(names)
    if not names or width <= 0 or height <= 0:
        return {}
    if main not in names:
        main = names[0]
    others = [name for name in names if name != main]
    if preset == 'windows':
        return {main: (0, 0, width, height)}
    if preset == 'grid':
        ordered = [main] + others
        cols = max(1, math.ceil(math.sqrt(len(ordered))))
        rows = max(1, math.ceil(len(ordered) / cols))
        cell_w = (width - gap * (cols - 1)) / cols
        cell_h = (height - gap * (rows - 1)) / rows
        return {name: (round(i % cols * (cell_w + gap)), round(i // cols * (cell_h + gap)), round(cell_w),
                       round(cell_h)) for i, name in enumerate(ordered)}
    # main_side (and the fall-back for custom tiles that have no rectangle yet)
    if not others:
        return {main: (0, 0, width, height)}
    main_w = round(width * MAIN_SHARE - gap / 2)
    side_x = main_w + gap
    side_w = width - side_x
    side_h = (height - gap * (len(others) - 1)) / len(others)
    rects = {main: (0, 0, main_w, height)}
    for i, name in enumerate(others):
        rects[name] = (side_x, round(i * (side_h + gap)), side_w, round(side_h))
    return rects


def to_fractions(rect, width, height):
    x, y, w, h = rect
    return (x / width, y / height, w / width, h / height)


def from_fractions(fractions, width, height):
    x, y, w, h = fractions
    return (round(x * width), round(y * height), round(w * width), round(h * height))


class CameraTile(QFrame):
    """A camera's title bar («назва · SD · стан») and its canvas."""
    menuRequested = Signal(str, QPoint)
    edited = Signal(str)                     # moved / resized by hand

    def __init__(self, name, canvas, parent=None):
        super().__init__(parent)
        self.name = name
        self.setObjectName('cameraTile')
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)
        self.title = QLabel(name)
        self.title.setObjectName('cameraTileTitle')
        self.title.setToolTip('Права кнопка — меню камери. У власній розкладці: тягніть заголовок, щоб '
                              'перемістити, край або кут — щоб змінити розмір.')
        layout.addWidget(self.title)
        self.canvas = canvas
        layout.addWidget(canvas, 1)
        self.editable = False
        self._drag = None                    # (mode, press global pos, start geometry)
        self.stream = 'sd'
        self.state = ''

    def holds(self, canvas):
        """The canvas is really inside this tile: another window may have taken it since (S13 A2)."""
        return self.canvas is canvas and canvas.parentWidget() is self

    def release_canvas(self):
        """Give the canvas back, unless it already lives elsewhere."""
        if self.canvas is not None and self.canvas.parentWidget() is self:
            self.layout().removeWidget(self.canvas)
            self.canvas.setParent(None)
        self.canvas = None

    def set_canvas(self, canvas):
        self.release_canvas()
        self.canvas = canvas
        self.layout().addWidget(canvas, 1)
        canvas.show()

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
        text = '{} · {}'.format(self.name, ' · '.join(marks))
        if self.state:
            text += ' · ' + self.state
        if self.title.text() != text:
            self.title.setText(text)

    def contextMenuEvent(self, event):
        self.menuRequested.emit(self.name, event.globalPos())
        event.accept()

    # -- custom layout: move by the title bar, resize by the edges ----------------------------------------
    def _edge(self, pos):
        right = pos.x() >= self.width() - EDGE
        bottom = pos.y() >= self.height() - EDGE
        left = pos.x() <= EDGE
        top = pos.y() <= EDGE
        return ''.join(side for side, hit in (('t', top), ('b', bottom), ('l', left), ('r', right)) if hit)

    def mousePressEvent(self, event):
        if not self.editable or event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position().toPoint()
        edge = self._edge(pos)
        if edge:
            mode = edge
        elif self.title.geometry().contains(pos):
            mode = 'move'
        else:
            super().mousePressEvent(event)
            return
        self._drag = (mode, event.globalPosition().toPoint(), QRect(self.geometry()))
        self.raise_()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag is None:
            if self.editable:
                edge = self._edge(event.position().toPoint())
                cursor = {'r': Qt.CursorShape.SizeHorCursor, 'l': Qt.CursorShape.SizeHorCursor,
                          'b': Qt.CursorShape.SizeVerCursor, 't': Qt.CursorShape.SizeVerCursor,
                          'br': Qt.CursorShape.SizeFDiagCursor, 'tl': Qt.CursorShape.SizeFDiagCursor,
                          'bl': Qt.CursorShape.SizeBDiagCursor, 'tr': Qt.CursorShape.SizeBDiagCursor}.get(
                    ''.join(sorted(edge, key='tblr'.index)) if edge else '', Qt.CursorShape.ArrowCursor)
                self.setCursor(cursor)
            super().mouseMoveEvent(event)
            return
        mode, start, geometry = self._drag
        delta = event.globalPosition().toPoint() - start
        rect = QRect(geometry)
        if mode == 'move':
            rect.moveTo(geometry.topLeft() + delta)
        else:
            if 'l' in mode:
                rect.setLeft(min(geometry.left() + delta.x(), geometry.right() - MIN_TILE[0]))
            if 'r' in mode:
                rect.setRight(max(geometry.right() + delta.x(), geometry.left() + MIN_TILE[0]))
            if 't' in mode:
                rect.setTop(min(geometry.top() + delta.y(), geometry.bottom() - MIN_TILE[1]))
            if 'b' in mode:
                rect.setBottom(max(geometry.bottom() + delta.y(), geometry.top() + MIN_TILE[1]))
        parent = self.parentWidget()
        if parent is not None:
            bounds = parent.rect()
            rect.moveLeft(max(0, min(rect.left(), bounds.width() - rect.width())))
            rect.moveTop(max(0, min(rect.top(), bounds.height() - rect.height())))
            rect = rect.intersected(bounds)
        self.setGeometry(rect)
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag = None
            self.edited.emit(self.name)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class CameraArea(QWidget):
    """Tiles placed by geometry (no QLayout: custom rectangles may overlap)."""
    makeMain = Signal(str)
    toggleStream = Signal(str)
    changeTransport = Signal(str, str)
    checkStream = Signal(str)
    reconnect = Signal(str)
    layoutEdited = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('cameraArea')
        self.tiles = {}                      # name -> CameraTile, in camera order
        self.transport_for = None            # read on menu open, including unsaved session cameras
        self.windows = {}                    # 'windows' preset: name -> its top-level window
        self.layout_ = Layout()
        self.main = ''
        self._custom = {}                    # name -> fractions, while editing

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
        self.relayout()

    def set_layout(self, layout):
        self.layout_ = layout
        self._custom = dict(layout.rects)
        self.relayout()

    def current_layout(self):
        """The layout as shown; for 'custom', the rectangles as now placed (fractions of the area)."""
        if self.layout_.preset != 'custom':
            return self.layout_
        width, height = max(1, self.width()), max(1, self.height())
        rects = tuple((name, to_fractions((t.x(), t.y(), t.width(), t.height()), width, height))
                      for name, t in self.tiles.items())
        return Layout('custom', rects)

    def relayout(self):
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return                           # not laid out yet (hidden tab, minimised): nothing to place
        preset = self.layout_.preset
        names = list(self.tiles)
        if preset == 'custom':
            base = preset_rects('main_side', names, self.main, width, height)
            rects = {name: from_fractions(self._custom[name], width, height) if name in self._custom else base[name]
                     for name in names}
        else:
            rects = preset_rects(preset, names, self.main, width, height)
        for name, tile in self.tiles.items():
            tile.editable = preset == 'custom'
            if name in rects:
                self._drop_window(name)
                if tile.parentWidget() is not self:
                    tile.setParent(self)
                tile.setGeometry(QRect(*rects[name]))
                tile.show()
            else:
                self._to_window(name, tile)

    def _to_window(self, name, tile):
        window = self.windows.get(name)
        if window is None:
            window = QWidget(None, Qt.WindowType.Window)
            window.setObjectName('cameraWindow')
            window.setWindowTitle('Frameguard · камера {}'.format(name))
            window.resize(640, 400)
            QVBoxLayout(window).setContentsMargins(0, 0, 0, 0)
            self.windows[name] = window
        if tile.parentWidget() is not window:
            window.layout().addWidget(tile)
        tile.show()
        if self.isVisible():
            window.show()

    def _drop_window(self, name):
        window = self.windows.pop(name, None)
        if window is not None:
            tile = self.tiles.get(name)
            if tile is not None and tile.parentWidget() is window:
                tile.setParent(self)
            window.close()
            window.deleteLater()

    def close_windows(self):
        for name in list(self.windows):
            self._drop_window(name)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.relayout()

    def showEvent(self, event):
        super().showEvent(event)
        for window in self.windows.values():
            window.show()

    def _tile_edited(self, name):
        width, height = max(1, self.width()), max(1, self.height())
        tile = self.tiles[name]
        self._custom[name] = to_fractions((tile.x(), tile.y(), tile.width(), tile.height()), width, height)
        self.layoutEdited.emit()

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
            action = menu.addAction('Перейти на {}'.format(target.upper()))
            action.triggered.connect(lambda: self.changeTransport.emit(name, target))
        check = menu.addAction('Перевірити потік…')
        check.triggered.connect(lambda: self.checkStream.emit(name))
        again = menu.addAction('Перепідключити')
        again.triggered.connect(lambda: self.reconnect.emit(name))
        return menu

    def _show_menu(self, name, position):
        self.menu_for(name).exec(position)
