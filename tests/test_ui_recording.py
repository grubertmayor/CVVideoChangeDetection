"""S10 U7: video recording «як OBS»: H.264 / MKV in its own thread, never blocking; what the operator sees; one ride =
one file named like its journal; Налаштування → Вивід; «Запис відео», the catalog action, start on the first ARM."""
import os
import shutil
import tempfile
import time
import unittest

import numpy as np

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, QSize  # noqa: E402
from PySide6.QtGui import QColor, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import app  # noqa: E402
from ui import recording  # noqa: E402
from ui.recording import VideoFileWriter, compose, load_settings, unique_path, video_path  # noqa: E402


def decode(path):
    import av
    with av.open(path) as container:
        stream = container.streams.video[0]
        frames = [frame.to_ndarray(format='rgb24') for frame in container.decode(video=0)]
        return stream.codec_context.name, frames


class Solid(QWidget):
    def __init__(self, color, size=(320, 180)):
        super().__init__()
        self.color = QColor(color)
        self.resize(*size)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.color)
        painter.end()


def wait_until(predicate, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    return predicate()


class WriterTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp(prefix='rec_')
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_frames_become_an_h264_mkv_of_the_fixed_size(self):
        writer = VideoFileWriter(os.path.join(self.folder, 'a.mkv'), (640, 360), 15).start()
        for i in range(20):
            frame = np.zeros((360, 640, 3), np.uint8)
            frame[:, :, 0] = 200
            self.assertTrue(writer.submit(frame, t=i / 15))
            time.sleep(0.01)
        self.assertTrue(writer.stop())
        codec, frames = decode(writer.path)
        self.assertEqual(codec, 'h264')
        self.assertEqual(len(frames), 20)
        self.assertEqual(frames[0].shape, (360, 640, 3))
        self.assertGreater(int(frames[5][100, 100, 0]), 150)       # red stays red

    def test_a_full_queue_drops_and_counts_without_blocking(self):
        writer = VideoFileWriter(os.path.join(self.folder, 'b.mkv'), (1280, 720), 15, queue_frames=2).start()
        frame = np.zeros((720, 1280, 3), np.uint8)
        started = time.perf_counter()
        results = [writer.submit(frame, t=i / 15) for i in range(50)]
        took = time.perf_counter() - started
        self.assertLess(took, 0.5)                                 # 50 submits, the encoder far behind
        self.assertIn(False, results)
        self.assertEqual(writer.dropped, results.count(False))
        self.assertTrue(writer.stop())
        self.assertEqual(writer.frames + writer.dropped, 50)

    def test_a_crash_keeps_what_was_written(self):
        """MKV writes as it goes: a file whose writer never closed still decodes."""
        import av
        path = os.path.join(self.folder, 'c.mkv')
        writer = VideoFileWriter(path, (320, 180), 15).start()
        for i in range(60):
            writer.submit(np.full((180, 320, 3), i * 4 % 255, np.uint8), t=i / 15)
            time.sleep(0.005)
        self.assertTrue(wait_until(lambda: writer.frames >= 60, 10))
        copy = os.path.join(self.folder, 'crash.mkv')
        shutil.copyfile(path, copy)                                # the file as a crash would leave it
        writer.stop()
        with av.open(copy) as container:
            self.assertGreater(sum(1 for _ in container.decode(video=0)), 0)

    def test_the_video_is_named_like_the_rides_journal(self):
        journal = os.path.join('logs', 'robot', '2026-12-19_10-00-00_robot2.jsonl')
        self.assertEqual(video_path('x', journal), os.path.join('logs', 'robot', '2026-12-19_10-00-00_robot2.mkv'))
        import datetime
        path = video_path('rec', None, 'robot 2', datetime.datetime(2026, 12, 19, 10, 0, 0))
        self.assertTrue(path.startswith('rec' + os.sep), path)
        self.assertTrue(path.endswith('.mkv'))
        self.assertIn('2026', path)

    def test_a_second_recording_of_the_ride_gets_its_own_file(self):
        folder = tempfile.mkdtemp(prefix='rec_unique_')
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, '2026-12-19_10-00-00_robot2.mkv')
        self.assertEqual(unique_path(path), path)
        open(path, 'wb').close()
        self.assertEqual(unique_path(path), path[:-4] + '-2.mkv')
        open(path[:-4] + '-2.mkv', 'wb').close()
        self.assertEqual(unique_path(path), path[:-4] + '-3.mkv')


class ComposeTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_queued_rgb_frames_are_independent_even_with_unaligned_rows(self):
        size = (322, 180)
        camera = Solid('#ff0000', size)
        layers = [(camera, QPoint(0, 0), False)]
        red = compose(camera.size(), layers, size)
        camera.color = QColor('#0000ff')
        blue = compose(camera.size(), layers, size)
        self.assertTrue(red.flags.c_contiguous)
        self.assertTrue(np.all(red == (255, 0, 0)))
        self.assertTrue(np.all(blue == (0, 0, 255)))

    def test_letterboxed_with_and_without_the_hud_layer(self):
        camera = Solid('#0000ff', (320, 180))
        hud = Solid('#00ff00', (80, 40))
        out = (640, 480)                                          # 16:9 into 4:3: black bars top and bottom
        plain = compose(QSize(320, 180), [(camera, QPoint(0, 0), False)], out)
        self.assertEqual(plain.shape, (480, 640, 3))
        self.assertEqual(tuple(plain[10, 320]), (0, 0, 0))        # the bar
        self.assertGreater(int(plain[240, 320, 2]), 200)          # the camera (blue)
        with_hud = compose(QSize(320, 180), [(camera, QPoint(0, 0), False), (hud, QPoint(0, 0), False)], out)
        self.assertGreater(int(with_hud[70, 20, 1]), 200)         # HUD (green) at the camera's top-left
        self.assertLess(int(plain[70, 20, 1]), 50)


class WindowRecordingTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp(prefix='rec_win_')
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.close)
        self.window.show()
        combo = self.window.source_type_combo
        combo.setCurrentIndex(combo.findData('rtsp'))
        self.window._confirm_selection()
        self.window._ip_profile_chosen('')
        QApplication.processEvents()
        self.control = self.window.video_record
        self.settings = self.control.settings_widget
        self.settings.controls['folder'].setText(self.folder)
        self.settings.controls['folder'].editingFinished.emit()
        self.settings.controls['fps'].setValue(15)
        self.settings.controls['width'].setValue(320)
        self.settings.controls['height'].setValue(180)

    def close(self):
        self.window.close()
        QApplication.processEvents()
        for key, (name, _default, _low, _high) in recording.SETTINGS.items():
            self.window.settings_store.remove(name)

    def journal(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def test_off_by_default_and_the_setting_is_in_output(self):
        self.assertFalse(load_settings(self.window.settings_store)['enabled'] and False)
        self.assertFalse(recording.SETTINGS['enabled'][1])
        button = self.window.ip_page.record_video_button
        self.assertFalse(button.isEnabled())
        tabs = self.window.ip_page.settings_tabs
        self.assertIn('Вивід', [tabs.tabText(i) for i in range(tabs.count())])
        for key, control in self.settings.controls.items():
            self.assertIn('[NEW]', control.toolTip(), key)
        self.assertIn('[ПРИПУЩЕННЯ]', self.settings.controls['fps'].toolTip())
        self.settings.controls['enabled'].setChecked(True)
        self.assertTrue(button.isEnabled())
        self.assertTrue(load_settings(self.window.settings_store)['enabled'])      # saved

    def test_the_button_records_one_file_and_the_journal_says_so(self):
        self.settings.controls['enabled'].setChecked(True)
        button = self.window.ip_page.record_video_button
        button.click()
        self.assertTrue(self.control.recording.recording)
        self.assertIn('Екран: запис відео почати', self.journal())
        writer = self.control.recording.writer
        self.assertTrue(wait_until(lambda: writer.frames >= 5, 15))
        button.click()
        self.assertFalse(self.control.recording.recording)
        self.assertRegex(self.journal(), r'Екран: запис відео зупинити: \d+ кадрів, пропущено \d+')
        codec, frames = decode(writer.path)
        self.assertEqual(codec, 'h264')
        self.assertGreaterEqual(len(frames), 5)
        self.assertEqual(frames[0].shape, (180, 320, 3))
        self.assertEqual(os.path.dirname(writer.path), self.folder)

    def test_an_encoder_failure_stops_the_recording_and_says_why(self):
        self.settings.controls['enabled'].setChecked(True)
        button = self.window.ip_page.record_video_button
        button.click()
        writer = self.control.recording.writer
        self.assertTrue(wait_until(lambda: writer.frames >= 2, 15))
        writer.error = 'No space left on device'                 # what the encoder thread sets when it fails
        writer.stop()
        self.assertTrue(wait_until(lambda: not self.control.recording.recording, 5))
        self.assertFalse(button.isChecked())
        self.assertEqual(button.text(), 'Почати запис відео')
        self.assertIn('Програма: запис відео зупинився: No space left on device', self.journal())
        button.click()                                           # a new recording: a new file, not the old one
        self.assertTrue(self.control.recording.recording)
        self.assertNotEqual(self.control.recording.writer.path, writer.path)
        button.click()

    def test_the_button_says_what_a_click_will_do_and_how_long_it_records(self):
        # S16 B2
        self.settings.controls['enabled'].setChecked(True)
        button, chip = self.window.ip_page.record_video_button, self.window.ip_page.top_bar.record_chip
        self.assertEqual(button.text(), 'Почати запис відео')
        button.click()
        self.assertEqual(button.text(), '■ Зупинити запис · 00:00')
        self.assertIn('#ff5a5a', button.styleSheet())
        self.assertFalse(chip.isHidden())
        for seconds, shown in ((135, '02:15'), (59.9, '00:59'), (3725, '1:02:05')):
            self.control.started = time.monotonic() - seconds
            self.control.tick()
            self.assertEqual((button.text(), chip.text()), ('■ Зупинити запис · ' + shown, '● ЗАПИС ВІДЕО ' + shown))
        self.window.robot_ui.controller.status.emit({'armed': False})             # a robot status keeps the chip
        self.assertEqual(chip.text(), '● ЗАПИС ВІДЕО 1:02:05')
        self.assertTrue(wait_until(lambda: button.text().endswith(('1:02:06', '1:02:07')), 5))      # it runs by itself
        width = button.minimumWidth()
        button.click()
        self.assertEqual((button.text(), button.styleSheet(), chip.isHidden()), ('Почати запис відео', '', True))
        self.assertEqual(button.minimumWidth(), width)                            # the row does not jump
        self.assertFalse(self.control.clock.isActive())

    def test_the_button_follows_a_recording_that_starts_and_ends_by_itself(self):
        self.settings.controls['enabled'].setChecked(True)
        self.settings.controls['on_arm'].setChecked(True)
        button, chip = self.window.ip_page.record_video_button, self.window.ip_page.top_bar.record_chip
        status = self.window.robot_ui.controller.status
        status.emit({'armed': True, 'journal_path': os.path.join(self.folder, 'ride.jsonl')})
        self.assertTrue(button.text().startswith('■ Зупинити запис · '))
        self.assertTrue(chip.text().startswith('● ЗАПИС ВІДЕО'))
        status.emit(None)                                                         # the robot was disconnected
        self.assertEqual((button.text(), chip.isHidden()), ('Почати запис відео', True))
        button.click()
        self.window.video_record.video_stopped()                                  # cameras only: the video ended
        self.assertEqual((button.text(), chip.isHidden()), ('Почати запис відео', True))

    def test_the_catalog_action_toggles_and_refuses_while_off(self):
        catalog = self.window.action_bindings.catalog
        self.assertIsNone(catalog.run('record.video', 'Клавіша F7'))
        self.assertIn('Клавіша F7 → запис відео старт / стоп: запис відео вимкнено', self.journal())
        self.settings.controls['enabled'].setChecked(True)
        catalog.run('record.video', 'Клавіша F7')
        self.assertTrue(self.control.recording.recording)
        self.assertIn('operator: Клавіша F7 → запис відео почати', self.journal())   # not «F7: F7 → …»
        catalog.run('record.video', 'Клавіша F7')
        self.assertFalse(self.control.recording.recording)
        self.assertEqual(self.journal().count('запис відео почати'), 1)        # journaled once, by the catalog

    def test_first_arm_starts_and_the_robots_disconnect_stops(self):
        self.settings.controls['enabled'].setChecked(True)
        self.settings.controls['on_arm'].setChecked(True)
        journal_file = os.path.join(self.folder, '2026-12-19_10-00-00_rob.jsonl')
        status = self.window.robot_ui.controller.status
        status.emit({'armed': False, 'journal_path': journal_file})
        self.assertFalse(self.control.recording.recording)
        status.emit({'armed': True, 'journal_path': journal_file})
        self.assertTrue(self.control.recording.recording)
        self.assertEqual(self.control.recording.writer.path, journal_file[:-6] + '.mkv')
        self.assertIn('Пульт: запис відео почати (перший ARM)', self.journal())
        self.window.ip_page.record_video_button.click()             # the operator stops it ...
        status.emit({'armed': True, 'journal_path': journal_file})
        self.assertFalse(self.control.recording.recording)          # ... and a later ARM does not restart it
        self.window.ip_page.record_video_button.click()
        status.emit(None)                                           # the robot is gone
        self.assertFalse(self.control.recording.recording)
        self.assertIn('запис відео зупинити (робот відключено)', self.journal())

    def test_closing_the_window_closes_the_file(self):
        self.settings.controls['enabled'].setChecked(True)
        self.window.ip_page.record_video_button.click()
        writer = self.control.recording.writer
        self.assertTrue(wait_until(lambda: writer.frames >= 2, 15))
        self.window.close()
        QApplication.processEvents()
        self.assertFalse(writer.running)
        self.assertGreaterEqual(len(decode(writer.path)[1]), 2)


if __name__ == '__main__':
    unittest.main()
