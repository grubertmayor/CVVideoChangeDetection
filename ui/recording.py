"""S10 U7: video recording «як OBS» — what the operator sees, rendered by the app, one ride = one file.

    writer = VideoFileWriter('logs/robot/2026-12-19_10-00-00_robot2.mkv', (1280, 720), 15).start()
    writer.submit(rgb)          # never blocks: a full queue drops the frame and counts it
    writer.stop()               # bounded: flushes the encoder and closes the file

H.264 via PyAV in MKV (Matroska writes as it goes: a crash keeps what was written). The encoder runs in its own
thread with a short queue, so capture, detection and the robot process never wait for it. The picture is composed
on the GUI thread from the window's own widgets (QWidget.render: the main camera, optionally the extra cameras as in
the layout, optionally the robot HUD), letterboxed into a fixed output size: an HD/SD switch changes only what is in
the picture, the file goes on.

Qt-free part: VideoFileWriter. Qt part: compose(), VideoRecording (timer, start / stop, journal), RecordingSettings
(Налаштування → Вивід).
"""
import datetime
import fractions
import logging
import os
import queue
import threading
import time

import numpy as np

log = logging.getLogger(__name__)

CODECS = ('libx264', 'h264_mf')          # first available; libx264 is in the pixi PyAV build
QUEUE_FRAMES = 30                        # 2 s at 15 fps: a slow disk drops frames, never blocks the GUI
STOP_WAIT_S = 5.0

# settings: key -> (QSettings name, default, min, max)
SETTINGS = {
    'enabled': ('recording/enabled', False, None, None),
    'on_arm': ('recording/start_on_arm', False, None, None),
    'hud': ('recording/with_hud', True, None, None),
    'extras': ('recording/extra_cameras', False, None, None),
    'width': ('recording/width', 1280, 320, 3840),
    'height': ('recording/height', 720, 180, 2160),
    'fps': ('recording/fps', 15, 1, 60),
    'folder': ('recording/folder', os.path.join('logs', 'robot'), None, None),
}


def pick_codec():
    import av
    for name in CODECS:
        try:
            av.codec.Codec(name, 'w')
            return name
        except (av.error.FFmpegError, ValueError) as error:       # UnknownCodecError is a ValueError subclass
            log.info('video recording: codec %s unavailable: %s', name, error)
    raise RuntimeError('немає кодувальника H.264 у PyAV ({})'.format(', '.join(CODECS)))


class VideoFileWriter:
    """H.264 / MKV from RGB frames of a fixed size, encoded in its own thread."""

    def __init__(self, path, size=(1280, 720), fps=15, queue_frames=QUEUE_FRAMES, clock=time.monotonic):
        self.path = path
        self.size = (int(size[0]) // 2 * 2, int(size[1]) // 2 * 2)     # yuv420p: even sizes
        self.fps = int(fps)
        self.clock = clock
        self._queue = queue.Queue(maxsize=queue_frames)
        self._thread = None
        self._container = None
        self._stream = None
        self._t0 = None
        self._last_pts = -1
        self.frames = 0                  # written
        self.dropped = 0                 # the queue was full (the encoder or the disk too slow)
        self.error = None
        self.codec = None

    def start(self):
        import av
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.codec = pick_codec()
        # clusters of at most 1 s, each written at once (flush_packets): a crash loses at most the last second
        self._container = av.open(self.path, mode='w', format='matroska',
                                  options={'flush_packets': '1', 'cluster_time_limit': '1000'})
        stream = self._container.add_stream(self.codec, rate=self.fps)
        stream.width, stream.height = self.size
        stream.pix_fmt = 'yuv420p'
        stream.time_base = fractions.Fraction(1, 1000)
        stream.codec_context.time_base = fractions.Fraction(1, 1000)
        if self.codec == 'libx264':
            # zerolatency: no lookahead and no B-frames, each frame leaves the encoder at once (crash-safe, low CPU)
            stream.options = {'preset': 'veryfast', 'tune': 'zerolatency', 'crf': '26', 'g': str(self.fps * 2)}
        self._stream = stream
        self._thread = threading.Thread(target=self._run, name='video-record', daemon=True)
        self._thread.start()
        return self

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def submit(self, rgb, t=None):
        """Queue one RGB frame (H x W x 3, the writer's size). False when dropped. Never blocks."""
        if not self.running:
            return False
        t = self.clock() if t is None else t
        try:
            self._queue.put_nowait((rgb, t))
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def _run(self):
        import av
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                rgb, t = item
                if self._t0 is None:
                    self._t0 = t
                pts = int(round((t - self._t0) * 1000))
                if pts <= self._last_pts:
                    pts = self._last_pts + 1
                self._last_pts = pts
                frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb), format='rgb24')
                frame.pts = pts
                frame.time_base = fractions.Fraction(1, 1000)
                for packet in self._stream.encode(frame):
                    self._container.mux(packet)
                self.frames += 1
            for packet in self._stream.encode(None):
                self._container.mux(packet)
        except (av.error.FFmpegError, OSError, ValueError) as error:
            self.error = str(error)
            log.warning('video recording %s failed: %s', self.path, error)
        finally:
            try:
                self._container.close()
            except (av.error.FFmpegError, OSError) as error:
                log.warning('video recording %s not closed: %s', self.path, error)

    def stop(self, timeout=STOP_WAIT_S):
        """Flush and close; waits at most ``timeout``. True when the file is closed."""
        if self._thread is None:
            return True
        while True:                              # the end marker always gets in: the oldest frame gives way
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self.dropped += 1
                except queue.Empty:
                    pass
        self._thread.join(timeout)
        ended = not self._thread.is_alive()
        if not ended:
            log.warning('video recording %s: the encoder did not end in %.0f s', self.path, timeout)
        return ended

    def size_bytes(self):
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0


def video_path(folder, journal_path=None, robot='камери', started=None):
    """The ride's video file: the robot journal's name with .mkv (the same time as its journal and CSV), or
    <folder>/<date>_<time>_<robot>.mkv when there is no robot run."""
    if journal_path:
        base = os.path.splitext(os.path.basename(journal_path))[0]
        return os.path.join(os.path.dirname(journal_path) or folder, base + '.mkv')
    from robot import run_files
    started = started or datetime.datetime.now()
    name = run_files.RECORD_NAME.replace('.csv', '.mkv').format(robot=run_files.safe_name(robot),
                                                                **run_files.stamp_fields(started))
    return os.path.join(folder, name)


def unique_path(path):
    """``path``, or ``name-2.mkv``, ``name-3.mkv`` … when it exists: a second recording of the same ride never
    overwrites the first (Журнал → Поїздки groups the '-N' files with their ride)."""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists('{}-{}{}'.format(base, n, ext)):
        n += 1
    return '{}-{}{}'.format(base, n, ext)


# -- Qt ---------------------------------------------------------------------------------------------------------
from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QImage, QPainter, QRegion  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QCheckBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

NO_CHILDREN = QWidget.RenderFlag.DrawWindowBackground


def compose(source, layers, out_size):
    """Render ``layers`` [(widget, offset in source, with_children)] of a ``source`` area (QSize) into an RGB
    numpy image of ``out_size`` (w, h), letterboxed on black."""
    width, height = out_size
    # Paint directly into the buffer owned by the queued frame. A copy from
    # QImage on every GUI tick also has to reacquire the GIL from pybgs.
    rgb = np.empty((height, width, 3), dtype=np.uint8)
    image = QImage(rgb.data, width, height, rgb.strides[0], QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.black)
    if source.width() > 0 and source.height() > 0:
        scale = min(width / source.width(), height / source.height())
        painter = QPainter(image)
        try:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.translate((width - source.width() * scale) / 2, (height - source.height() * scale) / 2)
            painter.scale(scale, scale)
            painter.setClipRect(QRect(0, 0, source.width(), source.height()))
            for widget, offset, children in layers:
                flags = NO_CHILDREN | QWidget.RenderFlag.DrawChildren if children else NO_CHILDREN
                widget.render(painter, offset, QRegion(), flags)
        finally:
            painter.end()
    return rgb


class VideoRecording(QObject):
    """«Запис відео»: a timer at the output fps composes the operator's picture and hands it to the writer."""
    changed = Signal(bool)
    failed = Signal(object)              # (path, frames, dropped, ended, error): the encoder stopped by itself

    def __init__(self, layers, settings, parent=None, writer_factory=VideoFileWriter):
        """``layers()`` -> (source QSize, [(widget, offset, with_children)]) for the current options."""
        super().__init__(parent)
        self.layers = layers
        self.settings = settings
        self.writer_factory = writer_factory
        self.writer = None
        self.compose_ms = []                 # the GUI-thread cost per frame (for the report)
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self._tick)

    @property
    def recording(self):
        return self.writer is not None

    def start(self, path):
        if self.writer is not None:
            return self.writer.path
        s = self.settings()
        writer = self.writer_factory(path, (s['width'], s['height']), s['fps'])
        writer.start()
        self.writer = writer
        self.compose_ms = []
        self.timer.start(max(1, round(1000 / s['fps'])))
        self.changed.emit(True)
        return writer.path

    def stop(self):
        """Returns (path, frames, dropped, ended) or None when nothing was recorded."""
        writer, self.writer = self.writer, None
        if writer is None:
            return None
        self.timer.stop()
        ended = writer.stop()
        self.changed.emit(False)
        return writer.path, writer.frames, writer.dropped, ended

    def _tick(self):
        writer = self.writer
        if writer is None:
            return
        if not writer.running:                # the encoder failed (disk full ...): stop, say why
            result = self.stop()
            self.failed.emit(result + (writer.error or 'кодер зупинився',))
            return
        t = time.perf_counter()
        source, layers = self.layers()
        rgb = compose(source, layers, writer.size)
        self.compose_ms.append((time.perf_counter() - t) * 1000.0)
        if len(self.compose_ms) > 2000:
            del self.compose_ms[:1000]
        writer.submit(rgb)


def load_settings(store):
    out = {}
    for key, (name, default, low, high) in SETTINGS.items():
        value = store.value(name, default)
        if isinstance(default, bool):
            value = value if isinstance(value, bool) else str(value).lower() in ('true', '1')
        elif isinstance(default, int):
            try:
                value = min(high, max(low, int(value)))
            except (TypeError, ValueError):
                log.warning('recording setting %s=%r invalid: default %s', name, value, default)
                value = default
        else:
            value = str(value or default)
        out[key] = value
    return out


TIPS = {
    'enabled': '[NEW] Дозволити запис відео поїздки (кнопка «Запис відео» в Керуванні, дія «запис відео»). '
               'Записується те, що бачить оператор, у файл MKV (H.264) поруч із журналом і CSV поїздки, з тим самим '
               'часом у назві. Вимкнено (за замовчуванням).',
    'on_arm': '[NEW] Почати запис самому при першому ARM після підключення робота (якщо запис дозволено). '
              'Зупиняється кнопкою або відключенням робота. Вимкнено (за замовчуванням).',
    'hud': '[NEW] Записувати HUD робота поверх основної камери. Вимкнено: лише картинка камери. Так (за замовчуванням).',
    'extras': '[NEW] Записувати й додаткові камери, як вони розкладені у вікні. Вимкнено: лише основна камера. '
              'Більше роботи для процесора. Ні (за замовчуванням).',
    'width': '[NEW] Ширина кадру файлу, пікселі. Більше — чіткіше, але більший файл і навантаження. '
             'Діапазон 320–3840, 1280 (за замовчуванням) [ПРИПУЩЕННЯ].',
    'height': '[NEW] Висота кадру файлу, пікселі. Діапазон 180–2160, 720 (за замовчуванням) [ПРИПУЩЕННЯ]. Картинка вписується '
              'з чорними полями; перемикання HD/SD міняє лише вміст, файл триває.',
    'fps': '[NEW] Кадрів на секунду у файлі. Більше — плавніше, але більше навантаження і розмір. Діапазон 1–60, '
           '15 (за замовчуванням) [ПРИПУЩЕННЯ].',
    'folder': '[NEW] Тека для відео, коли немає поїздки робота (режим «лише камери"). З роботом файл лягає поруч '
              'із його журналом. logs\\robot (за замовчуванням).',
}
LABELS = {'enabled': 'Запис відео дозволено', 'on_arm': 'Починати при першому ARM', 'hud': 'З HUD робота',
          'extras': 'З додатковими камерами', 'width': 'Ширина, пікс', 'height': 'Висота, пікс',
          'fps': 'Кадрів/с', 'folder': 'Тека (без робота)'}


class RecordingSettings(QWidget):
    """Налаштування → Вивід → «Запис відео»."""
    changed = Signal(str, object)

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.setObjectName('recordingSettings')
        self.store = store
        self.values = load_settings(store)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel('Запис відео (як бачить оператор)')
        title.setObjectName('sectionTitle')
        layout.addWidget(title)
        form = QFormLayout()
        layout.addLayout(form)
        self.controls = {}
        for key, (name, default, low, high) in SETTINGS.items():
            if isinstance(default, bool):
                control = QCheckBox()
                control.setChecked(self.values[key])
                control.toggled.connect(lambda value, k=key: self._set(k, bool(value)))
            elif isinstance(default, int):
                control = QSpinBox()
                control.setRange(low, high)
                control.setValue(self.values[key])
                control.valueChanged.connect(lambda value, k=key: self._set(k, int(value)))
            else:
                control = QLineEdit(self.values[key])
                control.editingFinished.connect(lambda k=key, c=None: self._set(k, self.controls[k].text().strip()
                                                                                 or SETTINGS[k][1]))
            control.setObjectName('recording:' + key)
            control.setToolTip(TIPS[key])
            label = QLabel(LABELS[key])
            label.setToolTip(TIPS[key])
            form.addRow(label, control)
            self.controls[key] = control

    def _set(self, key, value):
        self.values[key] = value
        self.store.setValue(SETTINGS[key][0], value)
        self.changed.emit(key, value)


START_TEXT, STOP_TEXT = 'Почати запис відео', '■ Зупинити запис · {}'
STOP_STYLE = 'QPushButton#recordVideoButton { color: #ff5a5a; font-weight: 700; }'


def running_time(seconds):
    """02:15, from an hour on 1:02:15."""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return '{}:{:02d}:{:02d}'.format(hours, minutes, seconds) if hours else '{:02d}:{:02d}'.format(minutes, seconds)


class VideoRecordControl(QObject):
    """The window's «Запис відео»: the button of Керування, the catalog action, start on the first ARM, stop on
    the button, the robot's disconnect, the video's stop or the window's close. Journal lines say where it came from."""

    def __init__(self, window, store, parent=None):
        super().__init__(parent or window)
        self.window = window
        self.page = window.ip_page
        self.journal = window.journal
        self.settings_widget = RecordingSettings(store)
        self.settings_widget.changed.connect(lambda *_: self.update_button())
        self.recording = VideoRecording(self._layers, lambda: self.settings_widget.values, self)
        self._armed_seen = False             # start on ARM: once per robot connection
        self.started = None                  # time.monotonic() of the running recording
        self.clock = QTimer(self)
        self.clock.setInterval(500)
        self.clock.timeout.connect(self.tick)
        self.recording.changed.connect(self._changed)
        button = self.page.record_video_button
        button.setCheckable(True)
        button.setToolTip('[NEW] Запис відео, як бачить оператор: основна камера (з HUD або без), за бажанням — '
                          'додаткові камери. Один запуск — один файл MKV поруч із журналом поїздки. '
                          'Дозволяється в Налаштування → Вивід.')
        button.toggled.connect(self._toggled)
        self.recording.failed.connect(self._failed)
        window.robot_ui.controller.status.connect(self._robot_status)
        self.update_button()

    @property
    def values(self):
        return self.settings_widget.values

    def update_button(self):
        button = self.page.record_video_button
        button.setEnabled(bool(self.values['enabled']) or self.recording.recording)
        self._show(self.recording.recording)

    def _changed(self, on):
        self.started = time.monotonic() if on else None
        if on:
            self.clock.start()
        else:
            self.clock.stop()
        self._show(on)

    def time_text(self):
        return running_time(time.monotonic() - self.started) if self.started is not None else ''

    def tick(self):
        self._show(self.recording.recording)

    def _show(self, on):
        """S16 B2: the button says what a click will do; the chip above shows the same recording."""
        from ui.robot_view import record_chip
        from ui.top_bar import set_chip
        button, shown = self.page.record_video_button, self.time_text()
        blocked = button.blockSignals(True)
        button.setChecked(on)
        button.blockSignals(blocked)
        text, style = (STOP_TEXT.format(shown), STOP_STYLE) if on else (START_TEXT, '')
        if button.styleSheet() != style:
            button.setStyleSheet(style)
        if button.text() != text:
            button.setText(text)
            button.setMinimumWidth(max(button.minimumWidth(), button.sizeHint().width()))      # the row must not jump
        text, state = record_chip(self.window.robot_ui.status, shown)
        set_chip(self.page.top_bar.record_chip, text, state)
        self.page.top_bar.record_chip.setVisible(bool(text))

    # -- start / stop ---------------------------------------------------------------------------------------
    def toggle(self, origin):
        """The catalog action: (ok, text); the catalog journals «origin → text» itself."""
        if self.recording.recording:
            return True, self.stop(origin, journal=False)
        if not self.values['enabled']:
            return False, 'запис відео вимкнено (Налаштування → Вивід)'
        text = self.start(origin, journal=False)
        return self.recording.recording, text

    def _toggled(self, on):
        from ui.journal_model import SOURCE_SCREEN
        if on:
            if not self.values['enabled']:
                self._show(False)
                return
            self.start(SOURCE_SCREEN)
        else:
            self.stop(SOURCE_SCREEN)

    def path(self):
        status = self.window.robot_ui.status or {}
        robot = getattr(self.window, 'ip_profile', '') or 'камери'
        return unique_path(video_path(self.values['folder'], status.get('journal_path'), robot))

    def _failed(self, result):
        from ui.journal_model import WARNING
        _path, frames, dropped, _ended, error = result
        self.update_button()
        self.journal.add(WARNING, 'Програма', 'запис відео зупинився: {} ({} кадрів, пропущено {})'.format(
            error, frames, dropped))

    def start(self, origin, why='', journal=True):
        from robot import privacy
        if self.recording.recording:
            return 'запис відео вже йде'
        path = self.path()
        try:
            self.recording.start(path)
        except (OSError, RuntimeError, ValueError) as error:
            text = 'запис відео не почато: {}'.format(error)
            if journal:
                self.journal.operator(origin, text)
            log.warning('video recording not started: %s', error)
            self._show(False)
            return text
        text = 'запис відео почати{} → {}'.format(why, privacy.mask(path))
        if journal:
            self.journal.operator(origin, text)
        self._show(True)
        self.update_button()
        return text

    def stop(self, origin, why='', journal=True):
        result = self.recording.stop()
        self._show(False)
        self.update_button()
        if result is None:
            return 'запис відео не йшов'
        path, frames, dropped, ended = result
        text = 'запис відео зупинити{}: {} кадрів, пропущено {}{}'.format(
            why, frames, dropped, '' if ended else ', файл не закрито вчасно')
        if journal:
            self.journal.operator(origin, text)
        return text

    def _robot_status(self, status):
        from ui.journal_model import SOURCE_REMOTE
        if status is None:
            self._armed_seen = False
            if self.recording.recording:
                self.stop('Програма', ' (робот відключено)')
            return
        from robot.teleop_process import control_armed
        armed = control_armed(status)                   # a software ARM (RC override) is the first ARM too
        if armed and not self._armed_seen:
            self._armed_seen = True
            if self.values['enabled'] and self.values['on_arm'] and not self.recording.recording:
                self.start(SOURCE_REMOTE, ' (перший ARM)')

    def video_stopped(self):
        if self.recording.recording and not (self.window.robot_ui.controller.client is not None):
            self.stop('Програма', ' (відео зупинено)')

    def shutdown(self):
        if self.recording.recording:
            self.stop('Програма', ' (вікно закрито)')

    # -- the picture ----------------------------------------------------------------------------------------
    def _main_canvas(self):
        area = self.page.cameras_view
        tile = area.tiles.get(area.main)
        if tile is None:
            return None
        canvas = tile.canvas
        if canvas is not None and canvas.isAncestorOf(self.window.canvas):
            canvas = self.window.canvas
        return canvas

    def _layers(self):
        area = self.page.cameras_view
        hud = self.window.robot_ui.hud
        main = self._main_canvas()
        with_hud = self.values['hud'] and hud.isVisible() and hud.parentWidget() is not None
        if self.values['extras']:
            layers = []
            for tile in area.tiles.values():
                canvas = tile.canvas
                if canvas is not None and canvas.isAncestorOf(self.window.canvas):
                    canvas = self.window.canvas
                if canvas is not None and canvas.isVisible():
                    layers.append((canvas, canvas.mapTo(area, QPoint(0, 0)), False))
            if with_hud:
                layers.append((hud, hud.mapTo(area, QPoint(0, 0)), False))
            return area.size(), layers
        if main is None:
            return area.size(), []
        layers = [(main, QPoint(0, 0), False)]
        if with_hud and hud.parentWidget() is main:
            layers.append((hud, hud.pos(), False))
        return main.size(), layers
