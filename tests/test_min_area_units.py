"""min_area_px: blob minimum area in PROCESSING pixels (decision after stage 3).

Old settings stored ``min_area`` in source pixels; they are converted once on
load (area ratio processing / source, or 1/36 = 1920x1080 -> 320x180 when
the source size is unknown).  Detection with the converted new key equals the
old behaviour; the expected values below were recorded with the old code
(``min_area`` in source pixels, scaled by eval_events.clip_processing).
"""

import hashlib
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2

from tests import WatchdogTestCase

import params
from frame_processor import GSOCFrameProcessor, MOG2FrameProcessor
from tests.test_alert_integration import AlertIntegrationTests, static_frames, synthetic_frames
from tools import eval_events

SOURCE = (640, 480)
PROCESSING_MAX = 160


def flicker_frames():
    """The integration clip plus two flickering specks (16 and 9 processing pixels)."""
    for number, frame in enumerate(itertools.chain(synthetic_frames(), static_frames(5)), start=1):
        frame = frame.copy()
        if number > 8 and number % 2:
            frame[100:104, 10:14] = 255
            frame[10:13, 140:143] = 255
        yield frame


# The expected alerts were recorded with the defaults before the stage-6 presets (params.py now follows
# subsense_day); the test compares min_area units, so it keeps the defaults it was recorded with.
OLD_SHARED_DEFAULTS = {
    'brightness_compensation_enabled': False,         # recorded before S13 T6: the same blobs need the same frames
    'fill_ratio': 0.0, 'tracker_stat_window_max': 24, 'tracker_max_age': 15, 'tracker_identity_reuse_frames': 15,
}


def run_clip(processor_class, tracker, stored):
    """Load ``stored`` like a saved file for a 640x480 source, run the clip at 160x120."""
    settings = AlertIntegrationTests._settings(None, tracker)
    settings.update(OLD_SHARED_DEFAULTS)
    settings.pop('min_area', None)
    settings.pop('min_area_px', None)
    settings.update(params.migrate_min_area_settings(stored, source_size=SOURCE,
                                                     processing_max_dimension=PROCESSING_MAX))
    settings['processing_max_dimension'] = PROCESSING_MAX
    clip_settings, _ = eval_events.clip_processing(settings, *SOURCE)
    processor = processor_class(clip_settings)
    processor.start_detection()
    processor.mask_pipe = Mock(side_effect=lambda image: image)
    alerts, trace = [], []
    for number, frame in enumerate(flicker_frames(), start=1):
        big = cv2.resize(frame, SOURCE, interpolation=cv2.INTER_NEAREST)
        small = cv2.resize(big, (160, 120), interpolation=cv2.INTER_AREA)
        result = processor.process_frame(small, frame_idx=number)
        alerts += [(number, track_id) for track_id in result['new_tracks']]
        trace.append(tuple((b.minX, b.minY, b.maxX, b.maxY, b.area) for b in processor.blobs))
    return (clip_settings['min_area_px'], alerts, hashlib.sha1(repr(trace).encode()).hexdigest()[:16],
            sum(map(len, trace)))


class SpecTests(WatchdogTestCase):
    def test_new_key_in_processing_pixels_replaces_the_old_one(self):
        self.assertNotIn('min_area', params.PARAM_SPECS)
        spec = params.PARAM_SPECS['min_area_px']
        self.assertTrue(spec.new)
        self.assertEqual(spec.unit, 'px')
        self.assertEqual(spec.label, 'Мінімальна площа')
        for text in ('кадру обробки', '80', '16', '320'):
            self.assertIn(text, spec.tooltip)
        self.assertNotIn('масштабується', spec.tooltip)


class MigrationTests(WatchdogTestCase):
    def test_old_key_with_a_known_source_is_converted_by_the_area_ratio(self):
        with self.assertLogs('params', 'WARNING') as logs:
            out = params.migrate_min_area_settings({'min_area': 360, 'x': 1}, source_size=(1920, 1080),
                                                   processing_max_dimension=320)
        self.assertEqual(out, {'min_area_px': 10, 'x': 1})
        self.assertIn('min_area', logs.output[0])
        self.assertEqual(params.migrate_min_area_settings({'min_area': 400}, source_size=(640, 480),
                                                          processing_max_dimension=320)['min_area_px'], 100)
        self.assertEqual(params.migrate_min_area_settings({'min_area': 400}, source_size=(320, 240),
                                                          processing_max_dimension=320)['min_area_px'], 400)

    def test_unknown_source_uses_the_1080p_to_320_factor(self):
        with self.assertLogs('params', 'WARNING'):
            self.assertEqual(params.migrate_min_area_settings({'min_area': 360})['min_area_px'], 10)
            self.assertEqual(params.migrate_min_area_settings({'min_area': 10})['min_area_px'], 1)
            self.assertEqual(params.migrate_min_area_settings({'min_area': 0})['min_area_px'], 0)
            # a stored processing size is used with the assumed 1920x1080 source (640 px: x1/9)
            self.assertEqual(params.migrate_min_area_settings(
                {'min_area': 360, 'processing_max_dimension': 640})['min_area_px'], 40)

    def test_new_key_wins_and_the_old_one_is_dropped(self):
        self.assertEqual(params.migrate_min_area_settings({'min_area': 360, 'min_area_px': 80}),
                         {'min_area_px': 80})
        self.assertEqual(params.migrate_min_area_settings({'min_area_px': 80}), {'min_area_px': 80})

    def test_eval_settings_file_and_command_line_with_the_old_key_are_converted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'old.json'
            path.write_text(json.dumps({'min_area': 720}), encoding='utf-8')
            with self.assertLogs('params', 'WARNING'):
                from_file = eval_events.settings_from_args(SimpleNamespace(settings=str(path), set=[]))
                from_set = eval_events.settings_from_args(SimpleNamespace(settings=None, set=['min_area=360']))
        self.assertEqual((from_file['min_area_px'], 'min_area' in from_file), (20, False))
        self.assertEqual((from_set['min_area_px'], 'min_area' in from_set), (10, False))

    def test_clip_processing_no_longer_scales_min_area(self):
        settings, resize = eval_events.clip_processing({'min_area_px': 20, 'processing_max_dimension': 320},
                                                       1920, 1080)
        self.assertEqual((settings['min_area_px'], resize), (20, 320))


class DetectionEqualityTests(WatchdogTestCase):
    """Old file (source pixels) -> converted key -> the alerts and blobs of the old code."""

    def test_mog2_blobs_and_alerts_equal_the_old_code(self):
        expected = {
            # the blobs are those of the old code; the alert frames follow the proof by time (S13 T1, T2)
            (36, 'simple'): (2, [(22, 2)], '58c53abb0f6077f1', 40),
            # S14 O: the flicker of 2 px no longer holds the track up, it alerts on the frame of the clean blobs below
            (36, 'ocsort'): (2, [(17, 3)], '58c53abb0f6077f1', 40),
            (320, 'simple'): (20, [(17, 1)], '7e509cd5464628f5', 36),
            (320, 'ocsort'): (20, [(17, 1)], '7e509cd5464628f5', 36),
        }
        for (old, tracker), want in expected.items():
            with self.subTest(old=old, tracker=tracker):
                self.assertEqual(run_clip(MOG2FrameProcessor, tracker, {'min_area': old, 'clean_mask_enabled': False}), want)

    def test_gsoc_alerts_equal_the_old_code(self):
        # GSOC masks vary between runs (CLAUDE.md): at 2 px the flicker gives a run-dependent extra
        # alert, so alerts are compared at 20 px (stable on the old code) and the converted value at both.
        self.assertEqual(run_clip(GSOCFrameProcessor, 'simple', {'min_area': 36})[0], 2)
        expected = {(320, 'simple'): (20, [(16, 1)]), (320, 'ocsort'): (20, [(16, 1)])}
        for (old, tracker), want in expected.items():
            with self.subTest(old=old, tracker=tracker):
                self.assertEqual(run_clip(GSOCFrameProcessor, tracker, {'min_area': old})[:2], want)


if __name__ == '__main__':
    unittest.main()
