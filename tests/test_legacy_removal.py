"""P2.1: the legacy CVVideoChange algorithm is gone; old settings naming it still load."""

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import app
import frame_processor
import params
from app import DEFAULT_SETTINGS, CaptureWorker, MainWindow
from tests import WatchdogTestCase
from tests.test_display_frames import FreshFrameCapture


def textured_clip(path, count=40, size=(96, 72)):
    rng = np.random.default_rng(3)
    base = cv2.resize(rng.integers(0, 256, (9, 12, 3), dtype=np.uint8), size, interpolation=cv2.INTER_CUBIC)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 15.0, size)
    if not writer.isOpened():
        return False
    for n in range(count):
        frame = base.copy()
        noise = rng.integers(-4, 5, frame.shape)
        frame = np.clip(frame.astype(int) + noise, 0, 255).astype(np.uint8)
        if n > 20:
            cv2.rectangle(frame, (n, 20), (n + 12, 40), (255, 255, 255), -1)
        writer.write(frame)
    writer.release()
    return True


class LiveSubsenseTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_changing_background_frames_during_subsense_detection_does_not_crash(self):
        capture = FreshFrameCapture(count=400)
        settings = dict(DEFAULT_SETTINGS, processing_max_dimension=64, warmup_frames=2)
        worker = CaptureWorker('camera', 0, None, settings, algorithm='subsense')
        published, errors = [], []
        original = worker._publish_frame
        worker._publish_frame = lambda frame, info: (published.append(1), original(frame, info))

        def run():
            try:
                worker._run_live_source()
            except Exception as error:          # the test reports any crash of the loop
                errors.append(error)

        with patch.object(app.cv2, 'VideoCapture', return_value=capture):
            thread = threading.Thread(target=run)
            thread.start()
            worker.request('start_detection')
            deadline = time.monotonic() + 20
            while len(published) < 5 and time.monotonic() < deadline and not errors:
                time.sleep(0.01)
            worker.update_settings(dict(settings, background_frames=7))
            seen = len(published)
            while len(published) < seen + 5 and time.monotonic() < deadline and not errors:
                time.sleep(0.01)
            worker.request('stop')
            thread.join(20)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(published), seen + 5)


class VideoStartTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_video_mode_starts_for_every_algorithm_without_a_calibration(self):
        for name in ('start_calibration', 'initialize_background'):
            for cls in (frame_processor.MOG2FrameProcessor, frame_processor.GSOCFrameProcessor,
                        frame_processor.SubsenseFrameProcessor):
                self.assertFalse(hasattr(cls, name), (cls.__name__, name))
        for algorithm in ('mog2', 'gsoc', 'subsense', None):      # None: the worker's default
            with self.subTest(algorithm=algorithm), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'clip.avi'
                if not textured_clip(source):
                    self.skipTest('MJPG video encoding is unavailable.')
                kwargs = {} if algorithm is None else {'algorithm': algorithm}
                worker = CaptureWorker('video', str(source), str(Path(folder) / 'out.avi'),
                                       dict(DEFAULT_SETTINGS, warmup_frames=3), **kwargs)
                errors, statuses = [], []
                worker.errorOccurred.connect(errors.append)
                worker.statusChanged.connect(statuses.append)
                worker.run()
                self.assertEqual(errors, [])
                self.assertEqual(worker.algorithm, algorithm or 'subsense')
                self.assertFalse([s for s in statuses if 'Навчання фону' in s], statuses)


class OldSettingsTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        # the window's store is the native one (the registry on Windows): keep and restore its key
        self.folder = tempfile.TemporaryDirectory()
        self.store = QSettings('CVVideoChangeDetection', 'Frameguard')
        self.saved = self.store.value('algorithm') if self.store.contains('algorithm') else None
        self.store.remove('algorithm')
        self.store.sync()
        self.windows = []

    def tearDown(self):
        for window in self.windows:
            window.close()
        QApplication.processEvents()
        if self.saved is None:
            self.store.remove('algorithm')
        else:
            self.store.setValue('algorithm', self.saved)
        self.store.sync()
        self.folder.cleanup()

    def window(self):
        window = MainWindow(None, None)
        self.windows.append(window)
        return window

    def test_the_removed_algorithm_maps_to_subsense(self):
        self.assertEqual(params.migrate_algorithm('cvvideochange')[0], 'subsense')
        self.assertIsNotNone(params.migrate_algorithm('cvvideochange')[1])
        self.assertEqual(params.migrate_algorithm('gsoc'), ('gsoc', None))
        self.assertEqual(params.DEFAULT_ALGORITHM, 'subsense')
        self.assertNotIn('cvvideochange', [self.window().algorithm_combo.itemData(i)
                                           for i in range(self.window().algorithm_combo.count())])

    def test_a_window_started_from_the_command_line_uses_subsense(self):
        self.assertEqual(self.window().selected_algorithm, 'subsense')
        self.assertEqual(CaptureWorker('camera', 0, None, dict(DEFAULT_SETTINGS)).algorithm, 'subsense')

    def test_a_stored_cvvideochange_choice_falls_back_once_with_a_message(self):
        self.store.setValue('algorithm', 'cvvideochange')
        self.store.sync()
        first = self.window()
        self.assertEqual(first.algorithm_combo.currentData(), 'subsense')
        self.assertEqual(first.selected_algorithm, 'subsense')
        self.assertIn('SuBSENSE', first.event_label.text())
        second = self.window()                       # migrated once: no message again
        self.assertEqual(second.algorithm_combo.currentData(), 'subsense')
        self.assertNotIn('CVVideoChange', second.event_label.text())

    def test_a_parameter_file_of_the_legacy_algorithm_loads(self):
        window = self.window()
        # loading writes every value to the store: a throw-away file, not the user's settings
        window.settings_store = QSettings(str(Path(self.folder.name) / 'store.ini'), QSettings.Format.IniFormat)
        legacy = {'algorithm': 'cvvideochange', 'background_frames': 55, 'signal_frames': 12, 'threshold': 40,
                  'artifact_sensitivity': 50, 'artifact_stable_frames': 3, 'background_adaptation': 100,
                  'corruption_laplacian_threshold': 0.0, 'corruption_gradient_std_threshold': 0.0,
                  'min_area_px': 90}
        path = Path(self.folder.name) / 'old.json'
        path.write_text(json.dumps(legacy), encoding='utf-8')
        with patch.object(app.QFileDialog, 'getOpenFileName', return_value=(str(path), '')):
            window._load_parameters()
        self.assertEqual(window.algorithm_combo.currentData(), 'subsense')
        self.assertEqual(window.settings_values['min_area_px'], 90)
        self.assertEqual(window.settings_values['warmup_frames'], 55)     # LEGACY_WARMUP_KEYS migration
        for key in params.LEGACY_ONLY_KEYS:
            self.assertNotIn(key, window.settings_values)
            self.assertNotIn(key, params.PARAM_SPECS)
        self.assertIn('SuBSENSE', window.event_label.text())


if __name__ == '__main__':
    import unittest
    unittest.main()
