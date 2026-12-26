"""S15 V4: the plate on the picture: delay, loss, bitrate; for every camera, switched by the right mouse button."""
import dataclasses
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from tests import WatchdogTestCase
from tests.test_s13_interface import InterfaceCase, cameras
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

import app
from robot.cameras import Camera, CameraSetup, Layout
from ui import video_plate
from ui.extra_camera import ExtraCamera

REFRESH = ExtraCamera.refresh                    # InterfaceCase replaces it: no timers in the tests
SHOTS = Path(__file__).resolve().parents[1] / 'screenshots' / 's15'


def numbers(kind='udp', loss=0.03, kbps=480.0):
    return {'kind': kind, 'loss': loss if kind == 'udp' else None, 'kbps': kbps}


class TextTests(WatchdogTestCase):
    def test_all_is_well_three_numbers_and_no_word(self):
        self.assertEqual(video_plate.plate_text('ok', 120.4, numbers(), 'SD'), '120 мс · втрати 3 % · 480 кбіт/с · SD')
        self.assertEqual(video_plate.plate_text('ok', 120, numbers(loss=0.004), ''), '120 мс · втрати <1 % · 480 кбіт/с')
        self.assertEqual(video_plate.plate_text('ok', 120, numbers(loss=0.0), ''), '120 мс · втрати 0 % · 480 кбіт/с')

    def test_tcp_and_srt_never_say_zero_per_cent(self):
        self.assertEqual(video_plate.plate_text('ok', 90, numbers('tcp'), 'HD'), '90 мс · TCP · 480 кбіт/с · HD')
        self.assertEqual(video_plate.plate_text('ok', 90, numbers('srt'), ''), '90 мс · SRT · 480 кбіт/с')

    def test_ffmpeg_gives_neither(self):
        self.assertEqual(video_plate.plate_text('ok', 90, None, 'SD'), '90 мс · SD')

    def test_the_state_only_when_something_is_wrong_and_then_no_old_numbers(self):
        self.assertEqual(video_plate.plate_text('reconnect', 500, numbers(), 'SD', attempt=2),
                         'відео: перепідключення · спроба 2')
        self.assertEqual(video_plate.plate_text('no_signal', 500, None, 'SD'), 'відео: немає сигналу')
        self.assertEqual(video_plate.plate_text('switch', None, None, '', attempt='SD'), 'відео: перемикаю на SD')
        self.assertEqual(video_plate.plate_text('catchup', 900, numbers('tcp'), ''),
                         'відео: наздоганяю · 900 мс · TCP · 480 кбіт/с')

    def test_a_loss_on_udp_is_the_figure_on_tcp_the_picture_waits(self):
        self.assertEqual(video_plate.plate_text('loss', 100, numbers(), ''), '100 мс · втрати 3 % · 480 кбіт/с')
        for state, words in (('damaged', 'пошкоджений кадр від камери'), ('late', 'затримка потоку')):      # S16 B6
            self.assertEqual(video_plate.plate_text(state, 100, numbers('tcp'), ''), 'відео: {} · TCP · 480 кбіт/с'.format(words))
        self.assertEqual(video_plate.plate_text('loss', 100, numbers('srt'), ''), 'відео: втрата пакетів · SRT · 480 кбіт/с')

    def test_the_width_does_not_follow_every_digit(self):
        widths = {video_plate.widest(video_plate.plate_text('ok', ms, numbers(loss=loss, kbps=kbps), 'SD'))
                  for ms, loss, kbps in ((7, 0.0, 90), (99, 0.02, 480), (100, 0.004, 999), (850, 0.12, 1480))}
        self.assertEqual(len(widths), 1, widths)


class PlateTests(WatchdogTestCase):
    def worker(self, state=('ok', ''), link=None):
        worker = Mock(spec=['hud_state', 'take_metrics', 'link_numbers', 'stream'])
        worker.hud_state.return_value = state
        worker.take_metrics.return_value = {'stream_lag_ms': 100.0}
        worker.link_numbers.return_value = link or numbers()
        worker.stream = 'sd'
        return worker

    def test_numbers_change_at_most_once_a_second_a_state_at_once(self):
        plate, worker = video_plate.VideoPlate(), self.worker()
        seen = []
        for step in range(30):                                   # 3 s
            worker.take_metrics.return_value = {'stream_lag_ms': 100.0 + step}
            seen.append(plate.text(worker, 10.0 + step / 10.0, ''))
        self.assertLessEqual(len(set(seen)), 4)
        self.assertGreaterEqual(len(set(seen)), 3)
        worker.hud_state.return_value = ('reconnect', 1)
        self.assertEqual(plate.text(worker, 13.0, ''), 'відео: перепідключення · спроба 1')
        worker.hud_state.return_value = ('ok', '')
        self.assertTrue(plate.text(worker, 13.1, '').startswith('129 мс'))

    def test_no_frame_for_long_is_a_state_of_its_own(self):
        plate, worker = video_plate.VideoPlate(), self.worker()
        self.assertEqual(plate.text(worker, 10.0, '', stalled=True), 'відео: немає сигналу')

    def test_srt_through_the_local_gateway_is_srt(self):
        plate = video_plate.VideoPlate()
        self.assertEqual(plate.text(self.worker(link=numbers('tcp')), 10.0, '', srt=True), '100 мс · SRT · 480 кбіт/с')

    def test_ten_per_cent_of_the_link_are_ten_on_the_plate(self):
        """tools.link_impairment between a camera and the PyAV capture: whole datagrams go missing, FFmpeg says so."""
        import logging
        from pyav_capture import PyAvRtspCapture
        from tests.test_pyav_capture import FakeContainer, FakePacket
        from tools.link_impairment import LinkImpairment
        link = LinkImpairment(loss=0.10, seed=7)

        class Lossy(FakeContainer):
            def demux(self, _stream):
                missing = 0
                for packet in self.packets:
                    arrived = 0
                    for _ in range(4):                           # four RTP packets a frame
                        if not link.submit(b'x' * 1400):
                            missing += 1
                            continue
                        if missing:
                            logging.getLogger('libav.rtsp').warning('RTP: missed %d packets', missing)
                            missing = 0
                        arrived += 1
                    if arrived:
                        packet.size = arrived * 1400
                        yield packet
        container = Lossy([FakePacket(n, n % 25 == 0) for n in range(400)])
        capture = PyAvRtspCapture('rtsp://127.0.0.1/1', 'udp', opener=lambda *_a: container)
        self.addCleanup(capture.release)
        capture._thread.join(10)
        loss = capture.link_numbers()['loss']
        print('\nloss on the plate: {:.1%}'.format(loss))
        self.assertTrue(0.08 <= loss <= 0.12, loss)


class CameraModelTests(WatchdogTestCase):
    def test_on_for_the_main_camera_and_kept_in_the_profile(self):
        main, extra = cameras(2)
        self.assertTrue(main.shows_data)
        self.assertFalse(extra.shows_data)
        self.assertNotIn('show_data', main.to_json())            # an untouched camera is saved as before
        for camera in (main, extra):
            for value in (True, False):
                again = Camera.from_json(dataclasses.replace(camera, show_data=value).to_json())
                self.assertIs(again.shows_data, value)


class WindowTests(InterfaceCase):
    def two(self):
        self.save(CameraSetup(tuple(cameras(2)), Layout()))
        window = self.open()
        self.place_worker(window)
        return window

    def place_worker(self, window):
        worker = PlateTests.worker(self)
        for name in ('video_state_text', 'isRunning', 'request', 'wait'):
            setattr(worker, name, Mock(return_value=''))
        window.worker, window.worker_source_type, window._last_new_frame_at = worker, 'rtsp', 100.0
        self.addCleanup(setattr, window, 'worker', None)

    def entry(self, name):
        menu = self.window.ip_page.cameras_view.menu_for(name)
        return next((a for a in menu.actions() if a.objectName() == 'showVideoData'), None)

    def test_two_cameras_each_with_its_own_loss(self):
        window = self.two()
        window._update_stale_indicator(100.1)
        self.assertEqual(window.canvas.hud_text, '100 мс · втрати 3 % · 480 кбіт/с')
        extra = window.cameras.extras['cam2']
        extra.worker = PlateTests.worker(self, link=numbers(loss=0.12, kbps=300))
        extra.scaler = Mock(take=Mock(return_value=None))
        self.addCleanup(setattr, extra, 'worker', None)
        REFRESH(extra)
        self.assertEqual(extra.canvas.hud_text, '')              # off for an extra camera
        self.entry('cam2').trigger()
        self.assertIs(window.cameras.extras['cam2'], extra)      # its connection goes on
        REFRESH(extra)
        self.assertEqual(extra.canvas.hud_text, '100 мс · втрати 12 % · 300 кбіт/с · SD')
        window._update_stale_indicator(101.5)
        self.assertEqual(window.canvas.hud_text, '100 мс · втрати 3 % · 480 кбіт/с')

    def test_the_mark_is_kept_per_camera_and_after_a_restart(self):
        self.two()
        self.assertTrue(self.entry('cam1').isChecked())
        self.assertFalse(self.entry('cam2').isChecked())
        self.entry('cam1').trigger()
        self.entry('cam2').trigger()
        self.assertFalse(self.entry('cam1').isChecked())
        again = self.open()
        self.assertIsNot(again, None)
        self.assertFalse(self.entry('cam1').isChecked())
        self.assertTrue(self.entry('cam2').isChecked())

    def test_editing_the_camera_list_keeps_it(self):
        window = self.two()
        self.entry('cam1').trigger()
        editor = window.ip_page.camera_editor
        self.assertEqual([c.shows_data for c in editor.cameras()], [False, False])

    def test_switched_off_no_plate_but_the_banner(self):
        window = self.two()
        self.entry('cam1').trigger()
        window._update_stale_indicator(100.1)
        self.assertEqual(window.canvas.hud_text, '')
        window.worker.video_state_text = Mock(return_value='')
        window._update_stale_indicator(104.0)
        self.assertEqual(window.canvas.hud_text, '')
        self.assertIn('немає сигналу', window.canvas.stale_text)

    def test_in_the_driving_mode_and_the_custom_layout_too(self):
        window = self.two()
        window.cameras.set_layout(Layout('custom', (('cam1', (0, 0, 0.6, 0.6)), ('cam2', (0.5, 0.5, 0.5, 0.5)))))
        window._show_camera_tiles()
        self.assertIsNotNone(self.entry('cam2'))
        window.driving.enter('screen')
        self.addCleanup(lambda: window.driving.leave() if window.driving.active else None)
        self.assertIsNotNone(self.entry('cam1'))
        self.entry('cam1').trigger()
        window._update_stale_indicator(100.1)
        self.assertEqual(window.canvas.hud_text, '')

    def test_the_menu_entry_says_what_the_number_is_and_what_ffmpeg_lacks(self):
        window = self.two()
        self.assertIn('найкращого', self.entry('cam1').toolTip())
        self.assertNotIn('FFmpeg', self.entry('cam1').toolTip())
        window._applied_video = dict(window._applied_video, capture_backend='ffmpeg')
        self.assertIn('FFmpeg цього не повідомляє, доступно з PyAV і GStreamer', self.entry('cam1').toolTip())

    def test_the_old_check_box_is_gone_and_no_hides_the_main_plate_once(self):
        self.save(CameraSetup(tuple(cameras(2)), Layout()))
        window = self.open()
        self.assertIsNone(window.findChild(app.QCheckBox, 'hudKbps'))
        window.settings_store.setValue('ui/hud_kbps', 'false')
        window._load_cameras(window.cameras.profile)
        self.assertFalse(window.cameras.setup.main().shows_data)
        self.assertFalse(window.settings_store.contains('ui/hud_kbps'))
        window._show_camera_tiles()
        self.entry('cam1').trigger()
        window._load_cameras(window.cameras.profile)
        self.assertTrue(window.cameras.setup.main().shows_data)

    def test_the_plate_is_readable_on_white_and_on_black(self):
        SHOTS.mkdir(parents=True, exist_ok=True)
        for level, name in ((255, 'v4_contrast_white.png'), (0, 'v4_contrast_black.png')):
            canvas = app.VideoCanvas()
            self.addCleanup(canvas.deleteLater)
            canvas.resize(640, 480)
            canvas.set_frame(np.full((480, 640, 3), level, np.uint8))
            canvas.set_hud_text('120 мс · втрати 3 % · 480 кбіт/с · SD')
            shot = canvas.grab()
            shot.save(str(SHOTS / name))
            image = shot.toImage().convertToFormat(QImage.Format.Format_Grayscale8)
            row = [image.pixelColor(x, 474).red() for x in range(8, 60)]      # inside the plate, below the letters
            plate = max(set(row), key=row.count)
            contrast = (1.05) / ((plate / 255.0) ** 2.2 + 0.05)               # white letters
            self.assertGreater(contrast, 4.5, (name, plate))
            self.assertLess(app.HUD_PLATE_ALPHA, 190)                         # more transparent than it was


class EndedCameraTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_an_extra_camera_that_ended_shows_no_old_numbers(self):
        from ui.extra_camera import ExtraCamera

        for end in ('stop', 'retire'):
            with self.subTest(end), patch('ui.extra_camera.QTimer'):
                extra = ExtraCamera.__new__(ExtraCamera)
                extra.timer, extra.canvas, extra.scaler, extra.worker = Mock(), Mock(), Mock(), Mock()
                extra._ending = None
                getattr(ExtraCamera, end)(extra)
                extra.canvas.set_hud_text.assert_called_with('')


if __name__ == '__main__':
    unittest.main()
