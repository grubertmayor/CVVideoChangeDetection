import json
import os
import tempfile
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QPoint, QSettings
from PySide6.QtGui import QHelpEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QSpinBox,
    QToolTip,
    QWidget,
)
from unittest.mock import patch

import app
from app import DEFAULT_SETTINGS, MainWindow
from params import INTERNAL_KEYS, PARAM_SPECS, PIPELINE_ORDER, sanitize_settings, value_text


VISIBLE_SPECS = {
    key: spec for key, spec in PARAM_SPECS.items() if spec.ui
}


# Fixture: keys present in origin/master:app.py and frame_processor.py.
# This test intentionally does not invoke git.
ORIGIN_MASTER_KEYS = {
    'artifact_sensitivity',
    'artifact_stable_frames',
    'background_adaptation',
    'background_frames',
    'corruption_gradient_std_threshold',
    'corruption_laplacian_threshold',
    'fill_ratio',
    'gsoc_alpha',
    'gsoc_beta',
    'gsoc_blinking_suppression_decay',
    'gsoc_blinking_suppression_multiplier',
    'gsoc_hits_threshold',
    'gsoc_learning_rate',
    'gsoc_motion_compensation',
    'gsoc_noise_removal_background',
    'gsoc_noise_removal_foreground',
    'gsoc_propagation_rate',
    'gsoc_replace_rate',
    'gsoc_samples',
    'gsoc_warmup_frames',
    'max_area',
    'min_area',
    'mog2_background_ratio',
    'mog2_complexity_reduction',
    'mog2_detect_shadows',
    'mog2_history',
    'mog2_learning_rate',
    'mog2_mixtures',
    'mog2_shadow_threshold',
    'mog2_shadow_value',
    'mog2_var_init',
    'mog2_var_max',
    'mog2_var_min',
    'mog2_var_threshold',
    'mog2_var_threshold_gen',
    'morph_close_size',
    'morph_open_size',
    'ocsort_asso_func',
    'ocsort_delta_t',
    'ocsort_det_thresh',
    'ocsort_fixed_score',
    'ocsort_inertia',
    'ocsort_iou_threshold',
    'ocsort_max_age',
    'ocsort_min_hits',
    'ocsort_use_byte',
    'preprocessing_blur_size',
    'processing_max_dimension',
    'rtsp_transport',
    'signal_frames',
    'subsense_bg_samples',
    'subsense_desc_dist_threshold_offset',
    'subsense_min_color_dist_threshold',
    'subsense_morph_close_size',
    'subsense_morph_open_size',
    'subsense_rel_lbsp_threshold',
    'subsense_required_bg_samples',
    'subsense_samples_for_moving_avgs',
    'threshold',
    'tracker_confirm_m',
    'tracker_confirm_n',
    'tracker_direction_consistency',
    'tracker_displacement_pct',
    'tracker_gating_factor',
    'tracker_net_displacement_pct',
    'tracker_size_change_weight',
    'tracker_iou_threshold',
    'tracker_ioumin_threshold',
    'tracker_motion_window',
    'tracker_path_efficiency',
    'tracker_type',
    'wind_stabilization',
}


def iter_layout(layout):
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item is None:
            continue
        widget = item.widget()
        if widget is not None:
            yield widget
            widget_layout = widget.layout()
            if widget_layout is not None:
                yield from iter_layout(widget_layout)
        child_layout = item.layout()
        if child_layout is not None:
            yield from iter_layout(child_layout)


def widgets_by_object_name(widget, object_name):
    return [
        child
        for child in widget.findChildren(QWidget)
        if child.objectName() == object_name
    ]


class ParamRegistryTests(WatchdogTestCase):
    def test_pipeline_order_is_exact(self):
        self.assertEqual(
            list(PIPELINE_ORDER),
            [
                'Джерело та захоплення',
                'Перевірка битих кадрів',
                'Масштабування',
                'ROI-зони ігнорування',
                'Стабілізація та захист від засвітлення',
                'Попередня обробка',
                'Алгоритм фону',
                'Морфологія',
                'Фільтри блобів',
                'Придушення хибних тривог',
                'Трекінг',
                'Тривога та вивід',
                'Продуктивність і діагностика',
            ],
        )

    def test_every_default_key_has_a_spec_or_is_internal(self):
        missing = sorted(set(DEFAULT_SETTINGS) - set(PARAM_SPECS) - set(INTERNAL_KEYS))
        self.assertEqual(missing, [])

    def test_every_spec_is_complete_and_bounded(self):
        for key, spec in PARAM_SPECS.items():
            with self.subTest(key=key):
                self.assertEqual(spec.key, key)
                self.assertTrue(spec.label)
                self.assertTrue(spec.group)
                self.assertTrue(spec.impact)
                self.assertTrue(spec.apply_mode)
                self.assertIn(spec.section, PIPELINE_ORDER)
                self.assertLess(spec.min, spec.max)
                if spec.type == 'choice':
                    self.assertIn(spec.default, spec.options)
                else:
                    self.assertGreaterEqual(spec.default, spec.min)
                    self.assertLessEqual(spec.default, spec.max)
                tooltip = spec.tooltip
                self.assertIn(
                    'Діапазон: {}-{} (крок {}, {}). За замовчуванням: {}.'.format(
                        spec.min, spec.max, spec.step, spec.unit, value_text(spec, spec.default)
                    ),
                    tooltip,
                )

    def test_every_spec_points_to_a_pipeline_section(self):
        sections = {spec.section for spec in PARAM_SPECS.values()}
        self.assertTrue(sections)
        self.assertTrue(sections.issubset(set(PIPELINE_ORDER)))

    def test_new_flag_matches_origin_master_fixture(self):
        retired = {key for key, spec in PARAM_SPECS.items() if not spec.ui}      # still load, do nothing (S13 T2)
        expected_new = set(DEFAULT_SETTINGS) - ORIGIN_MASTER_KEYS - retired
        actual_new = {
            key for key, spec in PARAM_SPECS.items() if spec.new
        } - retired
        self.assertEqual(actual_new, expected_new)
        for key, spec in PARAM_SPECS.items():
            with self.subTest(key=key):
                if spec.new:
                    self.assertTrue(spec.tooltip.startswith('[NEW] '))
                    if spec.guessed:
                        self.assertIn('[ПРИПУЩЕННЯ] ', spec.tooltip)
                    else:
                        self.assertNotIn('[ПРИПУЩЕННЯ]', spec.tooltip)
                else:
                    self.assertFalse(spec.tooltip.startswith('[NEW] '))
                    self.assertNotIn('[ПРИПУЩЕННЯ]', spec.tooltip)

    def test_sanitize_is_registry_driven(self):
        for key, spec in PARAM_SPECS.items():
            with self.subTest(key=key):
                if spec.type == 'choice':
                    source = {'__unknown__': 'ignored'}
                    source[key] = object()
                else:
                    source = {key: spec.min - max(1, spec.step)}
                result = sanitize_settings(source)
                if spec.type == 'choice':
                    self.assertEqual(result[key], spec.default)
                    self.assertEqual(result['__unknown__'], 'ignored')
                elif spec.type == 'bool':
                    self.assertIs(result[key], bool(spec.min))
                elif spec.type == 'int':
                    self.assertEqual(result[key], int(spec.min))
                else:
                    self.assertAlmostEqual(result[key], float(spec.min))
                self.assertIsInstance(result[key], {
                    'int': int,
                    'float': float,
                    'bool': bool,
                    'choice': type(spec.default),
                }[spec.type])


class ParamUiTests(WatchdogTestCase):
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
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            '',
        )
        cls.settings_directory.cleanup()

    def setUp(self):
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def test_sidebar_section_order_follows_pipeline(self):
        panel = self.window.params_panel
        headings = widgets_by_object_name(panel, 'paramSectionHeading')
        expected_sections = [
            section
            for section in PIPELINE_ORDER
            if any(spec.section == section for spec in VISIBLE_SPECS.values())
        ]
        self.assertEqual([label.text() for label in headings], expected_sections)

        for section in PIPELINE_ORDER:
            keys = [
                key
                for key, spec in VISIBLE_SPECS.items()
                if spec.section == section
            ]
            if not keys:
                continue
            labels = widgets_by_object_name(
                panel, 'paramLabel:{}'.format(keys[0])
            )
            self.assertEqual(len(labels), 1, section)

        for section in PIPELINE_ORDER:
            section_keys = [
                key for key, spec in VISIBLE_SPECS.items() if spec.section == section
            ]
            positions = []
            for key in section_keys:
                matches = widgets_by_object_name(panel, 'paramLabel:{}'.format(key))
                self.assertEqual(len(matches), 1, key)
                positions.append((panel.layout(), key))
            expected = section_keys
            actual = []
            for widget in iter_layout(panel.layout()):
                name = widget.objectName()
                if name.startswith('paramLabel:'):
                    actual.append(name.split('paramLabel:', 1)[1])
            visible_in_section = [key for key in actual if key in expected]
            self.assertEqual(visible_in_section, expected, section)

    def test_every_spec_has_a_control_label_and_tooltips(self):
        # with SuBSENSE (the default) the blur tooltip gets a 'not used' note: see test_subsense_blur_control
        self.window._select_algorithm('gsoc')
        self.window._update_algorithm_controls()
        controls = self.window._parameter_controls()
        labels = self.window._parameter_labels()
        self.assertEqual(set(controls), set(VISIBLE_SPECS))
        self.assertEqual(set(labels), set(VISIBLE_SPECS))
        for key, spec in VISIBLE_SPECS.items():
            with self.subTest(key=key):
                control = controls[key]
                label = labels[key]
                self.assertEqual(label.toolTip(), spec.tooltip)
                self.assertEqual(control.toolTip(), spec.tooltip)
                if spec.type == 'int':
                    self.assertIsInstance(control, QSpinBox)
                    self.assertEqual(control.minimum(), int(spec.min))
                    self.assertEqual(control.maximum(), int(spec.max))
                elif spec.type == 'float':
                    self.assertIsInstance(control, QDoubleSpinBox)
                    self.assertEqual(control.minimum(), float(spec.min))
                    self.assertEqual(control.maximum(), float(spec.max))
                elif spec.type == 'bool':
                    self.assertIsInstance(control, QCheckBox)
                else:
                    self.assertIsInstance(control, QComboBox)
                    self.assertEqual(
                        [control.itemData(i) for i in range(control.count())],
                        list(spec.options),
                    )
                badge = widgets_by_object_name(
                    self.window.params_panel, 'paramBadge:{}'.format(key)
                )
                if spec.new and app.SHOW_NEW_BADGE:
                    self.assertEqual(len(badge), 1, key)
                    self.assertIn('NEW', badge[0].text())
                else:
                    self.assertEqual(badge, [], key)

    def test_out_of_range_values_are_clamped(self):
        for key, spec in PARAM_SPECS.items():
            with self.subTest(key=key):
                value = spec.min - max(1, spec.step)
                settings = {key: value}
                if key in ('mog2_var_min', 'mog2_var_init', 'mog2_var_max'):
                    settings.update({
                        'mog2_var_min': value,
                        'mog2_var_init': value,
                        'mog2_var_max': value,
                    })
                result = self.window._sanitize_settings(dict(
                    DEFAULT_SETTINGS, **settings
                ))
                if spec.type == 'choice':
                    self.assertEqual(result[key], spec.default)
                else:
                    self.assertEqual(result[key], spec.min)

    def test_tooltip_is_shown_on_hover(self):
        controls = self.window._parameter_controls()
        labels = self.window._parameter_labels()
        for key in list(VISIBLE_SPECS)[:3]:
            for widget in (labels[key], controls[key]):
                with self.subTest(key=key, widget=type(widget).__name__):
                    QToolTip.hideText()
                    event = QHelpEvent(
                        QEvent.Type.ToolTip, QPoint(2, 2), QPoint(20, 20)
                    )
                    QApplication.sendEvent(widget, event)
                    QApplication.processEvents()
                    self.assertEqual(QToolTip.text(), PARAM_SPECS[key].tooltip)

    def test_old_qsettings_format_loads_and_unknown_keys_are_ignored(self):
        store = app.open_settings_store()
        previous = {
            key: store.value(key, None)
            for key in ('mog2_history', 'threshold', 'rtsp_transport', 'obsolete_unknown_key')
        }
        store.setValue('mog2_history', 77)
        store.setValue('threshold', 30)                  # read only by the removed CVVideoChange
        store.setValue('rtsp_transport', 'udp')
        store.setValue('obsolete_unknown_key', 'ignored')
        store.sync()

        window = MainWindow(None, None)
        try:
            self.assertEqual(window.settings_values['mog2_history'], 77)
            self.assertEqual(window.settings_values['rtsp_transport'], 'udp')
            self.assertNotIn('obsolete_unknown_key', window.settings_values)
            self.assertNotIn('threshold', window.settings_values)
        finally:
            window.close()
            for key, value in previous.items():
                if value is None:
                    store.remove(key)
                else:
                    store.setValue(key, value)
            store.sync()

    def test_old_json_format_loads_and_unknown_keys_are_ignored(self):
        payload = dict(DEFAULT_SETTINGS)
        payload['mog2_history'] = 88
        payload['threshold'] = 30                        # read only by the removed CVVideoChange
        payload['obsolete_unknown_key'] = 'ignored'
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'old_params.json')
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle)
            with patch(
                'app.QFileDialog.getOpenFileName', return_value=(path, '')
            ):
                self.window._load_parameters()
        self.assertEqual(self.window.settings_values['mog2_history'], 88)
        self.assertNotIn('obsolete_unknown_key', self.window.settings_values)
        self.assertNotIn('threshold', self.window.settings_values)

    def test_shared_warmup_subsection_has_exactly_one_control(self):
        wrappers = widgets_by_object_name(
            self.window.params_panel, 'paramSubsection:Спільний warm-up'
        )
        self.assertEqual(len(wrappers), 1)
        labels = [
            widget.objectName()
            for widget in wrappers[0].findChildren(QLabel)
            if widget.objectName().startswith('paramLabel:')
        ]
        self.assertEqual(labels, ['paramLabel:warmup_frames'])

    def test_legacy_qsettings_warmup_values_are_migrated(self):
        store = app.open_settings_store()
        keys = ('warmup_frames', 'gsoc_warmup_frames', 'background_frames')
        previous = {key: store.value(key, None) for key in keys}
        for key in keys:
            store.remove(key)
        store.setValue('gsoc_warmup_frames', 17)
        store.setValue('background_frames', 99)
        store.sync()

        window = MainWindow(None, None)
        try:
            self.assertEqual(window.settings_values['warmup_frames'], 17)
        finally:
            window.close()
            for key in keys:
                store.remove(key)
                if previous[key] is not None:
                    store.setValue(key, previous[key])
            store.sync()

    def test_legacy_json_warmup_value_is_migrated(self):
        payload = dict(DEFAULT_SETTINGS)
        payload.pop('warmup_frames')
        payload['gsoc_warmup_frames'] = 23
        payload['background_frames'] = 99
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'legacy_warmup.json')
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle)
            with patch(
                'app.QFileDialog.getOpenFileName', return_value=(path, '')
            ):
                self.window._load_parameters()
        self.assertEqual(self.window.settings_values['warmup_frames'], 23)

    def test_legacy_qsettings_subsense_morphology_is_migrated(self):
        store = app.open_settings_store()
        keys = (
            'morph_open_size',
            'morph_close_size',
            'subsense_morph_open_size',
            'subsense_morph_close_size',
        )
        previous = {key: store.value(key, None) for key in keys}
        for key in keys:
            store.remove(key)
        store.setValue('subsense_morph_open_size', 15)
        store.setValue('subsense_morph_close_size', 21)
        store.sync()

        window = MainWindow(None, None)
        try:
            self.assertEqual(window.settings_values['morph_open_size'], 15)
            self.assertEqual(window.settings_values['morph_close_size'], 21)
            # P2.2: converted once: the shared keys are stored, the SuBSENSE copies removed
            self.assertEqual(int(store.value('morph_open_size')), 15)
            self.assertEqual(int(store.value('morph_close_size')), 21)
            self.assertFalse(store.contains('subsense_morph_open_size'))
            self.assertFalse(store.contains('subsense_morph_close_size'))
        finally:
            window.close()
            for key in keys:
                store.remove(key)
                if previous[key] is not None:
                    store.setValue(key, previous[key])
            store.sync()

    def test_legacy_json_subsense_morphology_is_migrated(self):
        payload = dict(DEFAULT_SETTINGS)
        payload.pop('morph_open_size')
        payload.pop('morph_close_size')
        payload['subsense_morph_open_size'] = 13
        payload['subsense_morph_close_size'] = 19
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'legacy_morphology.json')
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle)
            with patch(
                'app.QFileDialog.getOpenFileName', return_value=(path, '')
            ):
                self.window._load_parameters()
        self.assertEqual(self.window.settings_values['morph_open_size'], 13)
        self.assertEqual(self.window.settings_values['morph_close_size'], 19)

    def test_each_group_has_a_reset_action(self):
        buttons = widgets_by_object_name(
            self.window.params_panel, 'paramSectionReset'
        )
        expected_sections = [
            section
            for section in PIPELINE_ORDER
            if any(spec.section == section for spec in VISIBLE_SPECS.values())
        ]
        self.assertEqual(len(buttons), len(expected_sections))
        key = next(iter(VISIBLE_SPECS))
        control = self.window._parameter_controls()[key]
        if isinstance(control, QCheckBox):
            control.setChecked(not PARAM_SPECS[key].default)
        elif isinstance(control, QComboBox):
            index = control.findData(
                'tcp' if PARAM_SPECS[key].default == 'udp' else 'udp'
            )
            control.setCurrentIndex(max(index, 0))
        else:
            other = PARAM_SPECS[key].max if PARAM_SPECS[key].default != PARAM_SPECS[key].max else PARAM_SPECS[key].min
            control.setValue(other)
        section = PARAM_SPECS[key].section
        section_buttons = [
            button
            for button in buttons
            if button.property('section') == section
        ]
        self.assertEqual(len(section_buttons), 1)
        section_buttons[0].click()
        self.assertEqual(self.window.settings_values[key], PARAM_SPECS[key].default)


if __name__ == '__main__':
    unittest.main()
