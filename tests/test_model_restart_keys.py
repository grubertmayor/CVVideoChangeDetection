"""The registry apply_mode is the single source of truth for model resets."""

import unittest
from unittest.mock import patch

from tests import WatchdogTestCase

from app import DEFAULT_SETTINGS
from frame_processor import (
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)
from params import PARAM_SPECS, model_restart_keys

PROCESSORS = (
    ('subsense', SubsenseFrameProcessor),
    ('gsoc', GSOCFrameProcessor),
    ('mog2', MOG2FrameProcessor),
)


def _other_value(spec, value):
    if spec.type == 'bool':
        return not value
    if spec.options:
        return next(option for option in spec.options if option != value)
    step = spec.step or 1
    candidate = value + step
    if candidate > spec.max:
        candidate = value - step
    return int(candidate) if spec.type == 'int' else float(candidate)


def _registry_keys(algorithm):
    return {
        key
        for key, spec in PARAM_SPECS.items()
        if spec.apply_mode == 'restarts_model' and spec.algorithm in (algorithm, 'all')
    }


def _processor(cls):
    processor = cls(dict(DEFAULT_SETTINGS))
    processor.start_detection()
    return processor


class RestartKeyTests(WatchdogTestCase):
    def test_keys_that_reset_the_model_match_the_registry(self):
        for algorithm, cls in PROCESSORS:
            resetting = set()
            for key, spec in PARAM_SPECS.items():
                if spec.algorithm not in (algorithm, 'all'):
                    continue
                if spec.apply_mode == 'restarts_source':
                    continue
                processor = _processor(cls)
                changed = dict(processor.settings)
                changed[key] = _other_value(spec, DEFAULT_SETTINGS[key])
                with patch.object(
                    processor, '_reset_model', wraps=processor._reset_model
                ) as reset:
                    processor.update_settings(changed)
                if reset.called:
                    resetting.add(key)
            with self.subTest(algorithm=algorithm):
                self.assertEqual(resetting, _registry_keys(algorithm))
                self.assertEqual(model_restart_keys(algorithm), _registry_keys(algorithm))

    def test_several_restart_keys_in_one_update_reset_once(self):
        for algorithm, cls in PROCESSORS:
            keys = sorted(model_restart_keys(algorithm))[:2]
            processor = _processor(cls)
            changed = dict(processor.settings)
            for key in keys:
                changed[key] = _other_value(PARAM_SPECS[key], DEFAULT_SETTINGS[key])
            with patch.object(
                processor, '_reset_model', wraps=processor._reset_model
            ) as reset:
                processor.update_settings(changed)
            with self.subTest(algorithm=algorithm, keys=keys):
                self.assertEqual(len(keys), 2)
                self.assertEqual(reset.call_count, 1)

    def test_worker_start_detection_builds_the_model_once_from_latest_values(self):
        from app import CaptureWorker

        settings = dict(DEFAULT_SETTINGS)
        worker = CaptureWorker('rtsp', 'rtsp://example', '', settings, algorithm='mog2')
        processor = _processor(MOG2FrameProcessor)
        worker.update_settings(dict(settings, mog2_history=640))
        worker.request('start_detection')
        with patch.object(
            processor, '_reset_model', wraps=processor._reset_model
        ) as reset:
            worker._drain_commands(processor)
            self.assertEqual(processor.settings['mog2_history'], 640)
            calls = reset.call_count
            # The regular per-frame settings update must not reset again.
            processor.update_settings(dict(processor.settings, mog2_history=640))
        self.assertEqual(reset.call_count, calls)

    def test_subsense_xml_keys_reach_the_new_model(self):
        processor = _processor(SubsenseFrameProcessor)
        changed = dict(processor.settings, subsense_bg_samples=35)
        with patch(
            'frame_processor.create_subsense_model',
            wraps=__import__('frame_processor').create_subsense_model,
        ) as create:
            processor.update_settings(changed)
        self.assertEqual(create.call_count, 1)
        self.assertEqual(create.call_args[0][0]['subsense_bg_samples'], 35)


if __name__ == '__main__':
    unittest.main()
