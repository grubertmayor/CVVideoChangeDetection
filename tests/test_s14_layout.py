"""S14 C1, C2: «власна» stretches a camera freely; the order of the cameras changes only by the user's command."""

import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from tests import test_s13_interface
from tests.test_s13_interface import InterfaceCase, cameras

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

import app
from robot.cameras import CameraSetup, Layout

SHOTS = Path(__file__).resolve().parents[1] / 'screenshots' / 's14'
BIG_AND_SMALL = (('cam1', (0.0, 0.0, 1.0, 1.0)), ('cam2', (0.6, 0.55, 0.3, 0.3)))


class LayoutCase(InterfaceCase):
    mouse = test_s13_interface.CustomLayoutTests.mouse          # not the class itself: its tests would run here again
    drag = test_s13_interface.CustomLayoutTests.drag
    choose = test_s13_interface.CustomLayoutTests.choose

    def shot(self, name):
        SHOTS.mkdir(parents=True, exist_ok=True)
        self.window.grab().save(str(SHOTS / (name + '.png')))

    def custom(self, rects=BIG_AND_SMALL, count=2):
        self.place(count, 'custom', rects)
        self.open()
        self.frames()
        self.settle()
        self.area = self.window.ip_page.cameras_view
        return self.area

    def order(self):
        """Names back to front, as they really lie on each other."""
        names = {tile: name for name, tile in self.area.tiles.items()}
        return [names[child] for child in self.area.children() if child in names]

    def menu(self, name, text):
        action = next(a for a in self.area.menu_for(name).actions() if a.text() == text)
        self.assertTrue(action.isEnabled())
        action.trigger()
        self.settle()


class FreeSizeTests(LayoutCase):
    def test_one_edge_changes_one_side_and_a_corner_both(self):
        area = self.custom((('cam1', (0.0, 0.0, 0.4, 0.4)), ('cam2', (0.6, 0.6, 0.3, 0.3))))
        x, y, w, h = self.rects()['cam1']
        self.drag('cam1', QPoint(w - 1, h // 2), QPoint(120, 0))
        self.assertEqual(self.rects()['cam1'], (x, y, w + 120, h))
        self.drag('cam1', QPoint(w // 2, h - 1), QPoint(0, 60))
        self.assertEqual(self.rects()['cam1'], (x, y, w + 120, h + 60))
        self.drag('cam1', QPoint(w + 119, h + 59), QPoint(-40, 30))
        self.assertEqual(self.rects()['cam1'], (x, y, w + 80, h + 90))
        self.assertGreater(area.width(), 0)

    def test_the_whole_canvas_and_the_picture_fills_it(self):
        area = self.custom()
        self.menu('cam2', 'На все полотно')
        self.assertEqual(self.rects()['cam2'], (0, 0, area.width(), area.height()))
        canvas = area.tiles['cam2'].canvas
        self.assertEqual(canvas._image_geometry(), canvas.rect())
        self.shot('c1_one_camera_on_the_whole_canvas')
        self.menu('cam2', 'Повернути форму відео')
        _x, _y, w, h = self.rects()['cam2']
        self.assertAlmostEqual(w / h, area.tiles['cam2'].aspect, delta=0.02)

    def test_zones_boxes_and_clicks_are_exact_with_two_scales(self):
        area = self.custom((('cam1', (0.0, 0.0, 0.9, 0.3)), ('cam2', (0.6, 0.6, 0.3, 0.3))))
        canvas = area.tiles['cam1'].canvas
        w, h = canvas.width(), canvas.height()
        self.assertGreater(w / h, 2.5)                                                    # the video is 16:9
        source_w, source_h = canvas.source_frame_size()
        self.assertEqual(canvas._pixel_to_canvas(source_w / 2, source_h / 4), (round(w / 2), round(h / 4)))
        for nx, ny in ((0.1, 0.9), (0.5, 0.5), (0.98, 0.02)):
            px, py = canvas._norm_to_canvas(nx, ny)
            back = canvas._canvas_to_source(px, py)
            self.assertAlmostEqual(back[0], nx, delta=1.0 / w)
            self.assertAlmostEqual(back[1], ny, delta=1.0 / h)

    def test_a_saved_rectangle_is_used_exactly_when_the_shape_of_the_video_changes(self):
        area = self.custom((('cam1', (0.1, 0.1, 0.8, 0.2)), ('cam2', (0.6, 0.6, 0.3, 0.3))))
        before = self.rects()
        self.assertEqual(before['cam1'], tuple(round(v) for v in (0.1 * area.width(), 0.1 * area.height(),
                                                                  0.8 * area.width(), 0.2 * area.height())))
        with patch.object(area.tiles['cam1'].canvas, 'picture_shape', lambda: 4 / 3):
            area.check_shapes()
        self.assertEqual(self.rects(), before)

    def test_driving_mode_shows_the_same_arrangement_on_the_whole_screen(self):
        area = self.custom((('cam1', (0.0, 0.0, 1.0, 0.5)), ('cam2', (0.25, 0.5, 0.5, 0.5))))
        self.window.driving.enter('screen')
        self.settle()
        for name, (x, y, w, h) in (('cam1', (0.0, 0.0, 1.0, 0.5)), ('cam2', (0.25, 0.5, 0.5, 0.5))):
            for got, want in zip(self.rects()[name], (x * area.width(), y * area.height(), w * area.width(), h * area.height())):
                self.assertAlmostEqual(got, want, delta=1.01)
        self.window.driving.leave('screen')

    def test_shift_keeps_the_shape(self):
        self.custom((('cam1', (0.0, 0.0, 0.4, 0.4)), ('cam2', (0.6, 0.6, 0.3, 0.3))))
        canvas = self.area.tiles['cam1'].canvas
        _x, _y, w, h = self.rects()['cam1']
        self.mouse(canvas, QEvent.Type.MouseButtonPress, QPoint(w - 1, h // 2))
        to = QPoint(w + 99, h // 2)
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.Type.MouseMove, QPointF(to), QPointF(canvas.mapToGlobal(to)), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier))
        self.mouse(canvas, QEvent.Type.MouseButtonRelease, to)
        _x, _y, w2, h2 = self.rects()['cam1']
        self.assertEqual(w2, w + 100)
        self.assertAlmostEqual(w2 / h2, w / h, delta=0.02)

    def test_edges_snap_to_the_canvas_and_to_other_cameras(self):
        area = self.custom((('cam1', (0.0, 0.0, 0.5, 0.5)), ('cam2', (0.55, 0.0, 0.3, 0.3))))
        x1, _y1, w1, _h1 = self.rects()['cam1']
        x, y, w, h = self.rects()['cam2']
        self.drag('cam2', QPoint(w // 2, h // 2), QPoint(x1 + w1 - x + 6, 5))                # 6 px from cam1, 5 from the top
        self.assertEqual(self.rects()['cam2'], (x1 + w1, 0, w, h))
        self.drag('cam2', QPoint(w - 1, h // 2), QPoint(area.width() - (x1 + w1 + w) - 5, 0))  # 5 px from the right edge
        self.assertEqual(self.rects()['cam2'], (x1 + w1, 0, area.width() - x1 - w1, h))
        self.drag('cam2', QPoint(20 + w // 2, h // 2), QPoint(0, 40))                        # far from everything: exact
        self.assertEqual(self.rects()['cam2'][1], 40)

    def test_the_other_layouts_keep_the_shape(self):
        area = self.custom()
        self.menu('cam1', 'На все полотно')
        self.choose('main_side')
        for tile in area.tiles.values():
            self.assertAlmostEqual(tile.width() / tile.height(), tile.aspect, delta=0.03)
            self.assertFalse(tile.canvas.stretched)
        self.assertNotIn('На все полотно', [a.text() for a in area.menu_for('cam1').actions()])

    def test_the_classic_window_never_stretches(self):
        self.custom()
        self.assertTrue(self.window.canvas.stretched)
        self.window._show_selection_page()
        self.window._enter_classic_mode()
        self.assertFalse(self.window.canvas.stretched)

    def test_the_scaler_reduces_to_the_stretched_size(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        fit = app.DisplayScaler.fit
        self.assertEqual(fit(frame, (900, 200), stretched=True).shape, (200, 900, 3))
        self.assertEqual(fit(frame, (1600, 200), stretched=True).shape, (200, 1280, 3))      # never enlarged here
        self.assertEqual(fit(frame, (900, 200)).shape[0], 200)
        self.assertEqual(fit(frame, (900, 200)).shape[1], 355)


class OrderTests(LayoutCase):
    def test_a_click_on_the_big_camera_leaves_the_small_one_on_it(self):
        self.custom()
        self.shot('c2_small_on_big_before_the_click')
        self.drag('cam1', QPoint(200, 200), QPoint(0, 0))
        self.assertEqual(self.order(), ['cam1', 'cam2'])
        self.shot('c2_small_on_big_after_the_click')

    def test_nothing_but_the_command_changes_the_order(self):
        self.custom()
        window, area = self.window, self.area
        steps = {
            'move': lambda: self.drag('cam1', QPoint(300, 200), QPoint(-30, 20)),
            'resize': lambda: self.drag('cam1', QPoint(area.tiles['cam1'].width() - 1, 100), QPoint(-50, 0)),
            'menu': lambda: area.menu_for('cam1'),
            'main': lambda: area.makeMain.emit('cam2'),
            'main back': lambda: area.makeMain.emit('cam1'),
            'reconnect': lambda: area.reconnect.emit('cam1'),
            'stream': lambda: area.toggleStream.emit('cam1'),
            'driving': lambda: (window.driving.enter('screen'), self.settle(), window.driving.leave('screen')),
        }
        for name, step in steps.items():
            with self.subTest(step=name):
                step()
                self.settle()
                self.assertEqual(self.order(), ['cam1', 'cam2'])

    def test_front_back_saved_and_opened_again(self):
        self.custom()
        self.menu('cam1', 'На передній план')
        self.assertEqual(self.order(), ['cam2', 'cam1'])
        self.menu('cam1', 'На задній план')
        self.assertEqual(self.order(), ['cam1', 'cam2'])
        self.menu('cam2', 'На задній план')
        self.window.driving.shortcuts['C'].activated.emit()
        stored = self.store.get('s13').camera_setup.layout
        self.assertEqual([name for name, _rect in stored.rects], ['cam2', 'cam1'])
        self.window._show_selection_page()
        self.enter('s13')
        self.frames()
        self.assertEqual(self.order(), ['cam2', 'cam1'])

    def test_a_new_camera_comes_to_the_front(self):
        self.custom(BIG_AND_SMALL, count=2)
        self.save(CameraSetup(cameras(3), Layout('custom', BIG_AND_SMALL)))
        self.window._ip_profile_chosen('')
        self.window._ip_profile_chosen('s13')
        self.settle()
        self.assertEqual(self.order(), ['cam1', 'cam2', 'cam3'])

    def test_a_new_camera_takes_the_shape_of_its_video_until_it_is_moved(self):
        self.place(3, 'custom', BIG_AND_SMALL)
        self.open()                                                  # no frame yet: its shape is only a guess
        self.settle()
        self.area = self.window.ip_page.cameras_view
        tile = self.area.tiles['cam3']
        with patch.object(tile, 'picture_shape', lambda: 4 / 3):
            self.area.check_shapes()
            self.settle()
            _x, _y, w, h = self.rects()['cam3']
            self.assertAlmostEqual(w / h, 4 / 3, delta=0.03)
            self.assertEqual(self.order(), ['cam1', 'cam2', 'cam3'])
            tile.setGeometry(10, 20, 400, 100)
            self.area._tile_edited('cam3')
        with patch.object(tile, 'picture_shape', lambda: 16 / 9):
            self.area.check_shapes()
            self.settle()
        self.assertEqual(self.rects()['cam3'], (10, 20, 400, 100))

    def test_a_camera_hidden_under_a_big_one_comes_up_from_the_camera_list(self):
        self.custom((('cam2', (0.6, 0.55, 0.3, 0.3)), ('cam1', (0.0, 0.0, 1.0, 1.0))))
        self.assertEqual(self.order(), ['cam2', 'cam1'])
        menu = self.window.ip_page.camera_editor.menu_for('cam2')
        actions = {a.text(): a for a in menu.actions()}
        self.assertTrue(actions['На передній план'].isEnabled())
        actions['На передній план'].trigger()
        self.settle()
        self.assertEqual(self.order(), ['cam1', 'cam2'])
        self.choose('main_side')
        self.assertFalse(any(a.isEnabled() for a in self.window.ip_page.camera_editor.menu_for('cam2').actions()))


if __name__ == '__main__':
    unittest.main()
