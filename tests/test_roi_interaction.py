import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QContextMenuEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from app import DEFAULT_SETTINGS, MainWindow, VideoCanvas
from tests import WatchdogTestCase

HINT = (
    'R або подвійний клік - режим редагування · '
    'ЛКМ+перетягування - додати · ПКМ - видалити · '
    'потім «Ігнорувати вибрані зони»'
)


def _frame():
    return np.full((180, 320, 3), 50, dtype=np.uint8)


class VideoCanvasInteractionTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.canvas = VideoCanvas()
        self.canvas.resize(640, 480)
        self.canvas.show()
        QApplication.processEvents()
        self.canvas.set_frame(_frame())
        QApplication.processEvents()

    def tearDown(self):
        self.canvas.close()
        QApplication.processEvents()
        super().tearDown()

    def _image_rect(self):
        return self.canvas._image_geometry()

    def _inside(self, fx=0.5, fy=0.5):
        rect = self._image_rect()
        return QPoint(
            rect.left() + int(rect.width() * fx),
            rect.top() + int(rect.height() * fy),
        )

    def _drag(self, start, end):
        QTest.mousePress(self.canvas, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.canvas, pos=end)
        QTest.mouseRelease(self.canvas, Qt.MouseButton.LeftButton, pos=end)
        QApplication.processEvents()

    def test_double_click_toggles_edit_mode_without_creating_rectangle(self):
        self.assertFalse(self.canvas.draw_mode)
        point = self._inside(0.4, 0.4)
        QTest.mouseDClick(self.canvas, Qt.MouseButton.LeftButton, pos=point)
        QApplication.processEvents()
        self.assertTrue(self.canvas.draw_mode)
        self.assertEqual(self.canvas.roi_state.working, [])

        QTest.mouseDClick(self.canvas, Qt.MouseButton.LeftButton, pos=point)
        QApplication.processEvents()
        self.assertFalse(self.canvas.draw_mode)
        self.assertEqual(self.canvas.roi_state.working, [])

    def test_short_drag_does_not_create_rectangle(self):
        self.canvas.set_draw_mode(True)
        point = self._inside(0.5, 0.5)
        self._drag(point, point + QPoint(3, 3))
        self.assertEqual(self.canvas.roi_state.working, [])

    def test_drag_creates_normalized_rectangle_and_clamps_coordinates(self):
        self.canvas.set_draw_mode(True)
        rect = self._image_rect()
        start = QPoint(rect.left() + 20, rect.top() + 20)
        end = QPoint(rect.left() + 120, rect.top() + 90)
        expected = (
            self.canvas._canvas_to_source(start.x(), start.y()),
            self.canvas._canvas_to_source(end.x(), end.y()),
        )
        expected_rect = (
            min(expected[0][0], expected[1][0]),
            min(expected[0][1], expected[1][1]),
            max(expected[0][0], expected[1][0]),
            max(expected[0][1], expected[1][1]),
        )

        self._drag(start, end)
        self.assertEqual(self.canvas.roi_state.working, [expected_rect])
        self.assertTrue(self.canvas.roi_state.dirty)
        self.assertEqual(
            self.canvas._canvas_to_source(rect.left() - 100, rect.top() - 100),
            (0.0, 0.0),
        )
        self.assertEqual(
            self.canvas._canvas_to_source(rect.right() + 100, rect.bottom() + 100),
            (1.0, 1.0),
        )

    def test_drag_starting_in_letterbox_is_ignored(self):
        self.canvas.set_draw_mode(True)
        rect = self._image_rect()
        if rect.top() < 2:
            self.skipTest('canvas has no letterbox area')
        start = QPoint(rect.left() + 20, rect.top() // 2)
        self._drag(start, start + QPoint(80, 60))
        self.assertEqual(self.canvas.roi_state.working, [])

    def test_right_click_removes_topmost_rectangle_in_edit_mode(self):
        self.canvas.set_draw_mode(True)
        first = self.canvas.roi_state.add((0.1, 0.1, 0.5, 0.5))
        second = self.canvas.roi_state.add((0.2, 0.2, 0.6, 0.6))
        self._drag(self._inside(0.8, 0.8), self._inside(0.9, 0.9))
        third = self.canvas.roi_state.working[-1]

        point = self._inside(0.3, 0.3)
        QTest.mouseClick(self.canvas, Qt.MouseButton.RightButton, pos=point)
        QApplication.processEvents()
        self.assertEqual(self.canvas.roi_state.working, [first, third])
        self.assertEqual(self.canvas.roi_state.remove_at((0.3, 0.3)), first)
        self.assertNotIn(second, self.canvas.roi_state.working)

    def test_mouse_events_outside_edit_mode_are_inert(self):
        self.canvas.roi_state.add((0.1, 0.1, 0.6, 0.6))
        before = list(self.canvas.roi_state.working)
        point = self._inside(0.3, 0.3)
        self._drag(point, point + QPoint(80, 60))
        QTest.mouseClick(self.canvas, Qt.MouseButton.RightButton, pos=point)
        QApplication.processEvents()
        self.assertEqual(self.canvas.roi_state.working, before)
        self.assertFalse(self.canvas._drawing)

        event = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, point, point
        )
        self.canvas.contextMenuEvent(event)
        self.assertFalse(event.isAccepted())

        self.canvas.set_draw_mode(True)
        accepted = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, point, point
        )
        self.canvas.contextMenuEvent(accepted)
        self.assertTrue(accepted.isAccepted())

    def test_edit_mode_uses_crosshair_cursor(self):
        self.canvas.set_draw_mode(True)
        self.assertEqual(self.canvas.cursor().shape(), Qt.CursorShape.CrossCursor)
        self.canvas.set_draw_mode(False)
        self.assertEqual(self.canvas.cursor().shape(), Qt.CursorShape.ArrowCursor)

    def test_overlay_is_canvas_only_and_does_not_mutate_frame(self):
        frame = _frame()
        self.canvas.set_frame(frame, overlay_boxes=[(10, 10, 50, 50)])
        before = frame.tobytes()

        self.canvas.show_regions = True
        self.canvas.repaint()
        self.canvas.show_regions = False
        self.canvas.repaint()

        self.assertEqual(frame.tobytes(), before)
        self.assertIs(self.canvas._frame_reference, frame)

    def test_applied_and_pending_zones_use_red_and_yellow_overlay(self):
        applied = (0.1, 0.1, 0.4, 0.4)
        pending = (0.6, 0.1, 0.9, 0.4)
        self.canvas.roi_state.add(applied)
        self.canvas.roi_state.apply()
        self.canvas.roi_state.add(pending)
        self.canvas.show_regions = True
        QApplication.processEvents()

        image = QImage(self.canvas.size(), QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.black)
        self.canvas.render(image)

        applied_color = image.pixelColor(self.canvas._rect_to_canvas(applied).center())
        pending_color = image.pixelColor(self.canvas._rect_to_canvas(pending).center())
        self.assertGreater(applied_color.red(), applied_color.green())
        self.assertGreater(applied_color.red(), applied_color.blue())
        self.assertGreater(pending_color.red(), pending_color.blue())
        self.assertGreater(pending_color.green(), pending_color.blue())
        self.assertGreater(pending_color.green(), applied_color.green())

    def test_hovered_rectangle_is_highlighted_in_edit_mode(self):
        self.canvas.roi_state.add((0.2, 0.2, 0.8, 0.8))
        self.canvas.set_draw_mode(True)
        target = self.canvas._rect_to_canvas((0.2, 0.2, 0.8, 0.8))
        QTest.mouseMove(self.canvas, pos=target.center())
        QApplication.processEvents()
        self.assertEqual(
            self.canvas.roi_state.index_at(self.canvas._hover_position), 0
        )

        image = QImage(self.canvas.size(), QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.black)
        self.canvas.render(image)
        self.assertFalse(image.isNull())


class MainWindowRoiControlTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.settings_directory = tempfile.TemporaryDirectory()
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            self.settings_directory.name,
        )
        self.window = MainWindow(None, None)
        self.window.show()
        self.window.activateWindow()
        QApplication.processEvents()

    def tearDown(self):
        if self.window.worker is not None:
            self.window.worker = None
        self.window.close()
        self.window.refresh_timer.stop()
        QApplication.processEvents()
        self.settings_directory.cleanup()
        super().tearDown()

    def test_hint_and_tooltips_are_present(self):
        self.assertEqual(self.window.roi_hint.text(), HINT)
        self.assertIn('Застосувати', self.window.apply_roi_button.toolTip())
        self.assertIn('ігнорування', self.window.ignore_mask_button.toolTip().lower())
        self.assertIn('прибрати', self.window.clear_masks_button.toolTip().lower())

    def test_r_shortcut_toggles_edit_mode_but_ignores_text_inputs(self):
        self.assertEqual(
            self.window.roi_shortcut.context(),
            Qt.ShortcutContext.WindowShortcut,
        )
        field = self.window.output_path
        self.assertIsInstance(field, QLineEdit)
        field.setFocus()
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), field)

        self.window.roi_shortcut.activated.emit()
        QApplication.processEvents()
        self.assertFalse(self.window.canvas.draw_mode)

        field.clearFocus()
        self.window.setFocus()
        QApplication.processEvents()
        self.window.roi_shortcut.activated.emit()
        QApplication.processEvents()
        self.assertTrue(self.window.canvas.draw_mode)

    def test_status_and_apply_button_follow_state(self):
        label = self.window.roi_status_label
        button = self.window.apply_roi_button
        self.assertEqual(label.text(), 'ROI: активних зон 0')
        self.assertFalse(button.isEnabled())
        self.assertEqual(button.text(), 'Ігнорувати вибрані зони')

        self.window.canvas.set_draw_mode(True)
        self.window._refresh_roi_controls()
        self.assertEqual(label.text(), 'ROI: редагування увімкнено')

        rect = (0.1, 0.2, 0.3, 0.4)
        self.window.canvas.roi_state.add(rect)
        self.window._on_roi_changed()
        self.assertEqual(label.text(), 'ROI: редагування увімкнено')
        self.assertTrue(button.isEnabled())
        self.assertIn('•', button.text())
        self.assertTrue(button.styleSheet())

        self.window.canvas.set_draw_mode(False)
        self.window._refresh_roi_controls()
        self.assertEqual(label.text(), 'ROI: є незастосовані зміни')

        self.window._apply_roi_zones()
        self.assertEqual(label.text(), 'ROI: активних зон 1')
        self.assertFalse(button.isEnabled())
        self.assertNotIn('•', button.text())
        self.assertFalse(self.window.canvas.draw_mode)
        self.assertFalse(self.window.canvas.roi_state.dirty)

    def test_apply_commits_only_then_publishes_zones(self):
        worker = Mock()
        self.window.worker = worker
        rect = self.window.canvas.roi_state.add((0.2, 0.1, 0.5, 0.4))
        worker.set_roi_zones.assert_not_called()
        self.assertEqual(self.window.canvas.roi_state.committed, [])

        self.window._apply_roi_zones()
        worker.set_roi_zones.assert_called_once_with([rect])
        self.assertEqual(self.window.canvas.roi_state.committed, [rect])

    def test_reentering_edit_mode_requires_another_apply(self):
        worker = Mock()
        self.window.worker = worker
        self.window.canvas.roi_state.add((0.2, 0.1, 0.5, 0.4))
        self.window._apply_roi_zones()
        worker.set_roi_zones.assert_called_once()

        self.window._toggle_roi_edit_mode()
        self.window.canvas.roi_state.add((0.6, 0.6, 0.8, 0.8))
        self.assertTrue(self.window.canvas.roi_state.dirty)
        self.assertEqual(worker.set_roi_zones.call_count, 1)
        self.window._apply_roi_zones()
        self.assertEqual(worker.set_roi_zones.call_count, 2)

    def test_show_hide_masks_is_overlay_only(self):
        self.window.canvas.roi_state.add((0.2, 0.2, 0.5, 0.5))
        self.window._apply_roi_zones()
        committed = list(self.window.canvas.roi_state.committed)
        frame = _frame()
        self.window.canvas.set_frame(frame)
        before = frame.tobytes()

        initially_visible = self.window.canvas.show_regions
        self.window._toggle_show_masks()
        self.assertNotEqual(self.window.canvas.show_regions, initially_visible)
        self.window._toggle_show_masks()
        self.assertEqual(self.window.canvas.show_regions, initially_visible)
        self.assertEqual(self.window.canvas.roi_state.committed, committed)
        self.assertEqual(frame.tobytes(), before)
        self.assertEqual(self.window.roi_status_label.text(), 'ROI: активних зон 1')

    def test_clear_masks_wipes_and_publishes_immediately(self):
        worker = Mock()
        self.window.worker = worker
        self.window.canvas.roi_state.add((0.2, 0.2, 0.5, 0.5))
        self.window._apply_roi_zones()
        worker.set_roi_zones.reset_mock()

        self.window.canvas.set_draw_mode(True)
        self.window.canvas.roi_state.add((0.6, 0.6, 0.8, 0.8))
        self.window._clear_ignore_masks()

        self.assertEqual(self.window.canvas.roi_state.working, [])
        self.assertEqual(self.window.canvas.roi_state.committed, [])
        self.assertFalse(self.window.canvas.roi_state.dirty)
        worker.set_roi_zones.assert_called_once_with([])
        # Clear leaves edit mode unchanged; the exact edit status wins.
        self.assertEqual(
            self.window.roi_status_label.text(),
            'ROI: редагування увімкнено',
        )


if __name__ == '__main__':
    unittest.main()
