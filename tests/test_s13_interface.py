"""S13 U: camera layouts, «Режим їзди», the video page, the detector tab. Offscreen, no network, no real worker."""

import dataclasses
import itertools
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from tests import WatchdogTestCase
from tests.test_s13_camera_windows import FakeWorker, WindowCase

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

import app
from app import DEFAULT_SETTINGS, MainWindow
from params import PARAM_SPECS
from robot.cameras import Camera, CameraSetup, Layout
from ui.camera_layout import preset_rects

SHOTS = Path(__file__).resolve().parents[1] / 'screenshots' / 's13'
WIDE, OLD = 16 / 9, 4 / 3
SHAPES = (WIDE, OLD, WIDE, OLD, WIDE, WIDE)
SIZES = ((1100, 720), (1500, 920), (2560, 1440))
COLORS = ('#35618f', '#8f5a35', '#3f8f5a', '#7a4a90', '#8f8635', '#357f8f')


def cameras(count):
    return tuple(Camera('cam{}'.format(i + 1), hd_url='rtsp://127.0.0.1:{}/1'.format(9000 + i),
                        sd_url='rtsp://127.0.0.1:{}/2'.format(9000 + i), role='main' if i == 0 else 'extra')
                 for i in range(count))


def overlap(a, b):
    return min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]) > 0 and min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]) > 0


class PresetTests(WatchdogTestCase):
    def test_every_preset_keeps_shapes_and_uses_the_area(self):
        for preset, count, (width, height) in itertools.product(('main_side', 'grid'), (1, 2, 3, 4, 6),
                                                                ((1088, 560), (1488, 760), (2548, 1280), (500, 900))):
            with self.subTest(preset=preset, count=count, size=(width, height)):
                names = ['c{}'.format(i) for i in range(count)]
                shapes = dict(zip(names, SHAPES))
                rects = preset_rects(preset, names, 'c0', width, height, aspects=shapes)
                self.assertEqual(set(rects), set(names))
                for name, (x, y, w, h) in rects.items():
                    self.assertTrue(x >= 0 and y >= 0 and x + w <= width and y + h <= height, (name, rects[name]))
                    self.assertAlmostEqual(w / h, shapes[name], delta=0.03 * shapes[name])
                for a, b in itertools.combinations(rects.values(), 2):
                    self.assertFalse(overlap(a, b), (a, b))
                if count == 1:
                    self.assertTrue(rects['c0'][2] >= width - 2 or rects['c0'][3] >= height - 2, rects)
                elif preset == 'main_side':
                    self.assertEqual(max(rects, key=lambda n: rects[n][2] * rects[n][3]), 'c0')


class InterfaceCase(WindowCase):
    def frames(self, on=True):
        """What a connected camera shows: a picture of its shape."""
        area = self.window.ip_page.cameras_view
        for index, tile in enumerate(area.tiles.values()):
            image = QImage(640, round(640 / SHAPES[index % 6]), QImage.Format.Format_RGB888)
            image.fill(QColor(COLORS[index % 6]))
            tile.canvas._image = image if on else QImage()
            tile.canvas._empty_label.setVisible(not on)
            tile.canvas.update()
        area.check_shapes()

    def place(self, count, preset='main_side', rects=()):
        self.save(CameraSetup(cameras(count), Layout(preset, rects)))

    def rects(self):
        return {name: tile.geometry().getRect() for name, tile in self.window.ip_page.cameras_view.tiles.items()}

    def shot(self, name):
        SHOTS.mkdir(parents=True, exist_ok=True)
        self.window.grab().save(str(SHOTS / (name + '.png')))


class LayoutMatrixTests(InterfaceCase):
    def check(self, count, preset):
        area = self.window.ip_page.cameras_view
        rects = self.rects()
        self.assertEqual(len(rects), count)
        for index, (name, tile) in enumerate(area.tiles.items()):
            x, y, w, h = rects[name]
            self.assertTrue(x >= 0 and y >= 0 and x + w <= area.width() and y + h <= area.height(), (name, rects))
            self.assertAlmostEqual(w / h, SHAPES[index], delta=0.03 * SHAPES[index])
            self.assertEqual(tile.canvas.geometry().getRect(), (0, 0, w, h))     # only the picture (U1)
        for a, b in itertools.combinations(rects.values(), 2):
            self.assertFalse(overlap(a, b), (a, b))

    def test_presets_at_three_sizes_before_and_after_connecting(self):
        self.open()
        for count, preset in itertools.product((1, 2, 3, 4, 6), ('main_side', 'grid')):
            self.place(count, preset)
            self.window._ip_profile_chosen('')
            self.window._ip_profile_chosen('s13')
            for size in SIZES:
                with self.subTest(count=count, preset=preset, size=size):
                    self.window.resize(*size)
                    self.frames(False)
                    self.settle()
                    self.assertEqual(len(self.rects()), count)
                    self.frames()
                    self.settle()
                    self.check(count, preset)
                    self.shot('u3_{}_{}cam_{}x{}'.format(preset, count, *size))
        self.window._show_selection_page()                      # re-entry
        self.enter('s13')
        self.frames()
        self.check(6, 'grid')

    def test_the_picture_fills_the_area_and_the_label_takes_no_height(self):
        self.place(1)
        self.open()
        self.frames()
        area = self.window.ip_page.cameras_view
        tile = area.tiles['cam1']
        self.assertTrue(tile.width() >= area.width() - 2 or tile.height() >= area.height() - 2)
        self.assertIs(tile.title.parentWidget(), tile)
        for word in ('cam1', 'основна', 'детектор'):
            self.assertIn(word, tile.title.text())
        self.assertTrue(tile.hint.isHidden())
        self.window.canvas.set_draw_mode(True)
        self.window._sync_tile_labels()
        self.assertFalse(tile.hint.isHidden())
        self.window.canvas.set_draw_mode(False)
        self.window.alert_banner.setText('НОВИЙ ОБ’ЄКТ #3')
        self.window.alert_banner.setProperty('alert', True)
        self.window._sync_tile_labels()
        self.assertEqual((tile.alert.text(), tile.alert.isHidden()), ('НОВИЙ ОБ’ЄКТ #3', False))
        self.shot('u1_one_camera_with_alert')

    def test_another_shape_of_the_same_camera_in_a_custom_layout_keeps_its_centre(self):
        self.place(2, 'custom', (('cam1', (0.1, 0.1, 0.5, 0.5)), ('cam2', (0.6, 0.6, 0.3, 0.3))))
        self.open()
        self.frames()
        before = self.window.ip_page.cameras_view.tiles['cam1'].geometry()
        self.window.canvas._image = QImage(640, 480, QImage.Format.Format_RGB888)
        self.window.ip_page.cameras_view.check_shapes()
        after = self.window.ip_page.cameras_view.tiles['cam1'].geometry()
        self.assertAlmostEqual(after.width() / after.height(), OLD, delta=0.03)
        self.assertLess((after.center() - before.center()).manhattanLength(), 5)
        self.assertAlmostEqual(after.width() * after.height(), before.width() * before.height(),
                               delta=0.05 * before.width() * before.height())


class CustomLayoutTests(InterfaceCase):
    def mouse(self, canvas, kind, pos):
        point = QPointF(pos)
        buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton
        QApplication.sendEvent(canvas, QMouseEvent(kind, point, QPointF(canvas.mapToGlobal(pos)), button, buttons,
                                                   Qt.KeyboardModifier.NoModifier))

    def drag(self, name, start, by):
        canvas = self.window.ip_page.cameras_view.tiles[name].canvas
        self.mouse(canvas, QEvent.Type.MouseButtonPress, start)
        self.mouse(canvas, QEvent.Type.MouseMove, start + by)
        self.mouse(canvas, QEvent.Type.MouseButtonRelease, start)

    def choose(self, preset):
        combo = self.window.ip_page.layout_combo
        combo.setCurrentIndex(combo.findData(preset))
        self.window._camera_layout_chosen()
        self.settle()

    def test_from_the_screen_by_hand_saved_and_opened_again(self):
        self.place(3)
        window = self.open()
        self.frames()
        seen = self.rects()
        self.choose('custom')
        self.assertEqual(self.rects(), seen)                                     # starts from what is on the screen
        self.drag('cam2', QPoint(60, 40), QPoint(-150, 60))
        moved = self.rects()
        self.assertEqual((moved['cam2'][0], moved['cam2'][1], moved['cam2'][2]),
                         (seen['cam2'][0] - 150, seen['cam2'][1] + 60, seen['cam2'][2]))
        x, y, w, h = moved['cam2']
        self.drag('cam2', QPoint(w - 1, h - 1), QPoint(-40, -30))
        x2, y2, w2, h2 = self.rects()['cam2']
        self.assertEqual((x2, y2), (x, y))
        self.assertLess(w2, w)
        self.assertAlmostEqual(w2 / h2, OLD, delta=0.04)
        window.driving.shortcuts['C'].activated.emit()
        self.assertIn('збережено', window.ip_page.cameras_view._message.text())
        stored = self.store.get('s13').camera_setup.layout
        self.assertEqual((stored.preset, stored.rects[-1][0]), ('custom', 'cam2'))     # touched last = in front
        placed = self.rects()
        window._show_selection_page()
        self.enter('s13')
        self.frames()
        for name, rect in self.rects().items():
            for a, b in zip(rect, placed[name]):
                self.assertAlmostEqual(a, b, delta=3)
        self.shot('u3_custom_3cam')
        # a deleted camera leaves its place, a new one gets a free one
        left = cameras(3)[:2] + (Camera('new', hd_url='rtsp://127.0.0.1:9100/1', role='extra'),)
        self.save(CameraSetup(left, stored))
        window._ip_profile_chosen('')
        window._ip_profile_chosen('s13')
        self.settle()
        self.assertEqual(set(self.rects()), {'cam1', 'cam2', 'new'})

    def test_zones_take_the_mouse_while_they_are_edited(self):
        self.place(2, 'custom')
        self.open()
        self.frames()
        self.window.canvas.set_draw_mode(True)
        before = self.rects()
        self.drag('cam1', QPoint(80, 60), QPoint(70, 50))
        self.assertEqual(self.rects(), before)

    def test_own_windows_have_the_shape_and_remember_their_place(self):
        self.place(2, 'windows')
        window = self.open()
        self.frames()
        area = window.ip_page.cameras_view
        own = area.windows['cam2']
        own.setGeometry(120, 90, 700, 500)
        QTest.qWait(500)
        self.assertAlmostEqual(own.width() / own.height(), OLD, delta=0.03)
        started = list(FakeWorker.started)
        own.close()
        self.assertEqual((FakeWorker.started, len(area.tiles)), (started, 2))
        place = area.window_places['cam2']
        window._show_selection_page()
        self.enter('s13')
        self.assertEqual(window.ip_page.cameras_view.windows['cam2'].geometry().getRect()[:2], place[:2])

    def test_a_new_shape_never_moves_the_top_of_an_own_window_off_the_screen(self):
        self.place(2, 'windows')
        own = self.open().ip_page.cameras_view.windows['cam2']
        screen = own.screen().availableGeometry()
        own.setGeometry(screen.x() + 2, screen.y() + 2, 640, 360)       # 4:3 about the same centre: 58 px higher
        self.frames()
        self.settle()
        self.assertAlmostEqual(own.width() / own.height(), OLD, delta=0.03)
        self.assertGreaterEqual(own.frameGeometry().top(), screen.top())
        self.assertGreaterEqual(own.frameGeometry().left(), screen.left())

    def test_the_right_click_menu_of_every_camera(self):
        self.place(3)
        self.open()
        area = self.window.ip_page.cameras_view
        for name in area.tiles:
            texts = ' | '.join(action.text() for action in area.menu_for(name).actions())
            with self.subTest(camera=name):
                for part in ('основн', 'Показати', 'лише ця камера', 'Перевірити потік', 'Перепідключити'):
                    self.assertIn(part, texts)


class DrivingModeTests(InterfaceCase):
    def test_only_the_cameras_and_one_line_and_everything_back(self):
        self.place(3)
        window = self.open()
        window.resize(1500, 920)
        window.video_connect.click() if hasattr(window, 'video_connect') else None
        self.frames()
        self.settle()
        page, geometry = window.ip_page, window.geometry()
        page.tabs.setCurrentIndex(0)
        started, commands = list(FakeWorker.started), list(getattr(window.worker, 'commands', ()))
        window.driving.shortcuts['Q'].activated.emit()
        self.settle()
        self.assertTrue(window.driving.active and window.isFullScreen())
        self.assertFalse(page.top_bar.isVisible() or page.bottom_panel.isVisible() or page.tabs.tabBar().isVisible())
        self.assertTrue(window.driving.line.isVisible())
        self.assertGreaterEqual(page.cameras_view.width(), window.width() - 6)
        self.shot('u4_driving_mode')
        window.alert_banner.setText('НОВИЙ ОБ’ЄКТ #7')
        window.alert_banner.setProperty('alert', True)
        window.driving.refresh()
        self.assertIn('НОВИЙ ОБ’ЄКТ #7', window.driving.line.text())
        self.assertIn('190, 25, 25', window.driving.line.styleSheet())
        self.shot('u4_driving_mode_alert')
        with patch.object(window.actions, 'stop') as stop:
            QTest.keyClick(page.cameras_view, Qt.Key.Key_Space)
            self.assertTrue(stop.called)
        window.driving.shortcuts['Esc'].activated.emit()
        self.settle()
        self.assertFalse(window.driving.active or window.isFullScreen())
        self.assertTrue(page.top_bar.isVisible() and page.bottom_panel.isVisible())
        self.assertEqual(window.geometry(), geometry)
        self.assertEqual((FakeWorker.started, list(getattr(window.worker, 'commands', ()))), (started, commands))

    def test_custom_is_scaled_as_a_whole(self):
        self.place(2, 'custom', (('cam1', (0.0, 0.0, 0.6, 0.6)), ('cam2', (0.6, 0.6, 0.3, 0.3))))
        window = self.open()
        self.frames()
        before = self.rects()
        window.driving.enter('екран')
        self.settle()
        after = self.rects()
        factors = [after[n][2] / before[n][2] for n in before] + [after[n][3] / before[n][3] for n in before]
        self.assertLess(max(factors) - min(factors), 0.03)
        window.driving.leave()
        self.settle()
        for name in before:
            for a, b in zip(self.rects()[name], before[name]):
                self.assertAlmostEqual(a, b, delta=2)

    def test_keys_do_nothing_while_typing_and_the_catalogue_has_it(self):
        window = self.open()
        with patch.object(QApplication, 'focusWidget', return_value=QLineEdit()):
            window.driving.shortcuts['Q'].activated.emit()
        self.assertFalse(window.driving.active)
        self.assertIn('view.driving', [action for action, _group, _title in window.action_bindings.catalog.entries()])
        ok, text = window.action_bindings.catalog._do('view.driving', 'екран', 'press')
        self.assertTrue(ok and window.driving.active, text)
        window._show_selection_page()
        self.assertFalse(window.driving.active)

    def test_own_windows_come_into_the_driving_mode_and_unsaved_moves_stay(self):
        self.place(3, 'windows')
        window = self.open()
        self.frames()
        area = window.ip_page.cameras_view
        window.driving.enter('екран')
        self.settle()
        self.assertEqual((area.windows, {t.parentWidget() is area for t in area.tiles.values()}), ({}, {True}))
        window.driving.leave()
        self.settle()
        self.assertEqual(set(area.windows), {'cam2', 'cam3'})
        combo = window.ip_page.layout_combo
        combo.setCurrentIndex(combo.findData('main_side'))
        window._camera_layout_chosen()
        combo.setCurrentIndex(combo.findData('custom'))
        window._camera_layout_chosen()
        self.settle()
        area.tiles['cam2'].move(5, 7)
        area._tile_edited('cam2')
        moved = self.rects()
        window.driving.enter('екран')
        window.driving.leave()
        self.settle()
        for name, rect in self.rects().items():
            for a, b in zip(rect, moved[name]):
                self.assertAlmostEqual(a, b, delta=3)
        self.assertEqual(self.store.get('s13').camera_setup.layout.preset, 'windows')     # nothing saved by itself

    def test_another_page_ends_it_and_c_works_only_with_the_cameras(self):
        window = self.open()
        window.driving.enter('екран')
        window.ip_page.tabs.setCurrentIndex(1)
        self.assertFalse(window.driving.active)
        self.assertEqual(window.ip_page.tabs.currentIndex(), 1)
        with patch.object(window, '_camera_layout_save') as save:
            window.driving.shortcuts['C'].activated.emit()
            save.assert_not_called()
            window.ip_page.tabs.setCurrentIndex(0)
            window.driving.shortcuts['C'].activated.emit()
            save.assert_called_once()

    def test_the_classic_window_has_its_own_picture_again(self):
        window = self.open()
        window._show_selection_page()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('camera'))
        window.choose_setup_button.click()
        self.settle()
        self.assertIs(window.canvas.parentWidget(), window._video_box)
        self.assertFalse(any(tile.canvas is window.canvas for tile in window.ip_page.cameras_view.tiles.values()))
        self.assertFalse(window.stop_source_button.isHidden())


class VideoPageTests(InterfaceCase):
    def test_a_failed_save_changes_no_transport(self):
        window = self.open()
        window.video_transport.setCurrentIndex(window.video_transport.findData('udp'))
        with patch.object(window.cameras, 'save_stream_options', side_effect=OSError('locked')):
            window.video_apply.click()
        self.assertEqual([c.transport for c in window.cameras.setup.cameras], ['tcp', 'tcp', 'udp'])
        self.assertIn('Не збережено', window.video_result.text())

    def test_a_new_srt_camera_shows_its_row_after_saving_the_list(self):
        window = self.open()
        self.assertNotIn('srt_latency_ms', self.rows())
        editor = window.ip_page.camera_editor
        editor.add_row(None)
        editor.table.item(3, 1).setText('srt://127.0.0.1:9400')
        self.assertTrue(editor.save())
        self.assertIn('srt_latency_ms', self.rows())

    def rows(self):
        return {key for key in app.PAIR_ROWS
                if not self.window.findChild(app.QWidget, 'sourceWidget:' + key).isHidden()}

    def test_only_the_parameters_of_the_pair(self):
        window = self.open()
        for backend, transport, there, away in (
                ('pyav', 'tcp', {'rtsp_gap_hold'}, {'gst_decoder', 'gst_retransmission', 'gst_latency_ms', 'srt_latency_ms'}),
                ('gstreamer', 'tcp', {'gst_decoder', 'gst_latency_ms'}, {'gst_retransmission', 'rtsp_gap_hold', 'srt_latency_ms'}),
                ('gstreamer', 'udp', {'gst_decoder', 'gst_retransmission'}, {'rtsp_gap_hold', 'srt_latency_ms'})):
            with self.subTest(pair=(backend, transport)):
                window.capture_backend.setCurrentIndex(window.capture_backend.findData(backend))
                window.video_transport.setCurrentIndex(window.video_transport.findData(transport))
                shown = self.rows()
                self.assertTrue(there <= shown and not away & shown, shown)

    def test_an_srt_camera_shows_its_row_and_keeps_srt(self):
        srt = Camera('ship', hd_url='srt://127.0.0.1:8890', role='extra', transport='srt')
        self.save(CameraSetup(cameras(2) + (srt,)))
        window = self.open()
        self.assertIn('srt_latency_ms', self.rows())
        self.assertIn('ship (SRT)', window.video_transport_note.text())
        window.video_transport.setCurrentIndex(window.video_transport.findData('udp'))
        window.video_apply.click()
        self.assertEqual([c.transport for c in self.store.get('s13').camera_setup.cameras], ['udp', 'udp', 'srt'])
        window._camera_menu_transport('cam2', 'tcp')                                    # the last action wins
        self.assertEqual([c.transport for c in self.store.get('s13').camera_setup.cameras], ['udp', 'tcp', 'srt'])
        self.assertIn('cam2 (TCP)', window.video_transport_note.text())

    def test_the_profile_asks_no_transport_and_knows_srt_from_the_link(self):
        window = self.open()
        editor = window.ip_page.camera_editor
        self.assertEqual([editor.table.horizontalHeaderItem(i).text() for i in range(editor.table.columnCount())],
                         ['Назва', 'HD URL', 'SD URL', 'Роль'])
        self.assertEqual([c.transport for c in editor.cameras()], ['tcp', 'tcp', 'udp'])      # as stored
        window.video_transport.setCurrentIndex(window.video_transport.findData('udp'))
        window.video_apply.click()
        editor.add_row(None)
        editor.table.item(3, 1).setText('rtsp://127.0.0.1:9300/1')
        editor.add_row(None)
        editor.table.item(4, 1).setText('srt://127.0.0.1:9400')
        self.assertEqual([c.transport for c in editor.cameras()][3:], ['udp', 'srt'])


class DetectorTabTests(InterfaceCase):
    COMMON = {'corruption_filter_enabled', 'wind_stabilization', 'exposure_guard_enabled', 'brightness_compensation_enabled',
              'warmup_frames', 'morph_open_size', 'morph_close_size', 'min_area_px', 'blob_merge_distance', 'fill_ratio',
              'tracker_type', 'tracker_max_age', 'tracker_box_memory_s', 'alarm_volume_pct', 'alarm_muted',
              'analysis_max_stride'}
    OWN = {'subsense': {'subsense_min_color_dist_threshold', 'subsense_color_input'},
           'gsoc': {'gsoc_replace_rate', 'gsoc_hits_threshold', 'preprocessing_blur_size'},
           'mog2': {'mog2_var_threshold', 'mog2_history', 'preprocessing_blur_size'}}

    def visible(self):
        found = set()
        for key, label in self.window._param_labels.items():
            widget = label.parentWidget()
            while widget is not None and widget is not self.window.params_panel and not widget.isHidden():
                widget = widget.parentWidget()
            if widget is self.window.params_panel or widget is None:
                found.add(key)
        return found

    def test_only_what_the_algorithm_uses(self):
        window = self.open()
        for algorithm, own in self.OWN.items():
            with self.subTest(algorithm=algorithm):
                window.algorithm_combo.setCurrentIndex(window.algorithm_combo.findData(algorithm))
                window.show_advanced_params.setChecked(False)
                self.assertEqual(self.visible(), self.COMMON | own)
                window.show_advanced_params.setChecked(True)
                foreign = {k for k in self.visible() if PARAM_SPECS[k].subsection in
                           {'MOG2', 'GSOC', 'SuBSENSE'} - {{'mog2': 'MOG2', 'gsoc': 'GSOC', 'subsense': 'SuBSENSE'}[algorithm]}}
                self.assertEqual(foreign, set())
                names = [window.preset_combo.itemData(i) for i in range(window.preset_combo.count())]
                self.assertEqual(names, [] if algorithm == 'mog2' else [algorithm + '_day', algorithm + '_night'])
                self.assertEqual(window.reset_optimal_button.isHidden(), algorithm == 'mog2')
        self.assertTrue(window.stop_source_button.isHidden())

    def test_algorithm_and_size_live_in_the_detector_tab_and_work_at_once(self):
        window = self.window = MainWindow(None, None)
        self.addCleanup(self.close)
        for widget in (window.algorithm_combo, window.processing_mode_combo):
            self.assertFalse(window.selection_page.isAncestorOf(widget))
        self.enter('s13')
        for widget in (window.algorithm_combo, window.processing_mode_combo):
            self.assertTrue(window.ip_page.detector_tab.isAncestorOf(widget))
        window.ip_page.connect_video_button.click()
        starts, worker = list(FakeWorker.started), window.worker
        window.algorithm_combo.setCurrentIndex(window.algorithm_combo.findData('gsoc'))
        self.assertEqual((worker.algorithm, window.worker is worker, FakeWorker.started), ('gsoc', True, starts))
        self.assertEqual(window.settings_store.value('algorithm'), 'gsoc')


class OtherAlgorithmWhileRunningTests(WatchdogTestCase):
    def worker(self, **settings):
        values = dict(DEFAULT_SETTINGS, warmup_frames=2, corruption_filter_enabled=False, **settings)
        return app.CaptureWorker('camera', 0, None, values, 25, None, 'mog2')

    def test_a_new_model_on_the_same_video_and_ids_go_on(self):
        worker = self.worker()
        processor = worker._create_processor(worker._settings_snapshot())
        worker.request('start_detection')
        processor = worker._drain_commands(processor)
        processor._object_memory()._next_id = 9
        worker.set_algorithm('gsoc')
        other = worker._drain_commands(processor)
        self.assertIsNot(other, processor)
        self.assertEqual(type(other).__name__, 'GSOCFrameProcessor')
        self.assertTrue(other.detection_enabled or other.warmup_active)
        self.assertEqual(other._object_memory()._next_id, 9)
        worker.request('disable_detection')
        other = worker._drain_commands(other)
        worker.set_algorithm('mog2')
        self.assertFalse(worker._drain_commands(other).detection_enabled)

    def test_switched_off_stages_do_no_work(self):
        worker = self.worker(wind_stabilization=False)
        processor = worker._create_processor(worker._settings_snapshot())
        frame = np.full((120, 160, 3), 90, np.uint8)
        with patch.object(worker.corruption_filter, 'process', side_effect=AssertionError('works while off')):
            worker._stabilized_detection_frame(frame, worker._settings_snapshot(), processor)
        self.assertEqual((worker._stage_ms['corrupt'], worker._stage_ms['stabilize']), (0.0, 0.0))


if __name__ == '__main__':
    unittest.main()
