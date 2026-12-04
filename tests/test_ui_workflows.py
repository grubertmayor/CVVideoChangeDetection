import os
import tempfile
import threading
import time
import unittest

from tests import WatchdogTestCase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QEventLoop, QPointF, QSettings, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QMouseEvent, QValidator
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QLabel

from app import DEFAULT_SETTINGS, CaptureWorker, LatestFrameReader, MainWindow


class FakeCapture:
    """Capture fake matching LatestFrameReader's grab()/retrieve() contract."""

    def __init__(self, opened=True, delay=0.001):
        self.opened = opened
        self.delay = delay
        self.released = False
        self.frame = np.full((48, 64, 3), 90, dtype=np.uint8)
        self.first_frame_read = threading.Event()
        self._lock = threading.Lock()
        self._pending_frame = None

    def isOpened(self):
        return self.opened

    def read(self):
        time.sleep(self.delay)
        if not self.opened:
            return False, None
        self.first_frame_read.set()
        return True, self.frame

    def grab(self):
        time.sleep(self.delay)
        if not self.opened:
            return False
        with self._lock:
            self._pending_frame = self.frame
        return True

    def retrieve(self):
        with self._lock:
            frame = self._pending_frame
            self._pending_frame = None
        if frame is None:
            return False, None
        self.first_frame_read.set()
        return True, frame

    def release(self):
        self.released = True

    def get(self, property_id):
        if property_id == cv2.CAP_PROP_FPS:
            return 10.0
        if property_id == cv2.CAP_PROP_FRAME_WIDTH:
            return 64
        if property_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return 48
        return 0.0


class BurstCapture:
    """Sequential fake whose frames are consumed by grab() then retrieve()."""

    def __init__(self, frame_count):
        self.frame_count = frame_count
        self.read_count = 0
        self.released = False
        self.all_frames_consumed = threading.Event()
        self._lock = threading.Lock()
        self._pending_frame = None

    def isOpened(self):
        return True

    def grab(self):
        time.sleep(0.001)
        with self._lock:
            if self.read_count >= self.frame_count:
                return False
            frame = np.full(
                (2, 2, 3),
                self.read_count % 255,
                dtype=np.uint8,
            )
            self._pending_frame = frame
            self.read_count += 1
        return True

    def retrieve(self):
        with self._lock:
            frame = self._pending_frame
            self._pending_frame = None
            consumed = self.read_count
        if frame is None:
            return False, None
        if consumed >= self.frame_count:
            self.all_frames_consumed.set()
        return True, frame

    def read(self):
        if not self.grab():
            return False, None
        return self.retrieve()

    def release(self):
        self.released = True


class FakeCaptureContractTests(WatchdogTestCase):
    def test_fake_capture_retrieve_returns_grabbed_frame(self):
        capture = FakeCapture(delay=0)

        self.assertTrue(capture.grab())
        ret, frame = capture.retrieve()

        self.assertTrue(ret)
        self.assertIs(frame, capture.frame)
        self.assertTrue(capture.first_frame_read.is_set())

    def test_burst_capture_signals_after_last_frame_is_consumed(self):
        capture = BurstCapture(3)

        for _ in range(3):
            self.assertTrue(capture.grab())
            ret, frame = capture.retrieve()
            self.assertTrue(ret)
            self.assertEqual(frame.shape, (2, 2, 3))

        self.assertTrue(capture.all_frames_consumed.is_set())
        self.assertFalse(capture.grab())


class UiWorkflowTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        # Keep persisted UI choices from leaking between tests/runs.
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
        # A worker error must never open a modal dialog and block an event loop.
        self._modal_patchers = [
            patch('app.QMessageBox.' + name)
            for name in ('critical', 'warning', 'information', 'question')
        ]
        for patcher in self._modal_patchers:
            patcher.start()
        self.window = MainWindow(None, None)

    def tearDown(self):
        worker = self.window.worker
        if isinstance(worker, CaptureWorker) and worker.isRunning():
            worker.request('stop')
            self.assertTrue(worker.wait(5000), 'capture worker did not stop')
        self.window.worker = None
        QApplication.processEvents()
        self.window.refresh_timer.stop()
        self.window.close()
        for patcher in self._modal_patchers:
            patcher.stop()
        super().tearDown()

    def test_banner_follows_active_track_ids(self):
        frame = np.full((48, 64, 3), 90, dtype=np.uint8)

        def info(active_ids):
            return {
                'frame_index': 1,
                'total_frames': None,
                'fps': 30.0,
                'nblobs': 0,
                'state': 'ДЕТЕКЦІЯ АКТИВНА',
                'alert_confirmed': bool(active_ids),
                'artifact_suspicious': False,
                'active_ids': active_ids,
            }

        worker = Mock()
        worker.isRunning.return_value = True
        worker.take_latest_frame.side_effect = [
            {'sequence': 1, 'frame': frame, 'info': info([1, 3])},
            {'sequence': 2, 'frame': frame, 'info': info([1])},
            {'sequence': 3, 'frame': frame, 'info': info([])},
        ]
        self.window.worker = worker

        self.window._refresh_frame()
        self.assertEqual(
            self.window.alert_banner.text(),
            'New moving object detected · #1, #3',
        )
        self.assertTrue(self.window.alert_banner.property('alert'))

        self.window._refresh_frame()
        self.assertEqual(
            self.window.alert_banner.text(),
            'New moving object detected · #1',
        )
        self.assertTrue(self.window.alert_banner.property('alert'))

        self.window._refresh_frame()
        self.assertEqual(
            self.window.alert_banner.text(),
            'Monitoring · no confirmed change',
        )
        self.assertFalse(self.window.alert_banner.property('alert'))

    def choose_source(self, source_type):
        self.window.source_type_combo.setCurrentIndex(
            self.window.source_type_combo.findData(source_type)
        )
        self.window.choose_setup_button.click()

    def wait_for_worker(self, worker, stop_when=None, ready_event=None):
        if ready_event is not None:
            # The capture patch must stay active until the worker has really
            # read a frame, so wait for the fake's Event instead of a delay.
            self.assertTrue(ready_event.wait(5), 'capture never read a frame')
        loop = QEventLoop()
        poll = QTimer()
        poll.setInterval(5)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        stop_requested = False

        def check_worker():
            nonlocal stop_requested
            latest = worker.take_latest_frame()
            if (
                stop_when is not None
                and latest is not None
                and stop_when(latest)
                and not stop_requested
            ):
                worker.request('stop')
                stop_requested = True
            if not worker.isRunning():
                loop.quit()

        poll.timeout.connect(check_worker)
        worker.finished.connect(loop.quit)
        poll.start()
        deadline.start(5000)
        if worker.isRunning():
            loop.exec()
        poll.stop()
        deadline.stop()
        if worker.isRunning():
            worker.request('stop')
            self.assertTrue(worker.wait(5000), 'capture worker did not stop')
        QApplication.processEvents()
        return worker.take_latest_frame()

    def wait_for_frame(self, worker, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            latest = worker.take_latest_frame()
            if latest is not None and predicate(latest):
                return latest
            time.sleep(0.001)
        self.fail('expected frame state was not reached')

    def wait_for_status(self, text, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if self.window.status_chip.text() == text:
                return
            time.sleep(0.001)
        self.assertEqual(self.window.status_chip.text(), text)

    def test_webcam_connection_uses_selected_camera_index(self):
        self.choose_source('camera')
        self.window.camera_index.setValue(2)

        with patch.object(self.window, '_start_worker') as start_worker:
            self.window._start_camera(self.window.camera_index.value())

        start_worker.assert_called_once_with('camera', 2, '', None)

    def test_latest_frame_reader_discards_backlogged_frames(self):
        capture = BurstCapture(50)
        reader = LatestFrameReader(capture)
        try:
            self.assertTrue(
                capture.all_frames_consumed.wait(2),
                'reader did not consume the available frames',
            )

            ret, frame, sequence, _, _, _ = reader.read_latest(0, 0, 1)

            self.assertTrue(ret)
            self.assertEqual(sequence, capture.frame_count)
            self.assertEqual(int(frame[0, 0, 0]), (capture.frame_count - 1) % 255)
        finally:
            self.assertTrue(reader.stop())

    def test_fast_processing_preserves_output_size_and_minimum_area(self):
        worker = CaptureWorker('camera', 0, '', {'min_area_px': 400})
        source_frame = np.full((480, 640, 3), 90, dtype=np.uint8)

        processing_frame = worker._prepare_processing_frame(source_frame)
        processing_settings = worker._processing_settings(
            {'min_area_px': 400},
            source_frame,
            processing_frame,
        )
        # Full-resolution display frames are kept separately; blob coordinates
        # are mapped back to source resolution instead of restoring the mask.
        blob = SimpleNamespace(
            minX=10, minY=20, maxX=30, maxY=40, width=20, height=20, id=7
        )
        scaled_blob = worker._scale_blobs([blob], 640, 480, 320, 240)[0]

        self.assertEqual(processing_frame.shape, (240, 320, 3))
        self.assertEqual(processing_settings['min_area_px'], 400)        # processing pixels: never rescaled
        self.assertEqual(source_frame.shape, (480, 640, 3))
        self.assertEqual(
            (scaled_blob.minX, scaled_blob.minY, scaled_blob.maxX, scaled_blob.maxY),
            (20, 40, 60, 80),
        )

    def test_fast_processing_preserves_aspect_ratio_for_wide_sources(self):
        source_frame = np.full((1080, 1920, 3), 90, dtype=np.uint8)

        processing_frame = CaptureWorker._prepare_processing_frame(source_frame, 320)

        self.assertEqual(processing_frame.shape, (180, 320, 3))

    def test_full_detail_mode_keeps_source_resolution(self):
        source_frame = np.full((1080, 1920, 3), 90, dtype=np.uint8)

        processing_frame = CaptureWorker._prepare_processing_frame(source_frame, 0)

        self.assertIs(processing_frame, source_frame)

    def test_processing_detail_selection_updates_session_settings(self):
        self.window.processing_mode_combo.setCurrentIndex(
            self.window.processing_mode_combo.findData(640)
        )

        self.assertEqual(
            self.window.settings_values['processing_max_dimension'],
            640,
        )

    def test_processing_dimension_has_no_generated_sidebar_control(self):
        self.assertNotIn('processing_max_dimension', self.window._param_controls)
        self.assertFalse(self.window.processing_mode_combo.isHidden())

    def test_live_worker_uses_start_form_processing_dimension(self):
        self.choose_source('camera')
        self.window.processing_mode_combo.setCurrentIndex(
            self.window.processing_mode_combo.findData(640)
        )
        original = CaptureWorker._prepare_processing_frame
        capture = FakeCapture(delay=0.001)

        with patch.object(
            CaptureWorker, '_prepare_processing_frame', side_effect=original
        ) as prepare, patch('app.cv2.VideoCapture', return_value=capture):
            self.window._start_camera(0)
            self.wait_for_worker(
                self.window.worker, stop_when=lambda latest: True
            )

        self.assertTrue(
            any(call.args and call.args[1] == 640 for call in prepare.call_args_list)
        )

    def test_video_worker_uses_start_form_processing_dimension(self):
        self.choose_source('video')
        self.window.processing_mode_combo.setCurrentIndex(
            self.window.processing_mode_combo.findData(0)
        )
        original = CaptureWorker._prepare_processing_frame
        capture = FakeCapture(delay=0.001)
        writer = Mock()
        writer.isOpened.return_value = True
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory) / 'processing.avi'
            source.write_bytes(b'video placeholder')
            with patch.object(
                CaptureWorker, '_prepare_processing_frame', side_effect=original
            ) as prepare, patch(
                'app.cv2.VideoCapture', return_value=capture
            ), patch('app.cv2.VideoWriter', return_value=writer):
                self.window._start_video(str(source))
                self.wait_for_worker(
                    self.window.worker, stop_when=lambda latest: True
                )

        self.assertTrue(
            any(call.args and call.args[1] == 0 for call in prepare.call_args_list)
        )
        self.assertFalse(
            any(call.args and call.args[1] == 320 for call in prepare.call_args_list)
        )

    def test_processing_size_label_is_read_only_and_shows_active_size(self):
        label = self.window.processing_size_label
        self.assertIsInstance(label, QLabel)
        self.assertFalse(
            label.textInteractionFlags()
            & Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.window._apply_frame_info(
            {
                'state': 'ПЕРЕГЛЯД НАЖИВО',
                'fps': 10.0,
                'nblobs': 0,
                'total_frames': None,
                'frame_index': 1,
                'artifact_suspicious': False,
                'active_ids': [],
                'processing_size': (640, 360),
            }
        )
        self.assertEqual(label.text(), 'Processing: 640x360')

    def test_all_form_labels_allow_mouse_selection(self):
        labels = [
            label
            for label in self.window.findChildren(QLabel)
            if label.text()
        ]
        selectable = Qt.TextInteractionFlag.TextSelectableByMouse

        self.assertTrue(labels)
        for label in labels:
            with self.subTest(text=label.text()):
                self.assertTrue(label.textInteractionFlags() & selectable)

    def test_drag_across_field_labels_copies_rows_as_one_text(self):
        self.choose_source('camera')
        self.window.show()
        QApplication.processEvents()

        # Pin a stable source label that remains available after selection.
        self.assertTrue(
            any(
                label.text() == 'Camera index'
                for label in self.window.findChildren(QLabel)
            )
        )

        items = self.window._copy_selection_items
        visible = [
            (index, item)
            for index, item in enumerate(items)
            if self.window._copy_item_is_visible(item)
        ]
        self.assertGreaterEqual(len(visible), 2)
        start, start_item = visible[0]
        end, end_item = visible[-1]
        start_position = start_item['label'].mapToGlobal(
            start_item['label'].rect().center()
        )
        end_position = end_item['row'].mapToGlobal(end_item['row'].rect().center())

        def mouse_event(event_type, position, button, buttons):
            return QMouseEvent(
                event_type,
                QPointF(start_item['label'].mapFromGlobal(position)),
                QPointF(position),
                button,
                buttons,
                Qt.KeyboardModifier.NoModifier,
            )

        self.window.eventFilter(
            start_item['label'],
            mouse_event(
                QEvent.Type.MouseButtonPress,
                start_position,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            ),
        )
        self.window.eventFilter(
            start_item['label'],
            mouse_event(
                QEvent.Type.MouseMove,
                end_position,
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
            ),
        )
        self.window.eventFilter(
            start_item['label'],
            mouse_event(
                QEvent.Type.MouseButtonRelease,
                end_position,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
            ),
        )

        expected = '\n'.join(
            '{}: {}'.format(item['label'].text(), item['value_getter']())
            for _, item in visible
        )
        self.assertEqual(QApplication.clipboard().text(), expected)
        self.assertTrue(start_item['row'].property('copySelected'))
        self.assertTrue(end_item['row'].property('copySelected'))

    def test_webcam_can_calibrate_detect_and_stop(self):
        self.choose_source('camera')
        # The algorithm combo only lists online subtractors; this test covers
        # the CVVideoChange calibration path.
        self.window.selected_algorithm = 'cvvideochange'
        original_value = self.window.settings_values['background_frames']
        self.window._setting_changed('background_frames', 2)
        capture = FakeCapture()

        try:
            with patch('app.cv2.VideoCapture', return_value=capture):
                self.window._start_camera(0)
                worker = self.window.worker
                self.window._start_or_cancel_detection()
                latest = self.wait_for_worker(
                    worker,
                    lambda frame: frame['info']['state'] == 'ДЕТЕКЦІЯ АКТИВНА',
                    ready_event=capture.first_frame_read,
                )

            self.assertIsNotNone(latest)
            self.assertEqual(latest['info']['state'], 'ДЕТЕКЦІЯ АКТИВНА')
            self.assertTrue(capture.released)
            self.wait_for_status('STOPPED')
        finally:
            self.window._setting_changed('background_frames', original_value)

    def test_mog2_runs_with_webcam_and_rtsp_sources(self):
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('mog2')
        )
        for source_type in ('camera', 'rtsp'):
            with self.subTest(source_type=source_type):
                self.choose_source(source_type)
                capture = FakeCapture(delay=0.005)
                if source_type == 'camera':
                    capture_patch = patch(
                        'app.cv2.VideoCapture',
                        return_value=capture,
                    )
                else:
                    self.window.rtsp_url.setText(
                        'rtsp://camera.example/live'
                    )
                    capture_patch = patch.object(
                        CaptureWorker,
                        '_open_rtsp_capture',
                        return_value=capture,
                    )

                with capture_patch:
                    if source_type == 'camera':
                        self.window._start_camera(0)
                    else:
                        self.window._start_rtsp()
                    worker = self.window.worker
                    self.assertEqual(worker.algorithm, 'mog2')
                    self.window._start_or_cancel_detection()
                    latest = self.wait_for_worker(
                        worker,
                        lambda frame: (
                            frame['info']['state'] == 'ДЕТЕКЦІЯ АКТИВНА'
                        ),
                        ready_event=capture.first_frame_read,
                    )

                self.assertIsNotNone(latest)
                self.assertEqual(latest['info']['state'], 'ДЕТЕКЦІЯ АКТИВНА')
                self.assertTrue(capture.released)
                self.wait_for_status('STOPPED')

    def test_gsoc_runs_with_webcam_and_rtsp_sources(self):
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('gsoc')
        )
        for source_type in ('camera', 'rtsp'):
            with self.subTest(source_type=source_type):
                self.choose_source(source_type)
                capture = FakeCapture(delay=0.005)
                if source_type == 'camera':
                    capture_patch = patch(
                        'app.cv2.VideoCapture',
                        return_value=capture,
                    )
                else:
                    self.window.rtsp_url.setText(
                        'rtsp://camera.example/live'
                    )
                    capture_patch = patch.object(
                        CaptureWorker,
                        '_open_rtsp_capture',
                        return_value=capture,
                    )

                with capture_patch:
                    if source_type == 'camera':
                        self.window._start_camera(0)
                    else:
                        self.window._start_rtsp()
                    worker = self.window.worker
                    self.assertEqual(worker.algorithm, 'gsoc')
                    self.window._start_or_cancel_detection()
                    latest = self.wait_for_worker(
                        worker,
                        lambda frame: (
                            frame['info']['state'] == 'ДЕТЕКЦІЯ АКТИВНА'
                        ),
                        ready_event=capture.first_frame_read,
                    )

                self.assertIsNotNone(latest)
                self.assertEqual(latest['info']['state'], 'ДЕТЕКЦІЯ АКТИВНА')
                self.assertTrue(capture.released)
                self.wait_for_status('STOPPED')

    def test_background_count_change_is_applied_during_live_detection(self):
        self.choose_source('camera')
        self.window.selected_algorithm = 'cvvideochange'
        original_value = self.window.settings_values['background_frames']
        self.window._setting_changed('background_frames', 2)
        capture = FakeCapture(delay=0.01)
        worker = None
        try:
            with patch('app.cv2.VideoCapture', return_value=capture):
                self.window._start_camera(0)
                worker = self.window.worker
                self.window._start_or_cancel_detection()
                self.assertTrue(
                    capture.first_frame_read.wait(5),
                    'capture never read a frame',
                )
                self.wait_for_frame(
                    worker,
                    lambda frame: frame['info']['state'] == 'ДЕТЕКЦІЯ АКТИВНА',
                )
                frame_index_before_change = worker.take_latest_frame()['info']['frame_index']

                self.window._setting_changed('background_frames', 3)

                self.assertEqual(worker._settings_snapshot()['background_frames'], 3)
                calibration = self.wait_for_frame(
                    worker,
                    lambda frame: frame['info']['state'].startswith('ПРОГРІВАННЯ'),
                )
                self.assertTrue(calibration['info']['state'].endswith('/3'))
                completed = self.wait_for_frame(
                    worker,
                    lambda frame: (
                        frame['info']['state'] == 'ДЕТЕКЦІЯ АКТИВНА'
                        and frame['info']['frame_index'] > frame_index_before_change
                    ),
                )
                self.assertEqual(completed['info']['state'], 'ДЕТЕКЦІЯ АКТИВНА')
                self.assertIs(self.window.worker, worker)

                worker.request('stop')
                self.wait_for_worker(worker)
        finally:
            if worker is not None and worker.isRunning():
                worker.request('stop')
                worker.wait(5000)
            self.window._setting_changed('background_frames', original_value)

    def test_invalid_rtsp_url_is_rejected_and_valid_url_is_retained_after_start(self):
        self.choose_source('rtsp')
        with patch('app.QMessageBox.warning') as warning, patch.object(
            self.window, '_start_worker'
        ) as start_worker:
            self.window.rtsp_url.setText('not-an-rtsp-url')
            self.window._start_rtsp()
            warning.assert_called_once()
            start_worker.assert_not_called()

            url = 'rtsp://viewer:secret@camera.example/live'
            self.window.rtsp_url.setText(url)
            self.window._start_rtsp()

        start_worker.assert_called_once_with(
            'rtsp',
            url,
            '',
            None,
            'tcp',
        )
        self.assertEqual(self.window.rtsp_url.text(), url)

    def test_float_parameters_accept_dot_decimal_and_scientific_notation(self):
        field = self.window.gsoc_noise_removal_background

        self.assertEqual(field.locale().decimalPoint(), '.')
        for text, expected in (
            ('0.0000001', 1e-7),
            ('1e-3', 1e-3),
            ('1e-30', 1e-30),
        ):
            with self.subTest(text=text):
                field.lineEdit().setText(text)
                field.interpretText()
                self.assertEqual(field.value(), expected)

        self.assertEqual(
            field.lineEdit().validator().validate('0,001', 5)[0],
            QValidator.State.Invalid,
        )

    def test_reset_button_restores_parameter_defaults(self):
        self.window.min_area.setValue(87)
        self.window.gsoc_samples.setValue(31)
        self.window.mog2_learning_rate.setValue(0.25)
        self.window.mog2_detect_shadows.setChecked(False)
        self.window.gsoc_motion_compensation.setCurrentIndex(
            self.window.gsoc_motion_compensation.findData(1)
        )
        self.window.processing_mode_combo.setCurrentIndex(
            self.window.processing_mode_combo.findData(640)
        )

        self.window.reset_parameters_button.click()

        for key, default in DEFAULT_SETTINGS.items():
            if key != 'processing_max_dimension':
                with self.subTest(setting=key):
                    self.assertEqual(self.window.settings_values[key], default)
        for key, field in self.window._parameter_controls().items():
            if isinstance(field, QComboBox):
                value = field.currentData()
            elif isinstance(field, QCheckBox):
                value = field.isChecked()
            else:
                value = field.value()
            with self.subTest(control=key):
                self.assertEqual(value, DEFAULT_SETTINGS[key])
        self.assertEqual(self.window.processing_mode_combo.currentData(), 640)

    def test_rtsp_connection_failure_is_shown_without_exposing_credentials(self):
        self.choose_source('rtsp')
        url = 'rtsp://viewer:secret@camera.example/live'
        capture = FakeCapture(opened=False)

        with patch('app.cv2.VideoCapture', return_value=capture), patch(
            'app.QMessageBox.critical'
        ):
            self.window.rtsp_url.setText(url)
            self.window._start_rtsp()
            worker = self.window.worker
            self.wait_for_worker(worker)

        self.assertEqual(self.window.status_chip.text(), 'ERROR')
        self.assertNotIn('secret', self.window.event_label.text())
        self.assertEqual(self.window.source_label.text(), 'IP camera (RTSP)')
        self.assertTrue(capture.released)

    def test_video_uses_default_sibling_output_and_rejects_overwriting_input(self):
        self.choose_source('video')
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory) / 'recording.avi'
            source.write_bytes(b'video placeholder')

            with patch.object(self.window, '_start_worker') as start_worker:
                self.window._start_video(str(source))

            start_worker.assert_called_once_with(
                'video',
                str(source),
                str(source.with_name('recording_detected.avi')),
                None,
            )

            self.window.output_path.setText(str(source))
            self.window.output_path_custom = True
            with patch('app.QMessageBox.warning') as warning, patch.object(
                self.window, '_start_worker'
            ) as start_worker:
                self.window._start_video(str(source))

            warning.assert_called_once()
            start_worker.assert_not_called()

    def test_video_selection_processes_all_frames_and_writes_avi(self):
        self.choose_source('video')
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory) / 'recording.avi'
            writer = cv2.VideoWriter(
                str(source),
                cv2.VideoWriter_fourcc(*'MJPG'),
                10,
                (64, 48),
            )
            if not writer.isOpened():
                writer.release()
                self.skipTest('MJPG video encoding is unavailable.')
            frames = [
                np.full((48, 64, 3), index * 10, dtype=np.uint8)
                for index in range(12)
            ]
            for frame in frames:
                writer.write(frame)
            writer.release()

            old_background_frames = self.window.settings_values['background_frames']
            self.window._setting_changed('background_frames', 4)
            self.window._start_video(str(source))
            worker = self.window.worker
            loop = QEventLoop()
            poll = QTimer()
            poll.setInterval(10)
            poll.timeout.connect(
                lambda: loop.quit() if not worker.isRunning() else None
            )
            deadline = QTimer()
            deadline.setSingleShot(True)
            deadline.timeout.connect(loop.quit)
            worker.finished.connect(loop.quit)
            poll.start()
            deadline.start(15000)
            try:
                with patch('app.QMessageBox.critical'):
                    loop.exec()
                QApplication.processEvents()
            finally:
                poll.stop()
                deadline.stop()
                if worker.isRunning():
                    worker.request('stop')
                    worker.wait(5000)
                self.window._setting_changed('background_frames', old_background_frames)

            output = Path(self.window.output_path.text())
            self.assertFalse(worker.isRunning())
            self.assertTrue(output.is_file())
            self.assertEqual(self.window.status_chip.text(), 'COMPLETE')

            capture = cv2.VideoCapture(str(output))
            self.assertEqual(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), len(frames))
            capture.release()

    def test_mog2_video_selection_processes_all_frames_and_writes_avi(self):
        self.window.source_type_combo.setCurrentIndex(
            self.window.source_type_combo.findData('video')
        )
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('mog2')
        )
        self.window._confirm_selection()
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory) / 'mog2_recording.avi'
            writer = cv2.VideoWriter(
                str(source),
                cv2.VideoWriter_fourcc(*'MJPG'),
                10,
                (64, 48),
            )
            if not writer.isOpened():
                writer.release()
                self.skipTest('MJPG video encoding is unavailable.')
            frames = [
                np.full((48, 64, 3), index * 10, dtype=np.uint8)
                for index in range(12)
            ]
            for frame in frames:
                writer.write(frame)
            writer.release()

            old_background_frames = self.window.settings_values['background_frames']
            self.window._setting_changed('background_frames', 1)
            input_capture = cv2.VideoCapture(str(source))
            counted_capture = Mock(wraps=input_capture)
            # Keep the patch alive until the worker has finished; otherwise
            # it opens the real capture after the patch context exits.
            with patch(
                'app.cv2.VideoCapture',
                return_value=counted_capture,
            ), patch('app.QMessageBox.critical'):
                self.window._start_video(str(source))
                worker = self.window.worker
                self.assertTrue(worker.wait(15000), 'video worker did not finish')
                QApplication.processEvents()
                latest = worker.take_latest_frame()
                self.assertEqual(counted_capture.read.call_count, len(frames) + 1)

            output = Path(self.window.output_path.text())
            self.assertIsNotNone(latest)
            self.assertEqual(worker.algorithm, 'mog2')
            self.assertTrue(output.is_file())
            self.assertEqual(self.window.status_chip.text(), 'COMPLETE')

            capture = cv2.VideoCapture(str(output))
            self.assertEqual(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), len(frames))
            capture.release()
            self.window._setting_changed('background_frames', old_background_frames)

    def test_gsoc_video_selection_processes_all_frames_and_writes_avi(self):
        self.window.source_type_combo.setCurrentIndex(
            self.window.source_type_combo.findData('video')
        )
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('gsoc')
        )
        self.window._confirm_selection()
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory) / 'gsoc_recording.avi'
            writer = cv2.VideoWriter(
                str(source),
                cv2.VideoWriter_fourcc(*'MJPG'),
                10,
                (64, 48),
            )
            if not writer.isOpened():
                writer.release()
                self.skipTest('MJPG video encoding is unavailable.')
            frames = [
                np.full((48, 64, 3), index * 10, dtype=np.uint8)
                for index in range(12)
            ]
            for frame in frames:
                writer.write(frame)
            writer.release()

            input_capture = cv2.VideoCapture(str(source))
            counted_capture = Mock(wraps=input_capture)
            with patch(
                'app.cv2.VideoCapture',
                return_value=counted_capture,
            ), patch('app.QMessageBox.critical'):
                self.window._start_video(str(source))
                worker = self.window.worker
                self.assertTrue(worker.wait(15000), 'video worker did not finish')
                QApplication.processEvents()
                latest = worker.take_latest_frame()
            self.assertEqual(counted_capture.read.call_count, len(frames) + 1)

            output = Path(self.window.output_path.text())
            self.assertIsNotNone(latest)
            self.assertEqual(worker.algorithm, 'gsoc')
            self.assertTrue(output.is_file())
            self.assertEqual(self.window.status_chip.text(), 'COMPLETE')

            capture = cv2.VideoCapture(str(output))
            self.assertEqual(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), len(frames))
            capture.release()

    def test_cancelled_video_picker_does_not_start_processing(self):
        self.choose_source('video')
        with patch(
            'app.QFileDialog.getOpenFileName',
            return_value=('', ''),
        ), patch.object(self.window, '_start_video') as start_video:
            self.window._choose_video()

        start_video.assert_not_called()

    def test_video_output_picker_adds_avi_suffix(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            chosen_path = Path(temporary_directory) / 'annotated'
            with patch(
                'app.QFileDialog.getSaveFileName',
                return_value=(str(chosen_path), 'AVI video (*.avi)'),
            ):
                self.window._choose_output()

        self.assertEqual(
            self.window.output_path.text(),
            str(chosen_path.with_suffix('.avi')),
        )
        self.assertTrue(self.window.output_path_custom)

    def test_detection_and_pause_buttons_send_only_valid_commands(self):
        worker = Mock()
        worker.isRunning.return_value = True
        worker.take_latest_frame.return_value = None
        self.window.worker = worker
        self.window.worker_source_type = 'camera'

        self.window._start_or_cancel_detection()
        worker.request.assert_called_once_with('start_detection')
        self.assertEqual(
            self.window.start_detection_button.text(),
            'Cancel calibration',
        )
        self.window._start_or_cancel_detection()
        self.assertEqual(worker.request.call_args.args, ('cancel_calibration',))
        self.assertEqual(
            self.window.start_detection_button.text(),
            'Enable detection',
        )

        self.window.worker_source_type = 'video'
        self.window._toggle_pause()
        self.assertEqual(worker.request.call_args.args, ('pause',))
        self.assertEqual(
            self.window.pause_button.text(),
            'Resume video processing',
        )
        self.window._toggle_pause()
        self.assertEqual(
            self.window.pause_button.text(),
            'Pause video processing',
        )

    def test_spinbox_wheel_is_ignored(self):
        for spin in (self.window.camera_index, self.window.min_area):
            with self.subTest(field=type(spin).__name__):
                initial_value = spin.value()
                event = Mock()

                spin.wheelEvent(event)

                event.ignore.assert_called_once()
                self.assertEqual(spin.value(), initial_value)

    def test_enter_commits_typed_value_to_running_worker(self):
        self.choose_source('camera')
        self.window.show()
        QApplication.processEvents()
        spin = self.window.min_area
        original_value = spin.value()
        new_value = (
            original_value + 1
            if original_value < spin.maximum()
            else original_value - 1
        )
        worker = Mock()
        worker.isRunning.return_value = True
        worker.take_latest_frame.return_value = None
        self.window.worker = worker
        self.window.worker_source_type = 'camera'
        spin.setFocus()
        spin.lineEdit().selectAll()

        QTest.keyClicks(spin.lineEdit(), str(new_value))
        self.assertEqual(self.window.settings_values['min_area_px'], original_value)
        worker.update_settings.assert_not_called()

        QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Return)

        self.assertEqual(spin.value(), new_value)
        self.assertEqual(self.window.settings_values['min_area_px'], new_value)
        worker.update_settings.assert_called_once()
        self.assertEqual(
            worker.update_settings.call_args.args[0]['min_area_px'],
            new_value,
        )
        spin.setValue(original_value)

    def test_source_error_and_stop_states_survive_worker_completion(self):
        worker = Mock()
        worker.isRunning.return_value = False
        self.window.worker = worker
        self.window.worker_source_type = 'rtsp'
        self.window._last_error = 'Could not open RTSP stream.'
        self.window.event_label.setText(self.window._last_error)
        self.window.start_detection_button.setText('Cancel calibration')

        self.window._worker_finished(worker)

        self.assertEqual(self.window.status_chip.text(), 'ERROR')
        self.assertEqual(
            self.window.start_detection_button.text(),
            'Enable detection',
        )

        self.window._last_error = None
        self.window.event_label.setText('Зупинено')
        self.window._worker_finished(worker)
        self.assertEqual(self.window.status_chip.text(), 'STOPPED')

    def test_stale_worker_finish_does_not_change_current_source_state(self):
        current_worker = Mock()
        current_worker.isRunning.return_value = True
        self.window.worker = current_worker
        self.window.worker_source_type = 'camera'
        self.window.status_chip.setText('CONNECTING')

        self.window._worker_finished(object())

        self.assertEqual(self.window.worker_source_type, 'camera')
        self.assertEqual(self.window.status_chip.text(), 'CONNECTING')

    def test_close_requests_stop_and_keeps_window_open_until_worker_exits(self):
        worker = Mock()
        worker.isRunning.return_value = True
        worker.wait.return_value = False
        self.window.worker = worker
        event = QCloseEvent()

        with patch('app.QMessageBox.warning'):
            self.window.closeEvent(event)

        worker.request.assert_called_once_with('stop')
        self.assertFalse(event.isAccepted())


if __name__ == '__main__':
    unittest.main()
