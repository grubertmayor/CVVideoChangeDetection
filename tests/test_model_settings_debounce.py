"""restarts_model settings are debounced in the UI: one model reset per burst."""

import tempfile
import unittest
from unittest.mock import patch

from tests import WatchdogTestCase

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app import MODEL_APPLY_DELAY_MS, MODEL_PENDING_STATUS, MainWindow
from frame_processor import MOG2FrameProcessor, SubsenseFrameProcessor


class ProcessorWorker:
    """Stands in for CaptureWorker: settings go straight into a real processor."""

    def __init__(self, settings, algorithm='mog2'):
        cls = {'mog2': MOG2FrameProcessor, 'subsense': SubsenseFrameProcessor}[algorithm]
        self.algorithm = algorithm
        self.processor = cls(dict(settings))
        self.processor.start_detection()
        self.resets = 0
        self.updates = 0
        self.stopped = False
        reset = self.processor._reset_model

        def counting_reset():
            self.resets += 1
            reset()

        self.processor._reset_model = counting_reset

    def isRunning(self):
        return not self.stopped

    def update_settings(self, settings):
        self.updates += 1
        self.processor.update_settings(dict(settings))

    def request(self, command):
        if command == 'stop':
            self.stopped = True

    def wait(self, _timeout=None):
        return True

    def take_latest_frame(self):
        return None  # no frames: the display refresh has nothing to show


class DebounceTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        cls.settings_directory = tempfile.TemporaryDirectory()
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            cls.settings_directory.name,
        )

    @classmethod
    def tearDownClass(cls):
        cls.settings_directory.cleanup()

    def setUp(self):
        super().setUp()
        self._patchers = [
            patch('app.QMessageBox.' + name)
            for name in ('critical', 'warning', 'information', 'question')
        ]
        for patcher in self._patchers:
            patcher.start()
        self.window = MainWindow(None, None)
        self.window._reset_parameters()

    def tearDown(self):
        self.window.worker = None
        self.window.refresh_timer.stop()
        self.window.close()
        QApplication.processEvents()
        for patcher in self._patchers:
            patcher.stop()
        super().tearDown()

    def attach(self, algorithm='mog2'):
        worker = ProcessorWorker(self.window._settings_snapshot(), algorithm)
        self.window._attach_worker_settings(self.window._settings_snapshot())
        self.window.worker = worker
        return worker

    def settle(self):
        QTest.qWait(MODEL_APPLY_DELAY_MS + 200)

    def test_reset_to_optimal_applies_the_selected_preset_with_one_model_reset(self):
        import json
        from pathlib import Path

        import app
        from params import PARAM_SPECS

        with tempfile.TemporaryDirectory() as folder:
            values = {'subsense_samples_for_moving_avgs': 60, 'morph_open_size': 7, 'tracker_max_age': 10}
            (Path(folder) / 'subsense_day.json').write_text(json.dumps(dict(
                {'meta': {'algorithm': 'subsense', 'preset': 'day'}}, **values)), encoding='utf-8')
            with patch.object(app, 'PRESETS_DIR', Path(folder)):
                combo = self.window.preset_combo
                self.assertEqual([combo.itemData(i) for i in range(combo.count())],
                                 ['subsense_day', 'subsense_night'])        # only the chosen algorithm's (S13 U8)
                self.assertTrue(combo.toolTip() and self.window.reset_optimal_button.toolTip())
                self.assertEqual(self.window.reset_optimal_button.text(), 'Скинути до оптимальних')
                worker = self.attach('subsense')
                combo.setCurrentIndex(0)
                self.window.reset_optimal_button.click()
                self.settle()
        self.assertEqual(worker.resets, 1)
        for key, value in values.items():
            self.assertEqual(self.window.settings_values[key], value)
            self.assertEqual(worker.processor.settings[key], value)
        self.assertEqual(self.window.algorithm_combo.currentData(), 'subsense')
        self.assertIn('tracker_identity_reuse_frames', PARAM_SPECS)

    def test_typing_a_value_resets_once_after_enter(self):
        self.window.mog2_history.setValue(120)
        worker = self.attach()
        field = self.window.mog2_history
        field.setFocus()
        field.selectAll()
        QTest.keyClicks(field, '500')
        QTest.qWait(MODEL_APPLY_DELAY_MS + 200)
        self.assertEqual(worker.resets, 0)  # nothing until Enter
        QTest.keyClick(field, Qt.Key.Key_Return)
        self.settle()
        self.assertEqual(worker.resets, 1)
        self.assertEqual(worker.processor.settings['mog2_history'], 500)

    def test_restart_key_spin_boxes_apply_typing_only_on_commit(self):
        from PySide6.QtWidgets import QAbstractSpinBox

        from params import PARAM_SPECS

        keys = [key for key, spec in PARAM_SPECS.items() if spec.apply_mode == 'restarts_model']
        checked = 0
        for key in keys:
            field = self.window._param_controls.get(key) or getattr(self.window, key, None)
            if isinstance(field, QAbstractSpinBox):
                checked += 1
                with self.subTest(key=key):
                    self.assertFalse(field.keyboardTracking())
        self.assertGreater(checked, 10)

    def test_five_arrow_clicks_reset_once(self):
        worker = self.attach()
        field = self.window.mog2_history
        start = field.value()
        for _ in range(5):
            QTest.keyClick(field, Qt.Key.Key_Up)
            QTest.qWait(50)
        self.assertEqual(worker.resets, 0)
        self.settle()
        self.assertEqual(worker.resets, 1)
        self.assertEqual(worker.processor.settings['mog2_history'], start + 5)

    def test_two_restart_keys_in_the_window_reset_once(self):
        worker = self.attach()
        self.window.mog2_history.setValue(self.window.mog2_history.value() + 10)
        QTest.qWait(200)
        self.window.mog2_mixtures.setValue(self.window.mog2_mixtures.value() - 1)
        self.settle()
        self.assertEqual(worker.resets, 1)
        self.assertEqual(
            worker.processor.settings['mog2_mixtures'],
            self.window.mog2_mixtures.value(),
        )

    def test_single_change_applies_within_600_ms_and_status_shows_pending(self):
        worker = self.attach()
        chip = self.window.status_chip.text()
        self.window.mog2_history.setValue(321)
        self.assertEqual(self.window.event_label.text(), MODEL_PENDING_STATUS)
        self.assertEqual(self.window.status_chip.text(), chip)
        self.assertNotEqual(worker.processor.settings['mog2_history'], 321)
        QTest.qWait(600)
        self.assertEqual(worker.resets, 1)
        self.assertEqual(worker.processor.settings['mog2_history'], 321)
        self.assertNotEqual(self.window.event_label.text(), MODEL_PENDING_STATUS)

    def test_live_key_applies_at_once_without_reset_even_while_pending(self):
        worker = self.attach()
        self.window.mog2_history.setValue(333)
        min_area = self.window._param_controls['min_area_px']
        min_area.setValue(min_area.value() + 7)
        self.assertEqual(worker.processor.settings['min_area_px'], min_area.value())
        self.assertNotEqual(worker.processor.settings['mog2_history'], 333)
        self.assertEqual(worker.resets, 0)
        self.settle()
        self.assertEqual(worker.resets, 1)

    def test_live_key_alone_never_resets(self):
        worker = self.attach()
        min_area = self.window._param_controls['min_area_px']
        min_area.setValue(min_area.value() + 7)
        self.assertEqual(worker.processor.settings['min_area_px'], min_area.value())
        self.settle()
        self.assertEqual(worker.resets, 0)

    def test_subsense_xml_key_follows_the_same_rule(self):
        worker = self.attach('subsense')
        field = self.window._param_controls['subsense_bg_samples']
        start = field.value()
        for _ in range(3):
            QTest.keyClick(field, Qt.Key.Key_Up)
            QTest.qWait(50)
        self.assertEqual(worker.resets, 0)
        self.settle()
        self.assertEqual(worker.resets, 1)
        self.assertEqual(worker.processor.settings['subsense_bg_samples'], start + 3)

    def test_enable_detection_sends_pending_changes_first(self):
        worker = self.attach()
        worker.commands = []
        worker.request = lambda command: worker.commands.append(
            (command, worker.processor.settings['mog2_history'])
        )
        self.window.worker_source_type = 'rtsp'
        self.window.selected_algorithm = 'mog2'
        self.window.mog2_history.setValue(640)
        self.window._start_detection()
        self.assertEqual(worker.commands, [('start_detection', 640)])
        self.assertFalse(self.window._model_apply_timer.isActive())

    def test_pending_status_gives_way_to_the_source_status(self):
        self.attach()
        self.window._set_status('Сигнал камери втрачено · повторна спроба')
        self.window.mog2_history.setValue(222)
        self.assertEqual(self.window.event_label.text(), MODEL_PENDING_STATUS)
        self.settle()
        self.assertEqual(
            self.window.event_label.text(), 'Сигнал камери втрачено · повторна спроба'
        )

    def test_stop_discards_pending_change_but_keeps_it_saved(self):
        worker = self.attach()
        before = worker.processor.settings['mog2_history']
        self.window.mog2_history.setValue(before + 50)
        self.window._stop_source()
        self.settle()
        self.assertEqual(worker.resets, 0)
        self.assertEqual(worker.processor.settings['mog2_history'], before)
        self.assertEqual(self.window.settings_values['mog2_history'], before + 50)
        self.assertEqual(
            int(self.window.settings_store.value('mog2_history')), before + 50
        )

    def test_close_discards_pending_change_but_keeps_it_saved(self):
        worker = self.attach()
        before = worker.processor.settings['mog2_history']
        self.window.mog2_history.setValue(before + 60)
        self.window.close()
        self.settle()
        self.assertEqual(worker.resets, 0)
        self.assertEqual(
            int(self.window.settings_store.value('mog2_history')), before + 60
        )


if __name__ == '__main__':
    unittest.main()
