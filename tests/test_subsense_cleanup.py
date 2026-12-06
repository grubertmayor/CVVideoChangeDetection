"""P2.2: SuBSENSE colour input option, one set of morphology keys, explicit apply errors."""

import json
import unittest
from unittest.mock import patch

import cv2
import numpy as np

import frame_processor
import params
from frame_processor import SubsenseFrameProcessor
from params import PARAM_SPECS, PIPELINE_ORDER, default_settings, model_restart_keys
from tests import WatchdogTestCase


def settings(**overrides):
    values = dict(default_settings(), warmup_frames=0)
    values.update(overrides)
    return values


def frame(seed=1, shape=(48, 64, 3)):
    return np.random.default_rng(seed).integers(0, 256, shape, dtype=np.uint8)


class FakeModel:
    def __init__(self, error=None):
        self.inputs = []
        self.error = error

    def apply(self, image):
        self.inputs.append(image)
        if self.error is not None:
            raise self.error
        return np.zeros(image.shape[:2], np.uint8)


class ColourInputTests(WatchdogTestCase):
    def test_the_colour_setting_is_registered_off_and_restarts_the_model(self):
        spec = PARAM_SPECS['subsense_color_input']
        self.assertIs(spec.default, False)
        self.assertEqual(spec.type, 'bool')
        self.assertEqual(spec.section, PIPELINE_ORDER[6])
        self.assertEqual(spec.apply_mode, 'restarts_model')
        self.assertTrue(spec.new)
        self.assertTrue(spec.ui)
        self.assertIn('subsense_color_input', model_restart_keys('subsense'))
        for word in ('кольор', 'повільн'):
            self.assertIn(word, spec.tooltip.lower())

    def test_gray_by_default_and_colour_when_enabled(self):
        for enabled, channels in ((False, 2), (True, 3)):
            with self.subTest(enabled=enabled):
                processor = SubsenseFrameProcessor(settings(subsense_color_input=enabled))
                processor.start_detection()
                processor._model = FakeModel()
                processor.process_frame(frame())
                self.assertEqual(processor._model.inputs[0].ndim, channels)

    def test_switching_colour_recreates_the_model(self):
        processor = SubsenseFrameProcessor(settings())
        processor.start_detection()
        before = processor._model
        processor.update_settings(settings(subsense_color_input=True))
        self.assertIsNot(processor._model, before)


class MorphologyKeyTests(WatchdogTestCase):
    def test_only_the_shared_morphology_keys_are_registered(self):
        for key in ('subsense_morph_open_size', 'subsense_morph_close_size'):
            self.assertNotIn(key, PARAM_SPECS)
        for key in ('morph_open_size', 'morph_close_size'):
            self.assertIn('медіанний фільтр', PARAM_SPECS[key].tooltip)

    def test_old_subsense_keys_map_to_the_shared_keys(self):
        migrated = params.migrate_morphology_settings({'subsense_morph_open_size': 7,
                                                       'subsense_morph_close_size': 9})
        self.assertEqual((migrated['morph_open_size'], migrated['morph_close_size']), (7, 9))
        self.assertNotIn('subsense_morph_open_size', migrated)
        self.assertNotIn('subsense_morph_close_size', migrated)
        # a saved shared value wins: it is what every algorithm already ran with
        kept = params.migrate_morphology_settings({'morph_open_size': 3, 'subsense_morph_open_size': 7})
        self.assertEqual(kept['morph_open_size'], 3)

    def test_every_saved_preset_loads_its_morphology_into_the_shared_keys(self):
        import app
        for name in ('subsense_day', 'subsense_night', 'gsoc_day', 'gsoc_night', 'pre_optimization'):
            with self.subTest(preset=name):
                raw = json.loads((app.PRESETS_DIR / '{}.json'.format(name)).read_text(encoding='utf-8'))
                if name == 'pre_optimization':
                    values = raw
                else:
                    _algorithm, values = app.load_optimal_preset(name)
                self.assertEqual(values['morph_open_size'], raw.get('morph_open_size', raw.get('subsense_morph_open_size')))
                self.assertEqual(values['morph_close_size'], raw.get('morph_close_size', raw.get('subsense_morph_close_size')))
                if name != 'pre_optimization':
                    self.assertNotIn('subsense_morph_open_size', values)
                    self.assertIs(values['subsense_color_input'], False)   # tuned on gray input

    def test_a_preset_with_only_the_old_keys_still_sets_the_morphology(self):
        import app
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'old.json').write_text(json.dumps(
                {'meta': {'algorithm': 'subsense'}, 'subsense_morph_open_size': 7, 'subsense_morph_close_size': 9}),
                encoding='utf-8')
            with patch.object(app, 'PRESETS_DIR', Path(folder)):
                _algorithm, values = app.load_optimal_preset('old')
        self.assertEqual((values['morph_open_size'], values['morph_close_size']), (7, 9))


class ApplyErrorTests(WatchdogTestCase):
    def test_a_model_error_is_logged_resets_the_model_and_reports_once_per_burst(self):
        processor = SubsenseFrameProcessor(settings())
        processor.start_detection()
        frame_processor._last_logged.clear()
        with self.assertLogs('frame_processor', 'WARNING') as logged:
            results = []
            for _ in range(3):
                processor._model = FakeModel(RuntimeError('OpenCV(4.13.0) size mismatch'))
                results.append(processor.process_frame(frame()))
        self.assertIn('size mismatch', ' | '.join(logged.output))
        self.assertEqual(len(logged.output), 1)                          # rate-limited
        self.assertIsNot(processor._model, None)
        self.assertNotIsInstance(processor._model, FakeModel)            # reset to a real model
        notices = [r.get('model_error') for r in results]
        self.assertTrue(notices[0])
        self.assertEqual(notices[1:], [None, None])                      # one status per burst

    def test_an_error_frame_is_a_complete_result_of_the_reset_state(self):
        processor = SubsenseFrameProcessor(settings())
        processor.start_detection()
        normal = processor.process_frame(frame())
        processor._model = FakeModel(RuntimeError('boom'))
        frame_processor._last_logged.clear()
        with self.assertLogs('frame_processor', 'WARNING'):
            result = processor.process_frame(frame())
        for key in normal:
            self.assertIn(key, result)
        # the model reset restarts warm-up (tracks and ids too): the result says so, so the
        # screenshots start a new id generation instead of mixing old and new ids
        self.assertEqual(result['alert_generation'], processor.alert_generation)
        self.assertEqual(result['active_ids'], processor.active_ids)
        self.assertFalse(result['artifact_suspicious'])       # not a 'sudden frame'

    def test_an_opencv_error_in_the_preparation_is_handled_too(self):
        # the exposure guard converts to gray too: off, so only the model input fails
        processor = SubsenseFrameProcessor(settings(exposure_guard_enabled=False))
        processor.start_detection()
        frame_processor._last_logged.clear()
        with patch.object(frame_processor.cv2, 'cvtColor', side_effect=cv2.error('bad input')):
            with self.assertLogs('frame_processor', 'WARNING'):
                result = processor.process_frame(frame())
        self.assertTrue(result['model_error'])

    def test_an_unexpected_error_propagates(self):
        processor = SubsenseFrameProcessor(settings())
        processor.start_detection()
        processor._model = FakeModel(KeyError('bug'))
        with self.assertRaises(KeyError):
            processor.process_frame(frame())


if __name__ == '__main__':
    unittest.main()
