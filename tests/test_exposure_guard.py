"""Exposure guard: abrupt global brightness changes restart warm-up."""

import unittest

from tests import WatchdogTestCase

import cv2
import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import (
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)


ONLINE = (MOG2FrameProcessor, GSOCFrameProcessor, SubsenseFrameProcessor)
FPS = 25.0


def guard_settings(**overrides):
    settings = dict(
        DEFAULT_SETTINGS,  # product warm-up length (warmup_frames=30)
        _capture_fps=FPS,
        exposure_guard_enabled=True,
        brightness_compensation_enabled=False,       # S13 T6 repairs these steps before the guard sees them
        light_switch_guard_enabled=False,            # S16 L answers such a step too: here the guard works alone
    )
    settings.update(overrides)
    return settings


class Scene:
    """Static textured scene with sensor noise; brightness is a gain."""

    def __init__(self, seed=20261202, size=(120, 160), levels=(60, 140)):
        self.rng = np.random.default_rng(seed)
        base = self.rng.integers(*levels, size=size).astype(np.float32)
        self.base = base

    def frame(self, gain=1.0):
        noise = self.rng.normal(0.0, 2.0, size=self.base.shape)
        gray = np.clip(self.base * gain + noise, 0, 255).astype(np.uint8)
        return np.dstack((gray, gray, gray))


def run(processor, frames):
    alerts = []
    states = []
    for index, frame in enumerate(frames, start=1):
        result = processor.process_frame(frame, frame_idx=index)
        alerts.extend((index, track) for track in result['new_tracks'])
        states.append(result)
    return alerts, states


def warmed(processor_class, settings, scene, frames=40):
    processor = processor_class(settings)
    processor.start_detection()
    run(processor, (scene.frame() for _ in range(frames)))
    assert not processor.warmup_active
    return processor


class StepTests(WatchdogTestCase):
    def test_brightness_step_restarts_warmup_and_raises_no_alert(self):
        for processor_class in ONLINE:
            for gain in (1.5, 0.5, 1.25, 0.75):
                with self.subTest(processor=processor_class.__name__, gain=gain):
                    scene = Scene()
                    processor = warmed(processor_class, guard_settings(), scene)
                    resets_before = processor.scene_resets
                    alerts, states = run(
                        processor, (scene.frame(gain) for _ in range(150))
                    )
                    self.assertEqual(alerts, [])
                    self.assertEqual(processor.scene_resets, resets_before + 1)
                    first_jump = next(
                        index for index, state in enumerate(states)
                        if state.get('warmup_reason') == 'exposure'
                    )
                    self.assertLessEqual(first_jump, 2)  # within <= 3 frames
                    self.assertTrue(states[first_jump]['calibrating'])

    def test_guard_off_does_not_touch_warmup_on_a_step(self):
        scene = Scene()
        processor = warmed(
            MOG2FrameProcessor, guard_settings(exposure_guard_enabled=False), scene
        )
        _, states = run(processor, (scene.frame(1.5) for _ in range(20)))
        self.assertEqual(processor.scene_resets, 0)
        self.assertFalse(any(state['calibrating'] for state in states))

    def test_guard_warmup_length_setting_is_used_and_normal_length_restored(self):
        scene = Scene()
        processor = warmed(
            MOG2FrameProcessor,
            guard_settings(warmup_frames=10, exposure_warmup_frames=4),
            scene,
        )
        _, states = run(processor, (scene.frame(1.5) for _ in range(10)))
        guard_states = [s for s in states if s.get('warmup_reason') == 'exposure']
        self.assertEqual({s['calibration_target'] for s in guard_states}, {4})
        # Four warm-up frames are consumed; as for every warm-up, the last one
        # already reports calibrating=False.
        self.assertEqual(len(guard_states), 3)
        self.assertFalse(states[3]['calibrating'])
        self.assertTrue(all(not s['new_tracks'] for s in states[:4]))
        self.assertEqual(processor.warmup_target, 10)


class LargeObjectTests(WatchdogTestCase):
    def test_bright_vehicle_entering_is_not_an_exposure_jump_and_alerts(self):
        """A bright object covering ~6% of the frame raises the global mean by
        ~20%; it must not reset the model (that would miss the event)."""
        for processor_class in ONLINE:
            with self.subTest(processor=processor_class.__name__):
                # Dark scene like the eval clips (gray 40-60): the vehicle
                # raises the frame mean by ~20%.
                scene = Scene(size=(90, 160), levels=(40, 60))
                processor = warmed(processor_class, guard_settings(), scene)

                def vehicle_frames():
                    # Appears whole (e.g. from behind an obstacle), as in
                    # vehicle_25fps.avi, then drives at 4 px/frame.
                    for step in range(60):
                        frame = scene.frame()
                        if step >= 5:
                            x = 10 + (step - 5) * 4
                            frame[40:58, x:x + 50] = 235
                        yield frame

                alerts, _ = run(processor, vehicle_frames())
                self.assertEqual(processor.scene_resets, 0)
                self.assertTrue(alerts, 'vehicle was missed')


class RoiTests(WatchdogTestCase):
    def test_brightness_change_inside_an_ignore_zone_is_not_a_jump(self):
        # A lamp lights the left 75% of the frame (12 of 16 guard cells, so
        # without the zone it is a jump).
        zone = (0.0, 0.0, 0.75, 1.0)

        def lamp_frames(scene):
            for index in range(80):
                frame = scene.frame()
                if index >= 40:
                    left = frame[:, :120].astype(np.float32) * 2.0
                    frame[:, :120] = np.clip(left, 0, 255).astype(np.uint8)
                yield frame

        for zones, expected_resets in (([zone], 0), ([], 1)):
            with self.subTest(zones=zones):
                scene = Scene()
                processor = warmed(MOG2FrameProcessor, guard_settings(), scene)
                processor.set_roi_zones(zones)
                run(processor, lamp_frames(scene))
                self.assertEqual(processor.scene_resets, expected_resets)


class StatusTextTests(WatchdogTestCase):
    def test_guard_warmup_and_pause_have_their_own_status(self):
        from app import CaptureWorker

        base = {
            'calibrating': True, 'calibration_count': 3, 'calibration_target': 30,
            'detection_enabled': True, 'nblobs': 0, 'alert_confirmed': False,
            'artifact_suspicious': False, 'active_ids': [],
        }
        guard = CaptureWorker._frame_info(dict(base, warmup_reason='exposure'), 1, None, 25.0)
        normal = CaptureWorker._frame_info(dict(base, warmup_reason=None), 1, None, 25.0)
        paused = CaptureWorker._frame_info(
            dict(base, calibrating=False, exposure_guard_suspended=True), 1, None, 25.0
        )
        self.assertEqual(guard['state'], 'Зміна експозиції · прогрівання 3/30')
        self.assertEqual(normal['state'], 'ПРОГРІВАННЯ 3/30')
        self.assertIn('Мерехтіння освітлення · захист призупинено', paused['state'])


class GuardOffTests(WatchdogTestCase):
    def test_guard_off_is_identical_to_no_guard_code_path(self):
        """With the setting off, results equal a processor whose guard hook is
        removed entirely (the pre-P0.6 code path), frame by frame."""

        class NoGuard(MOG2FrameProcessor):
            def _guard_exposure(self, bgr_frame):
                return None

        frames_a, frames_b = Scene(seed=5), Scene(seed=5)
        gains = [1.0] * 40 + [1.5] * 60 + [1.0] * 60
        off = MOG2FrameProcessor(guard_settings(exposure_guard_enabled=False))
        bare = NoGuard(guard_settings(exposure_guard_enabled=False))
        for processor in (off, bare):
            processor.start_detection()
        for index, gain in enumerate(gains, start=1):
            frame_a = frames_a.frame(gain)
            frame_b = frames_b.frame(gain)
            np.testing.assert_array_equal(frame_a, frame_b)
            result_a = off.process_frame(frame_a, frame_idx=index)
            result_b = bare.process_frame(frame_b, frame_idx=index)
            for key in ('new_tracks', 'confirmed_boxes', 'calibrating',
                        'alert_confirmed', 'nblobs', 'detected'):
                self.assertEqual(result_a[key], result_b[key], (index, key))
        self.assertEqual(off.scene_resets, 0)


class GuardRegistryTests(WatchdogTestCase):
    def test_guard_settings_are_registered_with_agreed_defaults(self):
        from params import PARAM_SPECS, sanitize_settings

        expected = {
            'exposure_guard_enabled': True,
            'exposure_jump_threshold_pct': 15.0,
            'exposure_ema_rate': 0.05,
            'exposure_warmup_frames': 0,
        }
        for key, default in expected.items():
            with self.subTest(key=key):
                spec = PARAM_SPECS[key]
                self.assertEqual(spec.default, default)
                self.assertEqual(spec.section, 'Стабілізація та захист від засвітлення')
                self.assertTrue(spec.tooltip.startswith('[NEW] [ПРИПУЩЕННЯ] '))
        loaded = sanitize_settings({'threshold': 30})
        for key, default in expected.items():
            self.assertEqual(loaded[key], default)


class DriftTests(WatchdogTestCase):
    def test_slow_drift_does_not_restart_warmup(self):
        for processor_class in ONLINE:
            with self.subTest(processor=processor_class.__name__):
                scene = Scene()
                processor = warmed(processor_class, guard_settings(), scene)
                # +60% over 20 s at 25 fps, like the brightness_drift clip.
                gains = np.linspace(1.0, 1.6, 500)
                _, states = run(processor, (scene.frame(gain) for gain in gains))
                self.assertEqual(processor.scene_resets, 0)
                self.assertFalse(any(state['calibrating'] for state in states))


class FlickerTests(WatchdogTestCase):
    def test_repeated_flicker_does_not_hold_permanent_warmup(self):
        """Behaviour: jumps during a guard warm-up only re-baseline; after 3
        guard restarts within 60 s the guard pauses for 60 s (detection runs
        normally and the result says the guard is suspended)."""
        scene = Scene()
        processor = warmed(MOG2FrameProcessor, guard_settings(), scene)
        seconds = 180
        gains = [
            1.0 if (index // 12) % 2 == 0 else 1.4  # toggles every 0.48 s
            for index in range(int(seconds * FPS))
        ]
        _, states = run(processor, (scene.frame(gain) for gain in gains))
        warming = [state['calibrating'] for state in states]
        restarts_per_minute = [
            processor_restarts
            for processor_restarts in _restarts_per_window(states, int(60 * FPS))
        ]
        print('\nflicker 180 s: restarts per minute {}, frames in warm-up {:.0%}'.format(
            restarts_per_minute, np.mean(warming)))
        self.assertTrue(all(count <= 3 for count in restarts_per_minute))
        self.assertLess(np.mean(warming), 0.25)
        self.assertTrue(any(state.get('exposure_guard_suspended') for state in states))


def _restarts_per_window(states, window):
    starts = [
        index for index, state in enumerate(states)
        if state.get('warmup_reason') == 'exposure'
        and (index == 0 or states[index - 1].get('warmup_reason') != 'exposure')
    ]
    return [
        sum(1 for start in starts if offset <= start < offset + window)
        for offset in range(0, len(states), window)
    ]


class LightTheGainCannotRepairTests(WatchdogTestCase):
    def test_the_new_model_never_sees_the_scaled_frame(self):
        from frame_processor import MOG2FrameProcessor
        rng = np.random.default_rng(1)
        scene = rng.integers(60, 100, (180, 320, 3)).astype(np.uint8)
        processor = MOG2FrameProcessor(dict(DEFAULT_SETTINGS, warmup_frames=5, exposure_guard_enabled=True,
                                            brightness_compensation_enabled=True, _capture_fps=15.0))
        processor.start_detection()
        seen, inner = [], processor._apply_roi_to_input

        def spy(frame):
            seen.append(float(frame.mean()))
            return inner(frame)

        processor._apply_roi_to_input = spy
        for index in range(60):
            processor.process_frame(scene, timestamp=index / 15.0)
        resets, bright = processor.scene_resets, cv2.convertScaleAbs(scene, alpha=2.6)
        first = []                                             # what the new model starts from
        for index in range(60, 80):
            processor.process_frame(bright, timestamp=index / 15.0)
            if processor.scene_resets > resets and not first:
                first.append(seen[-1])
        self.assertEqual(processor.scene_resets, resets + 1)
        self.assertEqual(len(first), 1)
        self.assertAlmostEqual(first[0], float(bright.mean()), delta=2.0)
        self.assertAlmostEqual(seen[-1], float(bright.mean()), delta=2.0)

    def test_switched_off_forgets_the_old_brightness(self):
        from brightness import BrightnessCompensation
        light = BrightnessCompensation()
        light.apply(np.full((48, 64, 3), 60, np.uint8))
        light.enabled = False
        light.apply(np.full((48, 64, 3), 110, np.uint8))
        light.enabled = True
        self.assertEqual(float(light.apply(np.full((48, 64, 3), 110, np.uint8)).mean()), 110.0)


if __name__ == '__main__':
    unittest.main()
