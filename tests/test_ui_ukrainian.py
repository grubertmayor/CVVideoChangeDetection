"""S10 U1: every visible string of the window is Ukrainian (technical names and units excepted)."""
import os
import re
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QWidget,
)

import app  # noqa: E402
from app import MainWindow  # noqa: E402

# Names, units and abbreviations that stay as they are in Ukrainian text.
ALLOWED = {
    'fps', 'rtsp', 'rtsps', 'tcp', 'udp', 'srt', 'pyav', 'ffmpeg', 'gstreamer', 'mog2', 'gsoc', 'subsense',
    'oc-sort', 'ocsort', 'sort', 'roi', 'url', 'new', 'hd', 'sd', 'json', 'avi', 'mkv', 'csv', 'iou', 'ema', 'lbsp',
    'opencv', 'frameguard', 'px', 'ms', 'kb', 'mb', 'rtx', 'h264', 'h265', 'hevc', 'gop', 'pts', 'cpu', 'gpu', 'mtu',
    'mss', 'nvidia', 'nvdec', 'd3d11', 'dxva', 'mediamtx', 'libsrt', 'onvif', 'windows', 'python', 'exe', 'wav',
    'jpeg', 'jpg', 'png', 'bgr', 'rgb', 'hsv', 'lab', 'byte', 'bytetrack', 'kalman', 'pixi', 'robot_deps', 'docs',
    'excel', 'md', 'rtp', 'rtcp', 'nat', 'vpn', 'tailscale', 'wi-fi', 'wifi', 'lte', 'qos', 'dscp', 'buffer_size', 'av',
    'reinit', 'ip', 'tx12', 'arm', 'disarm', 'manual', 'stop', 'sf', 'tlv', 'pid', 'libav', 'x264', 'nvenc', 'mjpeg',
    'yuv', 'qsv', 'vaapi', 'mavlink', 'blob', 'blobs', 'warm-up', 'warmup', 'pause', 'break', 'ctrl',
    # library, element and product names; metric and algorithm-parameter names from the papers
    'ardupilot', 'rover', 'sitl', 'sim', 'ping',      # simulators (Налаштування → Сервіс) and the ping tool
    'quick', 'sync', 'esc',                             # Intel Quick Sync, the key
    'pygobject', 'appsink', 'rtspsrc', 'avdec', 'drop-on-latency', 'igpu', 'starlink', 'dbfs', 'presets',
    'alpha', 'beta', 'delta', 'giou', 'ciou', 'diou', 'typical480', 'field-starlink',
}
WORD = re.compile(r'[A-Za-z][A-Za-z0-9_\-]*[A-Za-z0-9]|[A-Za-z]')
# a path, a file name, a setting key, a URL or a pixi command: not prose
NOT_PROSE = re.compile(r'(?:\w+[/\\][\w./\\-]+|\b\w+\.(?:md|py|json|avi|exe|wav|ps1|sh|bat|csv|mkv)\b|'
                       r'\b[a-z]+_[a-z0-9_]+\b|(?<!\w)_[a-z]+\b|\b\w+=|rtsps?://\S+|srt://\S+|pixi run [\w-]+(?: [\w-]+)*|--[\w-]+)')


def english_words(text):
    text = NOT_PROSE.sub(' ', text or '')
    found = []
    for word in WORD.findall(text):
        if len(word) < 3 or word.lower() in ALLOWED or word.isupper() and len(word) <= 5:
            continue
        if re.fullmatch(r'[A-Za-z]?\d+\w*|\d+[a-z]+', word):      # 320x180 (x180), 15fps, p95
            continue
        found.append(word)
    return found


def _tool_option(widget):
    """S10 U5: a control of a console tool's own option (ui.tool_runner.ArgForm): its texts are the tool's argparse
    help and choice values, the literal console words (auto, MANUAL_CONTROL), checked with the tools."""
    parent = widget
    while parent is not None:
        if parent.objectName() == 'argForm' or parent.objectName() == 'controlForm':
            return True
        parent = parent.parentWidget()
    return False


def visible_texts(window):
    for widget in window.findChildren(QWidget):
        if _tool_option(widget):
            continue
        where = '{} {}'.format(type(widget).__name__, widget.objectName())
        if isinstance(widget, QLabel):
            yield where + ' text', widget.text()
        elif isinstance(widget, QAbstractButton):
            yield where + ' text', widget.text()
        elif isinstance(widget, QComboBox):
            for index in range(widget.count()):
                yield where + ' item', widget.itemText(index)
        elif isinstance(widget, QLineEdit):
            yield where + ' placeholder', widget.placeholderText()
        if widget.toolTip():
            yield where + ' tooltip', widget.toolTip()
    yield 'window title', window.windowTitle()


class UkrainianUiTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        store = app.open_settings_store()       # a profile name another test left as «Останній: …» is not prose
        store.remove(app.LAST_SOURCE_KEY)
        store.remove(app.LAST_PROFILE_KEY)
        store.sync()
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()
        super().tearDown()

    def test_no_english_in_visible_texts(self):
        offenders = []
        for where, text in visible_texts(self.window):
            words = english_words(text)
            if words:
                offenders.append('{}: {!r} -> {}'.format(where, text[:80], words))
        self.assertEqual(offenders, [], '\n'.join(offenders))

    def test_status_chip_texts_are_ukrainian(self):
        from ui import strings
        for name in dir(strings):
            if name.startswith('CHIP_'):
                with self.subTest(name=name):
                    self.assertEqual(english_words(getattr(strings, name)), [])

    def test_states_after_running_are_ukrainian(self):
        # the texts that only appear once a source runs: the error / finished chips and the banners
        self.window._show_error = lambda message: None
        self.window._last_error = 'x'
        self.window._worker_finished()
        self.assertEqual(english_words(self.window.status_chip.text()), [])
        self.window._last_error = None
        self.window.event_label.setText('Зупинено')
        self.window._worker_finished()
        self.assertEqual(english_words(self.window.status_chip.text()), [])
        for message in ('Підключення до камери', 'Детекція активна', 'Пауза', 'потік втрачено'):
            self.window._set_status(message)
            self.assertEqual(english_words(self.window.status_chip.text()), [], message)

    def test_runtime_status_lines_are_ukrainian(self):
        window = MainWindow(None, None)
        try:
            window._confirm_change()
            window.session_dir = app.Path(app.__file__).resolve().parent / 'screenshots' / 'session_x'
            window._screenshots_saved(3, 4)
            for label in (window.live_status, window.event_label, window.status_chip):
                with self.subTest(label=label.objectName()):
                    self.assertEqual(english_words(label.text()), [], label.text())
        finally:
            window.close()

    def test_alert_message_is_ukrainian(self):
        self.assertEqual(english_words(app.new_object_alert_text(7)), [])


if __name__ == '__main__':
    unittest.main()
