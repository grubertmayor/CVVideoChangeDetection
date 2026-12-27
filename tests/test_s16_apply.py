"""S16 B5: what is changed in the Детектор tab works only after «Застосувати зміни»."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QAbstractSpinBox, QCheckBox, QComboBox, QScrollArea

import app
from app import DEFAULT_SETTINGS, PARAM_SPECS
from tests import WatchdogTestCase
from tests import test_s13_camera_windows as windows
from ui import waiting_changes
from ui.main_window import TAB_CONTROL, TAB_DETECTOR


REAL_ASK = waiting_changes.ask               # the tests replace it: a box would wait for a person


class Worker(windows.FakeWorker):
    """Keeps what the window sends: every push of settings and every change of the algorithm."""

    def __init__(self, *args):
        super().__init__(*args)
        self.settings, self.sent = dict(args[3]), []

    def update_settings(self, settings, *_args):
        self.settings = dict(settings)
        self.sent.append('settings')

    def set_algorithm(self, algorithm, settings=None):
        self.algorithm = algorithm
        self.settings = dict(settings or self.settings)
        self.sent.append(algorithm)


class ApplyCase(windows.WindowCase):
    def setUp(self):
        super().setUp()
        folder = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))      # what a test saves is not the next one's
        self.enterContext(patch.dict('os.environ', FRAMEGUARD_SETTINGS_FILE=str(Path(folder) / 'settings.ini')))
        self.enterContext(patch.object(app, 'CaptureWorker', Worker))
        self.ask = self.enterContext(patch.object(waiting_changes, 'ask', return_value=waiting_changes.DROP))

    def open(self, profile='s13'):
        window = super().open(profile)
        self.bar = window.detector_apply
        return window

    def pick(self, combo, value):
        combo.setCurrentIndex(combo.findData(value))
        combo.activated.emit(combo.currentIndex())

    def change_all_kinds(self):
        """Camera, algorithm, processing size and one parameter."""
        window = self.window
        self.pick(window.detector_camera_choice.combo, 'rear')
        self.pick(window.algorithm_combo, 'gsoc')
        self.pick(window.processing_mode_combo, 640)
        window.min_area_px.setValue(111)

    def in_force(self):
        window = self.window
        stored = window.settings_store
        return (window._detector_camera().name, window.selected_algorithm, window.settings_values['processing_max_dimension'],
                window.settings_values['min_area_px'], str(stored.value('algorithm', 'subsense')),
                int(stored.value('min_area_px', DEFAULT_SETTINGS['min_area_px'])))


OLD = ('front', 'subsense', DEFAULT_SETTINGS['processing_max_dimension'], DEFAULT_SETTINGS['min_area_px'], 'subsense',
       DEFAULT_SETTINGS['min_area_px'])
NEW = ('rear', 'gsoc', 640, 111, 'gsoc', 111)


class WaitingTests(ApplyCase):
    def test_everything_waits_and_one_click_applies_it_together(self):
        window = self.open()
        window._connect_cameras()
        first = window.worker
        self.assertEqual((self.bar.apply.isEnabled(), self.bar.cancel.isEnabled(), self.bar.count.text()), (False, False, ''))
        self.change_all_kinds()
        self.assertEqual((self.in_force(), first.sent, window.worker), (OLD, [], first))
        self.assertEqual(self.bar.count.text(), 'Не застосовано: 4')
        self.assertTrue(self.bar.apply.isEnabled() and self.bar.cancel.isEnabled())
        self.assertFalse(window._model_apply_timer.isActive())
        window.ip_page.tabs.setCurrentIndex(TAB_CONTROL)
        window.ip_page.tabs.setCurrentIndex(TAB_DETECTOR)
        self.assertEqual((self.bar.count.text(), window.min_area_px.value()), ('Не застосовано: 4', 111))
        self.bar.apply.click()
        self.settle()
        self.assertEqual(self.in_force(), NEW)
        self.assertEqual((window.worker.algorithm, window.worker.settings['min_area_px'], window.worker.sent), ('gsoc', 111, []))
        self.assertEqual(first.sent, [])                                    # its model is not built anew for nothing
        self.assertEqual((self.bar.count.text(), self.bar.apply.isEnabled()), ('', False))

    def test_on_the_same_camera_the_worker_hears_it_once(self):
        window = self.open()
        window._connect_cameras()
        self.pick(window.algorithm_combo, 'gsoc')
        window.gsoc_samples.setValue(window.gsoc_samples.value() + 1)
        window.min_area_px.setValue(111)
        self.bar.apply.click()
        self.assertEqual(window.worker.sent, ['gsoc'])
        self.assertEqual(window.worker.settings['gsoc_samples'], DEFAULT_SETTINGS['gsoc_samples'] + 1)
        window.min_area_px.setValue(112)
        window.warmup_frames.setValue(window.warmup_frames.value() + 1)
        self.bar.apply.click()
        self.assertEqual(window.worker.sent, ['gsoc', 'settings'])

    def test_the_marks_and_the_way_back(self):
        window = self.open()
        self.change_all_kinds()
        labels = {key: window._waiting_label(key) for key in ('detector_camera', 'algorithm', 'processing_max_dimension',
                                                             'min_area_px')}
        for key, label in labels.items():
            self.assertTrue(label.text().startswith('● '), key)
        window.min_area_px.setValue(DEFAULT_SETTINGS['min_area_px'])         # by hand back to the value in force
        self.assertEqual(self.bar.count.text(), 'Не застосовано: 3')
        self.assertFalse(labels['min_area_px'].text().startswith('● '))
        self.bar.cancel.click()
        self.assertEqual((self.in_force(), self.bar.count.text()), (OLD, ''))
        self.assertEqual((window.algorithm_combo.currentData(), window.processing_mode_combo.currentData(),
                          window.detector_camera_choice.combo.currentData()), ('subsense', OLD[2], 'front'))
        for key, label in labels.items():
            self.assertFalse(label.text().startswith('● '), key)

    def test_every_field_of_the_tab_waits(self):
        window = self.open()
        before = dict(window.settings_values)
        changed = 0
        for key, field in window._param_controls.items():
            if isinstance(field, QAbstractSpinBox):
                field.setValue(field.minimum() if field.value() != field.minimum() else field.maximum())
            elif isinstance(field, QCheckBox):
                field.toggle()
            elif isinstance(field, QComboBox):
                field.setCurrentIndex((field.currentIndex() + 1) % field.count())
            changed += 1
            self.assertEqual(window.settings_values, before, key)
        self.assertEqual(changed, len([s for s in PARAM_SPECS.values() if s.ui]))
        self.assertGreater(len(window.waiting), changed * 0.9)               # the three variances move each other
        self.bar.apply.click()
        for key, field in window._param_controls.items():
            value = field.currentData() if isinstance(field, QComboBox) else field.isChecked() if isinstance(
                field, QCheckBox) else field.value()
            self.assertEqual(window.settings_values[key], value, key)

    def test_the_rows_follow_the_algorithm_that_waits(self):
        window = self.open()
        self.pick(window.algorithm_combo, 'gsoc')
        self.assertFalse(window._param_labels['gsoc_hits_threshold'].parentWidget().parentWidget().isHidden())
        self.assertEqual([window.preset_combo.itemData(i) for i in range(window.preset_combo.count())],
                         ['gsoc_day', 'gsoc_night'])
        window._connect_cameras()
        self.assertTrue(window.gsoc_hits_threshold.isEnabled())
        self.bar.cancel.click()
        self.assertEqual(window.preset_combo.itemData(0), 'subsense_day')

    def test_the_buttons_are_always_on_the_screen(self):
        window = self.open()
        window.ip_page.tabs.setCurrentIndex(TAB_DETECTOR)
        parent = self.bar.parentWidget()
        while parent is not None:
            self.assertNotIsInstance(parent, QScrollArea)
            parent = parent.parentWidget()
        self.assertTrue(self.bar.apply.isVisibleTo(window) and self.bar.cancel.isVisibleTo(window))
        self.assertTrue(self.bar.apply.toolTip() and self.bar.cancel.toolTip())

    def test_detection_starts_with_the_values_in_force_and_says_so(self):
        window = self.open()
        window._connect_cameras()
        window.min_area_px.setValue(111)
        self.assertNotIn('попередніми', self.bar.note.text())
        window._start_detection()
        self.assertEqual((window.worker.settings['min_area_px'], window.worker.commands[-1]), (OLD[3], 'start_detection'))
        self.assertIn('попередніми значеннями', self.bar.note.text())
        self.bar.apply.click()
        self.assertEqual((window.worker.settings['min_area_px'], self.bar.note.text()), (111, ''))

    def test_presets_resets_and_files_wait_too(self):
        window = self.open()
        with tempfile.TemporaryDirectory() as folder, patch.object(app, 'PRESETS_DIR', Path(folder)):
            (Path(folder) / 'subsense_day.json').write_text(json.dumps(
                {'meta': {'algorithm': 'subsense'}, 'min_area_px': 95, 'tracker_max_age': 11}), encoding='utf-8')
            window.reset_optimal_button.click()
            self.assertEqual((self.in_force(), self.bar.count.text(), window.min_area_px.value()), (OLD, 'Не застосовано: 2', 95))
            self.bar.apply.click()
            self.assertEqual((window.settings_values['min_area_px'], window.settings_values['tracker_max_age']), (95, 11))
            window._reset_section(PARAM_SPECS['min_area_px'].section)
            self.assertEqual((window.settings_values['min_area_px'], window.min_area_px.value()), (95, OLD[3]))
            self.bar.cancel.click()
            window.reset_parameters_button.click()
            self.assertEqual((window.settings_values['min_area_px'], self.bar.count.text()), (95, 'Не застосовано: 2'))
            self.bar.cancel.click()
            path = Path(folder) / 'mine.json'
            path.write_text(json.dumps(dict(DEFAULT_SETTINGS, algorithm='gsoc', min_area_px=111)), encoding='utf-8')
            with patch.object(app.QFileDialog, 'getOpenFileName', return_value=(str(path), '')):
                window.load_parameters_button.click()
            self.assertEqual((window.selected_algorithm, window.settings_values['min_area_px']), ('subsense', 95))
            self.bar.apply.click()
            self.assertEqual((window.selected_algorithm, window.settings_values['min_area_px']), ('gsoc', 111))


class ElsewhereTests(ApplyCase):
    def test_a_change_made_elsewhere_works_at_once_and_leaves_the_waiting_ones(self):
        window = self.open()
        window._connect_cameras()
        window.min_area_px.setValue(111)
        self.pick(window.detector_camera_choice.combo, 'side')
        window._camera_menu_main('rear')
        self.assertEqual((window.cameras.setup.main().name, self.bar.count.text()), ('rear', 'Не застосовано: 2'))
        self.assertEqual(window.detector_camera_choice.combo.currentData(), 'side')
        window._detector_camera_chosen('rear')
        self.settle()
        self.assertEqual((window._detector_camera().name, self.bar.count.text()), ('rear', 'Не застосовано: 2'))
        catalog = window.action_bindings.catalog
        catalog.run('detector.mute', 'Екран')
        self.assertTrue(window.settings_values['alarm_muted'] and window.alarm_muted.isChecked())
        with tempfile.TemporaryDirectory() as folder, patch.object(app, 'PRESETS_DIR', Path(folder)):
            (Path(folder) / 'subsense_night.json').write_text(json.dumps(
                {'meta': {'algorithm': 'subsense'}, 'min_area_px': 95, 'tracker_max_age': 11}), encoding='utf-8')
            self.assertTrue(catalog.run('detector.preset_night', 'Екран')[0])
        self.assertEqual((window.settings_values['min_area_px'], window.worker.settings['tracker_max_age']), (95, 11))
        self.assertEqual((window.min_area_px.value(), self.bar.count.text()), (111, 'Не застосовано: 2'))

    def test_a_newer_video_value_is_not_overwritten_by_a_waiting_file(self):
        window = self.open()
        window._connect_cameras()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'mine.json'
            path.write_text(json.dumps(dict(DEFAULT_SETTINGS, capture_backend='gstreamer', rtsp_open_timeout_s=21.0,
                                            min_area_px=111)), encoding='utf-8')
            with patch.object(app.QFileDialog, 'getOpenFileName', return_value=(str(path), '')):
                window.load_parameters_button.click()
        self.assertEqual(window.waiting.shown('capture_backend'), 'gstreamer')
        window._setting_changed('capture_backend', 'ffmpeg')
        self.assertNotIn('capture_backend', window.waiting)
        window._apply_video_options()                                      # it gives every video value of its page
        self.settle()
        self.bar.apply.click()
        self.settle()
        self.assertEqual((window.settings_values['capture_backend'], window.settings_values['min_area_px']), ('ffmpeg', 111))
        self.assertNotEqual(window.settings_values['rtsp_open_timeout_s'], 21.0)

    def test_the_preset_of_the_radio_button_while_another_algorithm_waits(self):
        window = self.open()
        self.pick(window.algorithm_combo, 'gsoc')
        self.assertTrue(window.action_bindings.catalog.run('detector.preset_night', 'Екран')[0])
        self.assertEqual((window.selected_algorithm, window.algorithm_combo.currentData()), ('subsense', 'gsoc'))

    def test_a_camera_that_is_gone_does_not_wait(self):
        window = self.open()
        self.pick(window.detector_camera_choice.combo, 'rear')
        window._camera_list_saved([windows.FRONT, windows.SIDE])
        self.assertEqual((self.bar.count.text(), window.detector_camera_choice.combo.currentData()), ('', 'front'))

    def test_the_classic_window_applies_at_once(self):
        window = self.open()
        window._show_selection_page()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('camera'))
        window.choose_setup_button.click()
        window.min_area_px.setValue(111)
        self.pick(window.algorithm_combo, 'gsoc')
        self.assertEqual((window.settings_values['min_area_px'], window.selected_algorithm, len(window.waiting)), (111, 'gsoc', 0))


class SlowWorker(Worker):
    """A capture that goes on until end()."""

    def request(self, command):
        if command == 'stop':
            self.commands.append(command)
        else:
            super().request(command)

    def end(self):
        super().request('stop')


class SlowMoveTests(ApplyCase):
    """The camera chosen in the tab may need seconds to become free: what waits with it is not lost."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(app, 'CaptureWorker', SlowWorker))

    def end_all(self):
        window = self.window
        workers = [window.worker, *window._retired_workers, *(e.worker for e in window.cameras.extras.values())]
        for worker in workers:
            if worker is not None and worker.isRunning():
                worker.end()
        self.settle()

    def test_the_choice_taken_back_gives_the_old_camera_the_new_values(self):
        window = self.open()
        window._connect_cameras()
        front = window.worker
        self.pick(window.detector_camera_choice.combo, 'rear')
        window.min_area_px.setValue(111)
        self.bar.apply.click()
        self.assertEqual((window.worker, front.sent), (front, []))           # it is about to be left
        self.pick(window.detector_camera_choice.combo, 'front')
        self.bar.apply.click()
        self.assertEqual((window.worker, front.settings['min_area_px']), (front, 111))
        self.end_all()
        self.end_all()                                                       # the tile that came back


class QuestionTests(ApplyCase):
    def test_closing_the_program_asks(self):
        window = self.open()
        self.change_all_kinds()
        self.ask.return_value = waiting_changes.CANCEL
        self.assertFalse(window.close())
        self.assertEqual((self.in_force(), self.bar.count.text()), (OLD, 'Не застосовано: 4'))
        self.ask.return_value = waiting_changes.APPLY
        self.assertTrue(window.close())
        self.assertEqual(self.in_force(), NEW)
        self.assertEqual(self.store.get('s13').detector_camera, 'rear')

    def test_not_applied_is_not_saved(self):
        window = self.open()
        self.change_all_kinds()
        self.assertTrue(window.close())
        self.assertEqual(self.in_force(), OLD)
        self.assertEqual(self.ask.call_count, 1)

    def test_another_profile_asks(self):
        self.save(self.store.get('s13').camera_setup, profile='other')
        self.addCleanup(lambda: 'other' in self.store.names() and self.store.remove('other'))
        window = self.open()
        window.min_area_px.setValue(111)
        window._ip_profile_chosen('s13')
        self.ask.assert_not_called()
        self.ask.return_value = waiting_changes.CANCEL
        window._ip_profile_chosen('other')
        self.assertEqual((window.ip_profile, self.bar.count.text()), ('s13', 'Не застосовано: 1'))
        self.ask.return_value = waiting_changes.APPLY
        window._ip_profile_chosen('other')
        self.assertEqual((window.ip_profile, window.settings_values['min_area_px'], self.bar.count.text()), ('other', 111, ''))

    def test_the_start_page_asks(self):
        window = self.open()
        window.min_area_px.setValue(111)
        self.ask.return_value = waiting_changes.CANCEL
        window._show_selection_page()
        self.assertIs(window.page_stack.currentWidget(), window.ip_page)
        self.ask.return_value = waiting_changes.DROP
        window._show_selection_page()
        self.assertIs(window.page_stack.currentWidget(), window.selection_page)
        self.assertEqual((window.settings_values['min_area_px'], window.min_area_px.value()), (OLD[3], OLD[3]))

    def test_a_deleted_profile_leaves_no_way_back(self):
        window = self.open()
        window.min_area_px.setValue(111)
        self.pick(window.detector_camera_choice.combo, 'rear')
        self.store.remove('s13')
        self.ask.return_value = waiting_changes.APPLY
        window.robot_pages.profiles_changed()
        self.assertEqual(self.ask.call_args.kwargs, {'cancel': False})
        self.assertEqual((window.ip_profile, window.settings_values['min_area_px'], self.bar.count.text()), ('', 111, ''))

    def test_the_question_has_the_three_ukrainian_answers(self):
        window = self.open()
        seen = []

        def answer(box):
            seen.append([button.text() for button in box.buttons()])
            next(b for b in box.buttons() if b.text() == 'Не застосовувати').click()

        with patch.object(waiting_changes.QMessageBox, 'exec', answer):
            self.assertEqual(REAL_ASK(window, ['Алгоритм']), waiting_changes.DROP)
        self.assertEqual(sorted(seen[0]), ['Застосувати', 'Не застосовувати', 'Скасувати'])


class OneModelTests(WatchdogTestCase):
    def test_another_algorithm_with_other_values_builds_one_model(self):
        values = dict(DEFAULT_SETTINGS, warmup_frames=2, corruption_filter_enabled=False)
        worker = app.CaptureWorker('camera', 0, None, values, 25, None, 'mog2')
        processor = worker._create_processor(worker._settings_snapshot())
        made = worker._processors_created
        wanted = dict(values, gsoc_samples=values['gsoc_samples'] + 3)
        worker.set_algorithm('gsoc', wanted)
        processor = worker._drain_commands(processor)
        self.assertEqual((worker._processors_created - made, processor.settings['gsoc_samples']), (1, wanted['gsoc_samples']))
        with patch.object(processor, '_reset_model', side_effect=AssertionError('built twice')):
            processor.update_settings(worker._processor_settings(worker._settings_snapshot()))
