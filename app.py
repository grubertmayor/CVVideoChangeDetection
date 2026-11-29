import mkl_compat  # noqa: F401  (must precede numpy import)
import argparse
import gc
import json
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

try:
    import winsound
except ImportError:
    winsound = None

os.environ.setdefault(
    'OPENCV_FFMPEG_CAPTURE_OPTIONS',
    'rtsp_transport=tcp;fflags=nobuffer+discardcorrupt+fastseek;flags=low_delay;max_delay=500000;probesize=32768;analyzeduration=0;buffer_size=65536;threads=0',
)

import cv2
import numpy as np
from PySide6.QtCore import (
    QEvent,
    QLocale,
    QSettings,
    QRect,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QImage,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from frame_processor import (
    DEFAULT_GSOC_SETTINGS,
    DEFAULT_MOG2_SETTINGS,
    DEFAULT_OCSORT_SETTINGS,
    DEFAULT_SUBSense_SETTINGS,
    FrameProcessor,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    OCSortTracker,
    SubsenseFrameProcessor,
)


FAST_PROCESSING_MAX_DIMENSION = 320
WATCHDOG_TIMEOUT = 5.0
REFERENCE_FRAME_INTERVAL = 25
DEBUG_PERF = os.environ.get('FRAMEGUARD_DEBUG_PERF', '').strip().lower() in (
    '1', 'true', 'yes', 'on'
)


class ScaledBlob:
    """Lightweight box holder for drawing on the original-resolution frame."""

    __slots__ = ('minX', 'minY', 'maxX', 'maxY', 'width', 'height', 'id')

    def __init__(self, source, scale_x=1.0, scale_y=1.0, track_id=None):
        self.minX = int(source.minX * scale_x)
        self.minY = int(source.minY * scale_y)
        self.maxX = int(source.maxX * scale_x)
        self.maxY = int(source.maxY * scale_y)
        self.width = self.maxX - self.minX
        self.height = self.maxY - self.minY
        self.id = getattr(source, 'id', 0) if track_id is None else track_id


class BoxBlob:
    """Adapter from a confirmed box tuple to the blob-shaped drawing API."""

    __slots__ = ('minX', 'minY', 'maxX', 'maxY', 'width', 'height', 'id')

    def __init__(self, box):
        self.minX, self.minY, self.maxX, self.maxY = (int(value) for value in box[:4])
        self.width = self.maxX - self.minX
        self.height = self.maxY - self.minY
        self.id = 0

DEFAULT_SETTINGS = {
    'background_frames': 100,
    'signal_frames': 10,
    'artifact_sensitivity': 50,
    'artifact_stable_frames': 3,
    'threshold': 40,
    'min_area': 10,
    'background_adaptation': 100,
    'processing_max_dimension': FAST_PROCESSING_MAX_DIMENSION,
    'rtsp_transport': 'tcp',
    'rtsp_open_timeout_s': 5.0,
    'corruption_laplacian_threshold': 0.0,
    'corruption_gradient_std_threshold': 0.0,
    'wind_stabilization': False,
    'morph_open_size': 3,
    'morph_close_size': 11,
    'max_area': 0,
    'fill_ratio': 0.0,
    'tracker_iou_threshold': 0.3,
    'tracker_ioumin_threshold': 0.2,
    'tracker_confirm_n': 3,
    'tracker_confirm_m': 5,
    'tracker_displacement_pct': 10.0,
    'tracker_max_age': 15,
    'tracker_type': 'simple',
    'alert_cooldown_s': 0.1,
}
DEFAULT_SETTINGS.update(DEFAULT_MOG2_SETTINGS)
DEFAULT_SETTINGS.update(DEFAULT_GSOC_SETTINGS)
DEFAULT_SETTINGS.update(DEFAULT_SUBSense_SETTINGS)
DEFAULT_SETTINGS.update(DEFAULT_OCSORT_SETTINGS)


def is_valid_rtsp_url(value):
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or any(character.isspace() for character in candidate):
        return False
    try:
        parsed = urlsplit(candidate)
        parsed.port
    except ValueError:
        return False
    return parsed.scheme.lower() in ('rtsp', 'rtsps') and bool(parsed.hostname)


def mask_rtsp_url(value):
    """Hide credentials before an RTSP URL is shown or logged."""
    text = str(value)
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text
    if parsed.username is None or '@' not in parsed.netloc:
        return text
    credentials = parsed.netloc.rsplit('@', 1)[0]
    masked = '***:***' if ':' in credentials else '***'
    return text.replace(credentials + '@', masked + '@', 1)


def normalize_rtsp_transport(value):
    """Return the single transport selected by the user."""
    transport = str(value or 'tcp').lower()
    return transport if transport in ('tcp', 'udp') else 'tcp'


def rtsp_status(transport, state):
    return 'RTSP · {} · {}'.format(
        normalize_rtsp_transport(transport).upper(), state
    )


def rtsp_connection_error(transport, error_text='', source=''):
    transport = normalize_rtsp_transport(transport)
    hint = (
        'Не вдалося підключитися по TCP. Спробуйте UDP.'
        if transport == 'tcp'
        else 'Не вдалося підключитися по UDP. Спробуйте TCP.'
    )
    lowered = str(error_text).lower()
    if '461' in lowered or 'unsupported transport' in lowered:
        hint += ' Камера не підтримує вибраний транспорт.'
    if source:
        hint += ' URL: {}'.format(mask_rtsp_url(source))
    return hint


def _clamp_rtsp_open_timeout(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 5.0
    return min(30.0, max(1.0, seconds))


def _rtsp_open_timeout_ms(settings):
    return int(round(_clamp_rtsp_open_timeout(
        settings.get('rtsp_open_timeout_s', 5.0)
    ) * 1000.0))


def create_session_directory(root=None):
    screenshot_root = (
        Path(root)
        if root is not None
        else Path(__file__).resolve().parent / 'screenshots'
    )
    screenshot_root.mkdir(parents=True, exist_ok=True)
    existing_numbers = [
        int(match.group(1))
        for path in screenshot_root.iterdir()
        if path.is_dir()
        for match in [re.fullmatch(r'session(\d+)', path.name)]
        if match is not None
    ]
    session_number = max(existing_numbers, default=0) + 1
    while True:
        session_dir = screenshot_root / 'session{}'.format(session_number)
        try:
            session_dir.mkdir()
            return session_dir
        except FileExistsError:
            session_number += 1


class ScreenshotWriter(QThread):
    saved = Signal(int, int)
    errorOccurred = Signal(str)

    def __init__(self, session_dir):
        super().__init__()
        self.session_dir = Path(session_dir)
        self._queue = queue.Queue(maxsize=200)
        self._event_lock = threading.Lock()
        self._next_event_number = 1
        self._stop_enqueued = False

    def enqueue_event(self, frames):
        if not frames:
            return None
        with self._event_lock:
            if self._stop_enqueued:
                raise RuntimeError('Screenshot writer is already shutting down.')
            event_number = self._next_event_number
            self._next_event_number += 1
            try:
                self._queue.put_nowait((event_number, tuple(frames)))
            except queue.Full:
                return None
        return event_number

    def enqueue_frame(self, frame, timestamp):
        with self._event_lock:
            if self._stop_enqueued:
                raise RuntimeError('Screenshot writer is already shutting down.')
            try:
                self._queue.put_nowait(('single', frame, timestamp))
            except queue.Full:
                pass

    def stop_saving(self, timeout=5000):
        with self._event_lock:
            if not self._stop_enqueued:
                self._stop_enqueued = True
                self._queue.put(None)
        return self.wait(timeout)

    def run(self):
        while True:
            event = self._queue.get()
            if event is None:
                self._queue.task_done()
                return

            if event[0] == 'single':
                _, frame, timestamp = event
                path = self.session_dir / 'event_{}.png'.format(timestamp)
                try:
                    saved = cv2.imwrite(str(path), frame)
                except (cv2.error, OSError) as exc:
                    self.errorOccurred.emit(
                        'Could not save event screenshot {}: {}'.format(path, exc)
                    )
                    self._queue.task_done()
                    continue
                if saved:
                    self.saved.emit(0, 1)
                else:
                    self.errorOccurred.emit(
                        'OpenCV could not save event screenshot: {}'.format(path)
                    )
                self._queue.task_done()
                continue

            event_number, frames = event
            saved_count = 0
            for frame_number, frame in enumerate(frames, start=1):
                path = self.session_dir / 'event_{:03d}_frame_{:02d}.png'.format(
                    event_number,
                    frame_number,
                )
                try:
                    saved = cv2.imwrite(str(path), frame)
                except (cv2.error, OSError) as exc:
                    self.errorOccurred.emit(
                        'Could not save event screenshot {}: {}'.format(path, exc)
                    )
                    continue
                if not saved:
                    self.errorOccurred.emit(
                        'OpenCV could not save event screenshot: {}'.format(path)
                    )
                    continue
                saved_count += 1

            if saved_count:
                self.saved.emit(event_number, saved_count)
            self._queue.task_done()


class EventScreenshotCapture:
    def __init__(self, writer, frame_interval=5):
        self.writer = writer
        self.frame_interval = frame_interval
        self._counter = 0

    def update(self, frame, detected, alert_confirmed):
        if not detected or not alert_confirmed:
            self._counter = 0
            return None
        self._counter += 1
        if self._counter % self.frame_interval == 0:
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            self.writer.enqueue_frame(frame.copy(), timestamp)
        return None

    def finish(self):
        self._counter = 0


class LatestFrameReader:
    """Non-blocking frame grabber using grab()/retrieve() to minimize latency.
    Optionally drops frames to always process the latest one."""
    def __init__(self, capture, drop_stale=True):
        self.capture = capture
        self._condition = threading.Condition()
        self._stop_event = threading.Event()
        self._latest_frame = None
        self._frame_sequence = 0
        self._generation = 0
        self._failure_count = 0
        self._error = None
        self._stopped = False
        self.last_read_ms = 0.0
        self._drop_stale = drop_stale
        self._latest_captured_at = 0.0
        self._last_processed_sequence = 0
        self._last_display_sequence = 0
        self._dropped_frames = 0
        self._dropped_display_frames = 0
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _read_loop(self):
        try:
            while not self._stop_event.is_set():
                _t0 = time.perf_counter()
                try:
                    # Non-blocking grab - fills internal buffer
                    grabbed = self.capture.grab()
                    if grabbed:
                        # Only retrieve when we need it - keeps buffer empty
                        ret, frame = self.capture.retrieve()
                        error = None
                    else:
                        ret, frame = False, None
                        error = None
                except cv2.error as exc:
                    ret, frame = False, None
                    error = exc
                captured_at = time.perf_counter() if ret else 0.0
                self.last_read_ms = (time.perf_counter() - _t0) * 1000.0

                with self._condition:
                    self._generation += 1
                    if ret:
                        if (
                            self._latest_frame is not None
                            and self._frame_sequence > self._last_processed_sequence
                        ):
                            self._dropped_frames += 1
                        if (
                            self._latest_frame is not None
                            and self._frame_sequence > self._last_display_sequence
                        ):
                            self._dropped_display_frames += 1
                        self._frame_sequence += 1
                        self._latest_frame = frame
                        self._latest_captured_at = captured_at
                        self._failure_count = 0
                        self._error = None
                    else:
                        self._failure_count += 1
                        self._error = error
                    self._condition.notify_all()

                if not ret:
                    self._stop_event.wait(0.01)  # Faster retry
        finally:
            with self._condition:
                self._stopped = True
                self._condition.notify_all()

    def read_latest(self, last_sequence, last_generation, timeout):
        with self._condition:
            if self._generation <= last_generation and not self._stopped:
                self._condition.wait_for(
                    lambda: self._generation > last_generation or self._stopped,
                    timeout,
                )
            if self._frame_sequence > last_sequence:
                self._last_processed_sequence = self._frame_sequence
                return (
                    True,
                    self._latest_frame,
                    self._frame_sequence,
                    self._generation,
                    self._failure_count,
                    self._error,
                )
            return (
                False,
                None,
                last_sequence,
                self._generation,
                self._failure_count,
                self._error,
            )

    def read_latest_detailed(self, last_sequence, last_generation, timeout):
        """Read the newest frame with its reader-thread capture timestamp."""
        ret, frame, sequence, generation, failures, error = self.read_latest(
            last_sequence, last_generation, timeout
        )
        with self._condition:
            return {
                'ret': ret,
                'frame': frame,
                'sequence': sequence,
                'generation': generation,
                'failure_count': failures,
                'error': error,
                'captured_at': self._latest_captured_at if ret else 0.0,
                'dropped_frames': self._dropped_frames,
                'dropped_display_frames': self._dropped_display_frames,
            }

    def read_display(self, last_sequence=0):
        """Return the newest full-res frame for display without blocking."""
        with self._condition:
            if (
                self._latest_frame is not None
                and self._frame_sequence > last_sequence
            ):
                self._last_display_sequence = self._frame_sequence
                return {
                    'sequence': self._frame_sequence,
                    'frame': self._latest_frame,
                    'captured_at': self._latest_captured_at,
                    'generation': self._generation,
                    'dropped_frames': self._dropped_frames,
                    'display_dropped_frames': self._dropped_display_frames,
                }
        return None

    def stop(self, timeout=5.0):
        self._stop_event.set()
        with self._condition:
            self._condition.notify_all()
        self._thread.join(timeout)
        if self._thread.is_alive():
            self.capture.release()
            self._thread.join(1.0)
        return not self._thread.is_alive()


class CaptureWorker(QThread):
    statusChanged = Signal(str)
    errorOccurred = Signal(str)
    alertRaised = Signal(str)

    def __init__(
        self,
        source_type,
        source,
        output_path,
        settings,
        output_fps=None,
        screenshot_writer=None,
        algorithm='cvvideochange',
        rtsp_transport='tcp',
        ignore_regions=None,
    ):
        super().__init__()
        self.source_type = source_type
        self.algorithm = algorithm
        self.source = source
        self.output_path = output_path
        self.output_fps = output_fps
        self.screenshot_writer = screenshot_writer
        self.rtsp_transport = normalize_rtsp_transport(rtsp_transport)
        self._active_rtsp_transport = None
        self.ignore_regions = ignore_regions if ignore_regions is not None else []
        self._previous_gray = None
        self._screenshot_capture = (
            EventScreenshotCapture(screenshot_writer)
            if source_type in ('camera', 'rtsp') and screenshot_writer is not None
            else None
        )
        self._settings_lock = threading.Lock()
        self._settings = dict(settings)
        self._settings_version = 0
        self._frame_lock = threading.Lock()
        self._latest_frame = None
        self._reader = None
        self._last_display_sequence = 0
        self._metrics_lock = threading.Lock()
        self._metrics = {
            'processing_fps': 0.0,
            'dropped_frames': 0,
            'alert_latency_ms': 0.0,
            'stage_timings': {},
            'capture_sequence': 0,
            'captured_at': 0.0,
        }
        self._processing_buffer = None
        self._display_buffer = None
        self._overlay_lock = threading.Lock()
        self._overlay = {
            'boxes': [],
            'sequence': 0,
            'captured_at': 0.0,
        }
        self._commands = queue.Queue()
        self._stop_event = threading.Event()
        self._capture = None
        self._writer = None
        self._paused = False

    def update_settings(self, settings):
        with self._settings_lock:
            updated = dict(settings)
            if updated == self._settings:
                return
            self._settings = updated
            self._settings_version += 1

    def settings_version(self):
        """Return the monotonically increasing settings revision."""
        with self._settings_lock:
            return self._settings_version

    def settings_revision(self):
        """Return a matching ``(version, settings)`` pair atomically."""
        with self._settings_lock:
            return self._settings_version, dict(self._settings)

    def _log_perf(self, frame_index, read_ms, timings, total_ms):
        if not DEBUG_PERF:
            return
        print(
            '[PERF] #{:04d} | read {:.1f} | blur {:.1f} | apply {:.1f} | morph {:.1f} | blobs {:.1f} | filter {:.1f} | track {:.1f} | mask {:.1f} | total {:.1f} ms'.format(
                frame_index,
                read_ms,
                timings.get('blur', 0.0),
                timings.get('apply', 0.0),
                timings.get('morph', 0.0),
                timings.get('blobs', 0.0),
                timings.get('filter', 0.0),
                timings.get('track', 0.0),
                timings.get('mask', 0.0),
                total_ms,
            )
        )

    def request(self, command):
        if command == 'stop':
            self._stop_event.set()
        else:
            self._commands.put(command)

    def take_latest_frame(self):
        with self._frame_lock:
            return self._latest_frame

    def take_display_frame(self):
        reader = self._reader
        if reader is None:
            return None
        display = reader.read_display(self._last_display_sequence)
        if display is not None:
            self._last_display_sequence = display['sequence']
        return display

    def take_overlay(self):
        with self._overlay_lock:
            return dict(self._overlay)

    def take_metrics(self):
        with self._metrics_lock:
            return dict(self._metrics)

    def publish_processing_result(
        self,
        result,
        capture_info,
        processing_fps,
        alert_latency_ms=None,
        overlay_boxes=None,
    ):
        boxes = result.get('confirmed_boxes', []) if overlay_boxes is None else overlay_boxes
        with self._overlay_lock:
            self._overlay = {
                'boxes': [tuple(box) for box in boxes],
                'sequence': int(capture_info.get('sequence', 0)),
                'captured_at': float(capture_info.get('captured_at', 0.0)),
            }
        with self._metrics_lock:
            self._metrics['processing_fps'] = float(processing_fps)
            self._metrics['stage_timings'] = dict(result.get('timings') or {})
            self._metrics['capture_sequence'] = int(capture_info.get('sequence', 0))
            self._metrics['captured_at'] = float(capture_info.get('captured_at', 0.0))
            self._metrics['dropped_frames'] = int(
                capture_info.get('dropped_frames', self._metrics['dropped_frames'])
            )
            if alert_latency_ms is not None:
                self._metrics['alert_latency_ms'] = max(0.0, float(alert_latency_ms))

    def _settings_snapshot(self):
        with self._settings_lock:
            return dict(self._settings)

    def _publish_frame(self, frame, info):
        with self._frame_lock:
            previous_sequence = (
                0 if self._latest_frame is None else self._latest_frame['sequence']
            )
            self._latest_frame = {
                'sequence': previous_sequence + 1,
                'frame': frame,
                'info': info,
            }

    @staticmethod
    def _is_frame_corrupted(frame, laplacian_threshold, gradient_std_threshold):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        laplacian_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        gradient_std = float(np.std(gray))
        if laplacian_var < laplacian_threshold:
            return True, 'low sharpness (laplacian {:.1f})'.format(laplacian_var)
        if gradient_std < gradient_std_threshold:
            return True, 'gradient loss (std {:.1f})'.format(gradient_std)
        return False, None

    def _drain_commands(self, processor):
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                break

            if command == 'start_detection':
                if self.algorithm in ('mog2', 'gsoc', 'subsense'):
                    processor.start_detection()
                    self.statusChanged.emit('Detection active')
                else:
                    settings = self._settings_snapshot()
                    processor.start_calibration(settings['background_frames'])
                    self.statusChanged.emit('Calibrating background')
            elif command == 'cancel_calibration':
                processor.cancel_calibration()
                processor.detection_enabled = False
                self.statusChanged.emit('Background setup cancelled')
            elif command == 'disable_detection':
                processor.cancel_calibration()
                processor.detection_enabled = False
                processor.reset_alerts()
                self.statusChanged.emit('Detection disabled')
            elif command == 'merge':
                processor.merge_requested = True
            elif command == 'pause':
                self._paused = not self._paused
                self.statusChanged.emit('Paused' if self._paused else 'Processing')

    def run(self):
        gc.disable()
        try:
            if self.source_type in ('camera', 'rtsp'):
                self._run_live_source()
            else:
                self._run_video()
        except Exception as exc:
            self.errorOccurred.emit(str(exc))
        finally:
            gc.enable()
            if self._screenshot_capture is not None:
                self._screenshot_capture.finish()
            if self._capture is not None:
                self._capture.release()
            if self._writer is not None:
                self._writer.release()
            if self._stop_event.is_set():
                if self.source_type == 'video':
                    self.statusChanged.emit('Stopped · partial video saved')
                else:
                    self.statusChanged.emit('Stopped')

    @staticmethod
    def _rtsp_capture_options(transport):
        transport = normalize_rtsp_transport(transport)
        return (
            'rtsp_transport={};'
            'fflags=nobuffer+discardcorrupt+fastseek+flush_packets+skip_initial_bytes;'
            'flags=low_delay;'
            'max_delay=200000;'
            'probesize=32768;'
            'analyzeduration=0;'
            'buffer_size=65536;'
            'threads=0;'
            'stimeout=5000000;'
            'rw_timeout=5000000;'
            'rtsp_flags=filter_src;'
            'rtp_reorder_queue_size=0;'
            'skip_initial_bytes=1024'
        ).format(transport)

    @staticmethod
    def _rtsp_gstreamer_options(transport):
        """GStreamer pipelines use the same user-selected transport only."""
        return 'protocols={}'.format(normalize_rtsp_transport(transport))

    def _open_rtsp_once(self, transport, timeout_ms):
        os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = self._rtsp_capture_options(
            transport
        )
        parameters = []
        if hasattr(cv2, 'CAP_PROP_OPEN_TIMEOUT_MSEC'):
            parameters.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, timeout_ms))
        if hasattr(cv2, 'CAP_PROP_READ_TIMEOUT_MSEC'):
            parameters.extend((cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000))
        capture = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG, parameters)
        if capture is not None and capture.isOpened():
            if hasattr(cv2, 'CAP_PROP_BUFFERSIZE'):
                capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            return capture
        if capture is not None:
            capture.release()
        return None

    def _open_rtsp_capture(self):
        transport = normalize_rtsp_transport(self.rtsp_transport)
        self._rtsp_transport = transport
        self._active_rtsp_transport = transport
        self.statusChanged.emit(rtsp_status(transport, 'connecting'))
        timeout_ms = _rtsp_open_timeout_ms(self._settings_snapshot())
        error_text = ''
        try:
            capture = self._open_rtsp_once(transport, timeout_ms)
        except (cv2.error, OSError) as error:
            error_text = str(error)
            capture = None
        if capture is not None:
            self.statusChanged.emit(rtsp_status(transport, 'connected'))
            return capture
        self.statusChanged.emit(rtsp_status(transport, 'connection failed'))
        raise RuntimeError(
            rtsp_connection_error(transport, error_text, self.source)
        )

    def _create_processor(self, settings):
        if self.algorithm == 'mog2':
            return MOG2FrameProcessor(settings)
        if self.algorithm == 'gsoc':
            return GSOCFrameProcessor(settings)
        if self.algorithm == 'subsense':
            return SubsenseFrameProcessor(settings)
        return FrameProcessor(settings)

    @staticmethod
    def _prepare_processing_frame(
        frame,
        max_dimension=FAST_PROCESSING_MAX_DIMENSION,
    ):
        height, width = frame.shape[:2]
        longest_side = max(height, width)
        if max_dimension <= 0 or longest_side <= max_dimension:
            return frame

        scale = max_dimension / longest_side
        size = (
            max(1, round(width * scale)),
            max(1, round(height * scale)),
        )
        return cv2.resize(frame, size, interpolation=cv2.INTER_AREA)

    def _stabilize_frame(self, frame, enabled):
        if not enabled:
            self._previous_gray = None
            return frame
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = np.float32(gray)
        if self._previous_gray is None or self._previous_gray.shape != gray.shape:
            self._previous_gray = gray
            return frame
        try:
            (dx, dy), response = cv2.phaseCorrelate(self._previous_gray, gray)
        except cv2.error:
            self._previous_gray = gray
            return frame
        self._previous_gray = gray
        max_shift = 10.0
        if (
            response > 0.1
            and abs(dx) <= max_shift
            and abs(dy) <= max_shift
            and (abs(dx) >= 1.0 or abs(dy) >= 1.0)
        ):
            h, w = frame.shape[:2]
            M = np.float32([[1, 0, -dx], [0, 1, -dy]])
            frame = cv2.warpAffine(
                frame, M, (w, h), borderMode=cv2.BORDER_REPLICATE
            )
        return frame

    def _apply_ignore_mask(self, processing_frame, source_frame):
        regions = list(self.ignore_regions)
        if not regions:
            return processing_frame
        h, w = processing_frame.shape[:2]
        src_h, src_w = source_frame.shape[:2]
        if src_w <= 0 or src_h <= 0:
            return processing_frame
        sx = w / src_w
        sy = h / src_h
        for x1, y1, x2, y2 in regions:
            rx1 = max(0, int(x1 * sx))
            ry1 = max(0, int(y1 * sy))
            rx2 = min(w, int(x2 * sx))
            ry2 = min(h, int(y2 * sy))
            if rx2 > rx1 and ry2 > ry1:
                processing_frame[ry1:ry2, rx1:rx2] = 0
        return processing_frame

    def _restore_ignore_regions(self, frame, original_frame, source_frame):
        regions = list(self.ignore_regions)
        if not regions:
            return frame
        h, w = frame.shape[:2]
        src_h, src_w = source_frame.shape[:2]
        if src_w <= 0 or src_h <= 0:
            return frame
        sx = w / src_w
        sy = h / src_h
        for x1, y1, x2, y2 in regions:
            rx1 = max(0, int(x1 * sx))
            ry1 = max(0, int(y1 * sy))
            rx2 = min(w, int(x2 * sx))
            ry2 = min(h, int(y2 * sy))
            if rx2 > rx1 and ry2 > ry1:
                frame[ry1:ry2, rx1:rx2] = original_frame[ry1:ry2, rx1:rx2]
        return frame

    @staticmethod
    def _processing_settings(settings, source_frame, processing_frame):
        min_area = settings['min_area']
        if min_area <= 0:
            return settings
        if source_frame.shape[:2] == processing_frame.shape[:2]:
            return settings
        processing_settings = dict(settings)
        source_area = source_frame.shape[0] * source_frame.shape[1]
        processing_area = processing_frame.shape[0] * processing_frame.shape[1]
        processing_settings['min_area'] = max(
            1,
            round(min_area * processing_area / source_area),
        )
        return processing_settings

    @staticmethod
    def _reusable_buffer(buffer, frame):
        if (
            buffer is None
            or buffer.shape != frame.shape
            or buffer.dtype != frame.dtype
        ):
            buffer = np.empty_like(frame)
        np.copyto(buffer, frame)
        return buffer

    def _processing_frame_for(self, frame, max_dimension):
        prepared = self._prepare_processing_frame(frame, max_dimension)
        if prepared is frame:
            self._processing_buffer = self._reusable_buffer(
                self._processing_buffer, frame
            )
            return self._processing_buffer
        return prepared

    def _display_frame_for(self, frame):
        self._display_buffer = self._reusable_buffer(self._display_buffer, frame)
        return self._display_buffer

    @staticmethod
    def _scale_blobs(blobs, src_width, src_height, dst_width, dst_height):
        """Scale blob coordinates from processing resolution to source resolution."""
        if src_width == dst_width and src_height == dst_height:
            return blobs
        scale_x = src_width / dst_width
        scale_y = src_height / dst_height
        return [
            ScaledBlob(blob, scale_x, scale_y)
            for blob in blobs
        ]

    @staticmethod
    def _boxes_as_blobs(boxes):
        """Represent confirmed boxes in the shape expected by _scale_blobs."""
        return [BoxBlob(box) for box in boxes]

    @staticmethod
    def _draw_blobs_on_frame(frame, blobs, color=(100, 255, 100), thickness=2):
        """Draw blob rectangles on frame."""
        for blob in blobs:
            cv2.rectangle(frame, (blob.minX, blob.minY), (blob.maxX, blob.maxY), color, thickness)
        return frame

    def _run_live_source(self):
        is_rtsp = self.source_type == 'rtsp'
        self.statusChanged.emit(
            rtsp_status(self.rtsp_transport, 'connecting')
            if is_rtsp
            else 'Connecting to camera'
        )
        self._capture = (
            self._open_rtsp_capture()
            if is_rtsp
            else cv2.VideoCapture(self.source)
        )
        if not self._capture.isOpened():
            if is_rtsp:
                raise RuntimeError(
                    'Could not open RTSP stream. Check the URL, camera credentials, '
                    'network connection, and OpenCV FFmpeg support.'
                )
            raise RuntimeError('Could not open webcam {}.'.format(self.source))

        processor = self._create_processor(self._settings_snapshot())
        self.statusChanged.emit(
            rtsp_status(self._active_rtsp_transport, 'connected')
            if is_rtsp and self._active_rtsp_transport
            else 'Live preview'
        )
        frame_index = 0
        last_frame_time = time.perf_counter()
        smoothed_fps = 0.0
        signal_lost = False
        reader = LatestFrameReader(self._capture)
        self._reader = reader
        last_sequence = 0
        last_generation = 0
        last_good_frame_time = time.perf_counter()
        frames_since_good = 0
        last_settings_version = -1
        try:
            while not self._stop_event.is_set():
                self._drain_commands(processor)
                settings_version, settings = self.settings_revision()
                background_frames_changed = (
                    self.algorithm not in ('mog2', 'gsoc')
                    and settings['background_frames']
                    != processor.settings.get('background_frames')
                )
                if (
                    background_frames_changed
                    and (processor.calibration_active or processor.detection_enabled)
                ):
                    processor.start_calibration(settings['background_frames'])

                frame_details = reader.read_latest_detailed(
                    last_sequence, last_generation, 0.1
                )
                ret = frame_details['ret']
                frame = frame_details['frame']
                last_sequence = frame_details['sequence']
                last_generation = frame_details['generation']
                failure_count = frame_details['failure_count']
                read_error = frame_details['error']
                now = time.perf_counter()
                if not ret:
                    frames_since_good += 1
                    if failure_count == 0:
                        continue
                    if self._screenshot_capture is not None:
                        self._screenshot_capture.finish()
                    if not signal_lost:
                        self.statusChanged.emit(
                            rtsp_status(
                                self._active_rtsp_transport or self.rtsp_transport,
                                'stream lost',
                            )
                            if is_rtsp
                            else 'Camera signal lost · retrying'
                        )
                        signal_lost = True
                    # Keep the previous tracker state (and banner ids) while the
                    # signal is down. State is cleared only on reconnect.
                    if read_error is not None and not is_rtsp:
                        raise RuntimeError(
                            'Could not read from webcam {}: {}'.format(
                                self.source,
                                read_error,
                            )
                        ) from read_error
                    should_reconnect = (
                        frames_since_good >= REFERENCE_FRAME_INTERVAL
                        or (now - last_good_frame_time) >= WATCHDOG_TIMEOUT
                    )
                    if should_reconnect:
                        if not reader.stop():
                            raise RuntimeError('Could not stop the reader thread.')
                        self._capture.release()
                        time.sleep(0.5)
                        if self._stop_event.is_set():
                            break
                        if is_rtsp:
                            self._capture = self._open_rtsp_capture()
                        else:
                            self._capture = cv2.VideoCapture(self.source)
                        if not self._capture.isOpened():
                            raise RuntimeError('Could not reopen video source.')
                        reader = LatestFrameReader(self._capture)
                        self._reader = reader
                        self._last_display_sequence = 0
                        last_sequence = 0
                        last_generation = 0
                        last_good_frame_time = time.perf_counter()
                        frames_since_good = 0
                        signal_lost = False
                        processor.reset_alerts()
                    continue

                frames_since_good = 0
                last_good_frame_time = now

                if (
                    not isinstance(frame, np.ndarray)
                    or frame.dtype != np.uint8
                    or frame.ndim != 3
                    or frame.shape[2] != 3
                    or frame.size == 0
                ):
                    if self._screenshot_capture is not None:
                        self._screenshot_capture.finish()
                    # Skip the invalid frame without aging or clearing tracks.
                    continue

                if signal_lost:
                    self.statusChanged.emit(
                        rtsp_status(self._active_rtsp_transport, 'restored')
                        if is_rtsp and self._active_rtsp_transport
                        else 'RTSP stream restored'
                        if is_rtsp
                        else 'Camera signal restored'
                    )
                    signal_lost = False

                # Process a reusable buffer; the reader frame stays untouched
                # for immediate display in the UI thread.
                processing_frame = self._processing_frame_for(
                    frame,
                    settings['processing_max_dimension'],
                )
                processing_frame = self._stabilize_frame(
                    processing_frame, settings.get('wind_stabilization', False)
                )
                processing_frame = self._apply_ignore_mask(processing_frame, frame)

                # Only update processor settings when the settings revision changed
                if settings_version != last_settings_version:
                    processor.update_settings(
                        self._processing_settings(settings, frame, processing_frame)
                    )
                    last_settings_version = settings_version

                # Corruption check on processing resolution (after resize)
                laplacian_threshold = settings.get(
                    'corruption_laplacian_threshold', 0.0
                )
                gradient_std_threshold = settings.get(
                    'corruption_gradient_std_threshold', 0.0
                )
                if laplacian_threshold > 0 or gradient_std_threshold > 0:
                    corrupted, corruption_reason = self._is_frame_corrupted(
                        processing_frame,
                        laplacian_threshold,
                        gradient_std_threshold,
                    )
                    if corrupted:
                        if self._screenshot_capture is not None:
                            self._screenshot_capture.finish()
                        self.statusChanged.emit(
                            'Corrupted frame skipped · {}'.format(corruption_reason)
                        )
                        output = frame
                        info = {
                            'frame_index': frame_index,
                            'total_frames': None,
                            'fps': smoothed_fps,
                            'nblobs': 0,
                            'state': 'CORRUPTED FRAME',
                            'alert_confirmed': bool(processor.active_ids),
                            'artifact_suspicious': True,
                            'active_ids': list(processor.active_ids),
                            'metrics': self.take_metrics(),
                        }
                        self._publish_frame(output, info)
                        frame_index += 1
                        now = time.perf_counter()
                        elapsed = max(now - last_frame_time, 1e-6)
                        instantaneous_fps = 1.0 / elapsed
                        smoothed_fps = (
                            instantaneous_fps
                            if smoothed_fps == 0
                            else 0.9 * smoothed_fps + 0.1 * instantaneous_fps
                        )
                        last_frame_time = now
                        continue

                _t0 = time.perf_counter()
                result = processor.process_frame(
                    processing_frame,
                    use_artifact_filter=True,
                    frame_idx=frame_index,
                )
                _t1 = time.perf_counter()
                if frame_index % 5 == 0 and 'timings' in result:
                    self._log_perf(
                        frame_index,
                        reader.last_read_ms,
                        result['timings'],
                        (_t1 - _t0) * 1000.0,
                    )
                # Draw boxes on a reusable ORIGINAL-resolution buffer.
                display_frame = self._display_frame_for(frame)
                # Scale blobs from processing resolution to original
                proc_h, proc_w = processing_frame.shape[:2]
                orig_h, orig_w = frame.shape[:2]
                scaled_blobs = self._scale_blobs(
                    self._boxes_as_blobs(result.get('confirmed_boxes', [])),
                    orig_w,
                    orig_h,
                    proc_w,
                    proc_h,
                )
                display_frame = self._draw_blobs_on_frame(display_frame, scaled_blobs)
                overlay_boxes = [
                    (blob.minX, blob.minY, blob.maxX, blob.maxY)
                    for blob in scaled_blobs
                ]
                frame_index += 1
                if frame_index % 500 == 0:
                    gc.collect()
                now = time.perf_counter()
                elapsed = max(now - last_frame_time, 1e-6)
                instantaneous_fps = 1.0 / elapsed
                smoothed_fps = (
                    instantaneous_fps
                    if smoothed_fps == 0
                    else 0.9 * smoothed_fps + 0.1 * instantaneous_fps
                )
                last_frame_time = now
                alert_latency_ms = None
                if result.get('new_tracks') and frame_details['captured_at']:
                    alert_latency_ms = (
                        time.perf_counter() - frame_details['captured_at']
                    ) * 1000.0
                self.publish_processing_result(
                    result,
                    frame_details,
                    smoothed_fps,
                    alert_latency_ms,
                    overlay_boxes=overlay_boxes,
                )
                info = self._frame_info(
                    result, frame_index, None, smoothed_fps, self.take_metrics()
                )
                self._publish_frame(display_frame, info)
                if self._screenshot_capture is not None:
                    self._screenshot_capture.update(
                        display_frame,
                        result['detected'],
                        result['alert_confirmed'],
                    )
                for track_id in result.get('new_tracks', []):
                    self.alertRaised.emit(
                        'New moving object detected (#{})'.format(track_id)
                    )
        finally:
            if not reader.stop():
                raise RuntimeError('Could not stop the live video reader thread.')
            self._reader = None

    def _run_video(self):
        self.statusChanged.emit('Opening video')
        self._reader = None
        self._capture = cv2.VideoCapture(str(self.source))
        if not self._capture.isOpened():
            raise RuntimeError('Could not open video file: {}'.format(self.source))

        settings = self._settings_snapshot()
        processor = self._create_processor(settings)
        total_frames = int(self._capture.get(cv2.CAP_PROP_FRAME_COUNT))
        is_online_subtractor = self.algorithm in ('mog2', 'gsoc', 'subsense')
        if is_online_subtractor:
            processor.start_detection()
        else:
            target_count = settings['background_frames']
            if total_frames > 0:
                target_count = min(target_count, total_frames)
            sample_count = min(target_count, 100)
            sample_indices = set(
                np.linspace(0, target_count - 1, sample_count, dtype=int).tolist()
            )
            frame_sum = None
            samples = []
            frames_read = 0
            self.statusChanged.emit(
                'Building background · 0/{}'.format(target_count)
            )

            while frames_read < target_count and not self._stop_event.is_set():
                ret, frame = self._capture.read()
                if not ret:
                    break
                self._validate_frame(frame)
                processing_frame = self._prepare_processing_frame(
                    frame,
                    settings['processing_max_dimension'],
                )
                processing_frame = self._stabilize_frame(
                    processing_frame, settings.get('wind_stabilization', False)
                )
                gray = cv2.cvtColor(processing_frame, cv2.COLOR_BGR2GRAY)
                if frame_sum is None:
                    frame_sum = np.zeros(gray.shape, dtype=np.float32)
                frame_sum += gray
                if frames_read in sample_indices:
                    samples.append(gray.copy())
                frames_read += 1
                if frames_read % 10 == 0 or frames_read == target_count:
                    self.statusChanged.emit(
                        'Building background · {}/{}'.format(
                            frames_read,
                            target_count,
                        )
                    )

            if self._stop_event.is_set():
                return
            if frames_read == 0 or frame_sum is None:
                raise RuntimeError('The selected video contains no readable frames.')
            processor.initialize_background(frame_sum, samples, frames_read)
            if not self._capture.set(cv2.CAP_PROP_POS_FRAMES, 0):
                raise RuntimeError(
                    'Could not rewind the video after background setup.'
                )

        source_fps = self._capture.get(cv2.CAP_PROP_FPS)
        video_fps = self.output_fps or (source_fps if source_fps > 0 else 30.0)
        if video_fps <= 0:
            raise ValueError('Output frame rate must be greater than zero.')
        output_path = Path(self.output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fourcc = cv2.VideoWriter_fourcc(*'MJPG')
        width = int(self._capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(self._capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        self._writer = cv2.VideoWriter(
            str(output_path),
            fourcc,
            video_fps,
            (width, height),
        )
        if not self._writer.isOpened():
            raise RuntimeError('Could not create output video: {}'.format(output_path))

        self.statusChanged.emit('Processing video')
        frame_index = 0
        last_frame_time = time.perf_counter()
        smoothed_fps = 0.0
        last_settings_version = -1
        while not self._stop_event.is_set():
            self._drain_commands(processor)
            while self._paused and not self._stop_event.is_set():
                self._drain_commands(processor)
                time.sleep(0.02)
            if self._stop_event.is_set():
                break

            _read_t0 = time.perf_counter()
            ret, frame = self._capture.read()
            captured_at = time.perf_counter() if ret else 0.0
            read_ms = (time.perf_counter() - _read_t0) * 1000.0
            if not ret:
                break
            self._validate_frame(frame)
            settings_version, settings = self.settings_revision()

            # Process a reusable buffer and keep the source frame intact.
            processing_frame = self._processing_frame_for(
                frame, FAST_PROCESSING_MAX_DIMENSION
            )
            processing_frame = self._stabilize_frame(
                processing_frame, settings.get('wind_stabilization', False)
            )
            processing_frame = self._apply_ignore_mask(processing_frame, frame)

            # Only update processor settings when the settings revision changed
            if settings_version != last_settings_version:
                processor.update_settings(
                    self._processing_settings(settings, frame, processing_frame)
                )
                last_settings_version = settings_version

            _t0 = time.perf_counter()
            result = processor.process_frame(processing_frame, frame_idx=frame_index)
            _t1 = time.perf_counter()
            if frame_index % 5 == 0 and 'timings' in result:
                self._log_perf(
                    frame_index,
                    read_ms,
                    result['timings'],
                    (_t1 - _t0) * 1000.0,
                )
            # Draw boxes on a reusable ORIGINAL-resolution buffer.
            display_frame = self._display_frame_for(frame)
            # Scale blobs from processing resolution to original
            proc_h, proc_w = processing_frame.shape[:2]
            orig_h, orig_w = frame.shape[:2]
            scaled_blobs = self._scale_blobs(
                self._boxes_as_blobs(result.get('confirmed_boxes', [])),
                orig_w,
                orig_h,
                proc_w,
                proc_h,
            )
            display_frame = self._draw_blobs_on_frame(display_frame, scaled_blobs)
            overlay_boxes = [
                (blob.minX, blob.minY, blob.maxX, blob.maxY)
                for blob in scaled_blobs
            ]
            self._writer.write(display_frame)
            frame_index += 1
            if frame_index % 500 == 0:
                gc.collect()
            now = time.perf_counter()
            elapsed = max(now - last_frame_time, 1e-6)
            instantaneous_fps = 1.0 / elapsed
            smoothed_fps = (
                instantaneous_fps
                if smoothed_fps == 0
                else 0.9 * smoothed_fps + 0.1 * instantaneous_fps
            )
            last_frame_time = now
            alert_latency_ms = None
            if result.get('new_tracks') and captured_at:
                alert_latency_ms = (time.perf_counter() - captured_at) * 1000.0
            capture_info = {
                'sequence': frame_index,
                'captured_at': captured_at,
                'dropped_frames': 0,
            }
            self.publish_processing_result(
                result,
                capture_info,
                smoothed_fps,
                alert_latency_ms,
                overlay_boxes=overlay_boxes,
            )
            self._publish_frame(
                display_frame,
                self._frame_info(
                    result,
                    frame_index,
                    total_frames,
                    smoothed_fps,
                    self.take_metrics(),
                ),
            )
            for track_id in result.get('new_tracks', []):
                self.alertRaised.emit(
                    'New moving object detected (#{})'.format(track_id)
                )

        if frame_index == 0 and not self._stop_event.is_set():
            raise RuntimeError('The selected video contains no readable frames.')
        if not self._stop_event.is_set():
            self.statusChanged.emit('Finished · saved {}'.format(output_path))

    @staticmethod
    def _validate_frame(frame):
        if (
            not isinstance(frame, np.ndarray)
            or frame.dtype != np.uint8
            or frame.ndim != 3
            or frame.shape[2] != 3
            or frame.size == 0
        ):
            raise ValueError('The source returned a frame with an invalid format.')

    @staticmethod
    def _frame_info(result, frame_index, total_frames, fps, metrics=None):
        if result['calibrating']:
            state = 'WARMING UP {}/{}'.format(
                result['calibration_count'],
                result['calibration_target'],
            )
        elif result['detection_enabled']:
            state = 'DETECTION ACTIVE'
        else:
            state = 'LIVE PREVIEW'
        info = {
            'frame_index': frame_index,
            'total_frames': total_frames,
            'fps': fps,
            'nblobs': result['nblobs'],
            'state': state,
            'alert_confirmed': result['alert_confirmed'],
            'artifact_suspicious': result['artifact_suspicious'],
            'active_ids': sorted(int(track_id) for track_id in result.get('active_ids', [])),
        }
        if metrics is not None:
            info['metrics'] = dict(metrics)
        return info


class VideoCanvas(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(520, 360)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._frame_reference = None
        self._image = QImage()
        self._overlay_boxes = []
        self._overlay_age = 0
        self.draw_mode = False
        self.ignore_regions = []
        self.show_regions = True
        self._drawing = False
        self._draw_start = None
        self._draw_current = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        self._empty_label = QLabel(
            'Choose a webcam, RTSP stream, or video file to begin',
            self,
        )
        self._empty_label.setObjectName('mutedLabel')
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        layout.addWidget(self._empty_label)

    def set_draw_mode(self, enabled):
        self.draw_mode = enabled
        self.setCursor(
            Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor
        )
        self.update()

    def clear_ignore_regions(self):
        self.ignore_regions.clear()
        self.update()

    def _canvas_to_source(self, canvas_x, canvas_y):
        if self._image.isNull():
            return canvas_x, canvas_y
        image_size = self._image.size().scaled(
            self.size(), Qt.AspectRatioMode.KeepAspectRatio
        )
        offset_x = (self.width() - image_size.width()) // 2
        offset_y = (self.height() - image_size.height()) // 2
        if image_size.width() <= 0 or image_size.height() <= 0:
            return canvas_x, canvas_y
        src_x = int(
            (canvas_x - offset_x) / image_size.width() * self._image.width()
        )
        src_y = int(
            (canvas_y - offset_y) / image_size.height() * self._image.height()
        )
        return src_x, src_y

    def _source_to_canvas(self, src_x, src_y):
        if self._image.isNull():
            return src_x, src_y
        image_size = self._image.size().scaled(
            self.size(), Qt.AspectRatioMode.KeepAspectRatio
        )
        offset_x = (self.width() - image_size.width()) // 2
        offset_y = (self.height() - image_size.height()) // 2
        if self._image.width() <= 0 or self._image.height() <= 0:
            return src_x, src_y
        cx = offset_x + int(src_x / self._image.width() * image_size.width())
        cy = offset_y + int(src_y / self._image.height() * image_size.height())
        return cx, cy

    def set_frame(self, frame, overlay_boxes=None, overlay_age=0):
        self._frame_reference = frame
        self._overlay_boxes = [tuple(box) for box in (overlay_boxes or [])]
        self._overlay_age = int(overlay_age)
        self._empty_label.hide()
        height, width = frame.shape[:2]
        self._image = QImage(
            frame.data,
            width,
            height,
            frame.strides[0],
            QImage.Format.Format_BGR888,
        )
        self.update()

    def paintEvent(self, event):
        event.accept()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#080d16'))
        if self._image.isNull():
            return

        image_size = self._image.size().scaled(
            self.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
        )
        target = QRect(
            (self.width() - image_size.width()) // 2,
            (self.height() - image_size.height()) // 2,
            image_size.width(),
            image_size.height(),
        )
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.drawImage(target, self._image)

        if self._overlay_boxes:
            painter.setPen(QPen(QColor(100, 255, 100), 2))
            for box in self._overlay_boxes:
                if len(box) < 4:
                    continue
                x1, y1, x2, y2 = box[:4]
                cx1, cy1 = self._source_to_canvas(x1, y1)
                cx2, cy2 = self._source_to_canvas(x2, y2)
                rect = QRect(
                    min(cx1, cx2),
                    min(cy1, cy2),
                    abs(cx2 - cx1),
                    abs(cy2 - cy1),
                )
                painter.drawRect(rect)
                if self._overlay_age > 0:
                    painter.drawText(
                        rect.left(),
                        max(rect.top() - 4, 0),
                        '{}f'.format(self._overlay_age),
                    )

        if self._drawing and self._draw_start and self._draw_current:
            x1, y1 = self._draw_start
            x2, y2 = self._draw_current
            cx1, cy1 = self._source_to_canvas(x1, y1)
            cx2, cy2 = self._source_to_canvas(x2, y2)
            rx = min(cx1, cx2)
            ry = min(cy1, cy2)
            rw = abs(cx2 - cx1)
            rh = abs(cy2 - cy1)
            painter.fillRect(rx, ry, rw, rh, QColor(255, 0, 0, 80))
            painter.setPen(QPen(QColor(255, 0, 0, 220), 2, Qt.PenStyle.DashLine))
            painter.drawRect(rx, ry, rw, rh)

        if self.show_regions:
            for region in self.ignore_regions:
                x1, y1, x2, y2 = region
                cx1, cy1 = self._source_to_canvas(x1, y1)
                cx2, cy2 = self._source_to_canvas(x2, y2)
                rx = min(cx1, cx2)
                ry = min(cy1, cy2)
                rw = abs(cx2 - cx1)
                rh = abs(cy2 - cy1)
                painter.fillRect(rx, ry, rw, rh, QColor(255, 0, 0, 60))
                painter.setPen(QPen(QColor(255, 0, 0, 180), 1))
                painter.drawRect(rx, ry, rw, rh)

    def mousePressEvent(self, event):
        if not self.draw_mode or event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position().toPoint()
        self._drawing = True
        self._draw_start = self._canvas_to_source(pos.x(), pos.y())
        self._draw_current = self._draw_start
        self.update()

    def mouseMoveEvent(self, event):
        if not self._drawing:
            super().mouseMoveEvent(event)
            return
        pos = event.position().toPoint()
        self._draw_current = self._canvas_to_source(pos.x(), pos.y())
        self.update()

    def mouseReleaseEvent(self, event):
        if not self._drawing or event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        self._drawing = False
        if self._draw_start and self._draw_current:
            x1, y1 = self._draw_start
            x2, y2 = self._draw_current
            x_min, x_max = min(x1, x2), max(x1, x2)
            y_min, y_max = min(y1, y2), max(y1, y2)
            if x_max - x_min > 5 and y_max - y_min > 5:
                self.ignore_regions.append((x_min, y_min, x_max, y_max))
        self._draw_start = None
        self._draw_current = None
        self.update()

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        self.set_draw_mode(not self.draw_mode)

    def toggle_show_regions(self):
        self.show_regions = not self.show_regions
        self.update()

    def clear_frame(self):
        self._frame_reference = None
        self._image = QImage()
        self._overlay_boxes = []
        self._overlay_age = 0
        self._empty_label.show()
        self.update()


class NoWheelSpinBox(QSpinBox):
    def wheelEvent(self, event):
        event.ignore()


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        locale = QLocale.c()
        locale.setNumberOptions(
            locale.numberOptions() | QLocale.NumberOption.RejectGroupSeparator
        )
        self.setLocale(locale)
        self.setDecimals(323)

    def textFromValue(self, value):
        return repr(value)

    def wheelEvent(self, event):
        event.ignore()


class MainWindow(QMainWindow):
    def __init__(self, initial_args=None, session_dir=None):
        super().__init__()
        self.setWindowTitle('Frameguard · Change Detection')
        self.setMinimumSize(QSize(1100, 720))
        self.resize(1500, 920)
        self.selected_source_type = None
        self.selected_algorithm = 'cvvideochange'
        if initial_args and initial_args.webcam is not None:
            self.selected_source_type = 'camera'
        elif initial_args and initial_args.input:
            self.selected_source_type = 'video'
        self.session_dir = Path(session_dir) if session_dir is not None else None
        self.screenshot_writer = (
            ScreenshotWriter(self.session_dir)
            if self.session_dir is not None
            else None
        )
        self.settings_store = QSettings('CVVideoChangeDetection', 'Frameguard')
        self.settings_values = self._load_settings()
        self.worker = None
        self.worker_source_type = None
        self.last_frame_sequence = 0
        self.current_source = None
        self.output_path_custom = False
        self._last_error = None
        self._alarm_active = False
        self._copy_selection_items = []
        self._copy_drag_origin = None
        self._copy_drag_start = None
        self._copy_drag_end = None
        self._copy_drag_active = False
        self._copy_selected_text = None
        self._display_fps = 0.0
        self._last_display_refresh = None
        self._last_display_sequence = 0
        self._last_info_sequence = 0
        self._build_ui()
        self._install_copy_selection_filters()
        self._enable_label_text_selection()
        self._restore_controls()
        self._apply_styles()
        if self.screenshot_writer is not None:
            self.screenshot_writer.saved.connect(self._screenshots_saved)
            self.screenshot_writer.errorOccurred.connect(self._show_screenshot_error)
            self.screenshot_writer.start()
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self._refresh_frame)
        self.refresh_timer.start(16)
        if initial_args and initial_args.webcam is not None:
            QTimer.singleShot(0, lambda: self._start_camera(initial_args.webcam))
        elif initial_args and initial_args.input:
            QTimer.singleShot(0, lambda: self._start_video(
                initial_args.input,
                initial_args.output,
                initial_args.fps,
            ))

    def _enable_label_text_selection(self):
        selectable = Qt.TextInteractionFlag.TextSelectableByMouse
        for label in self.findChildren(QLabel):
            label.setTextInteractionFlags(
                label.textInteractionFlags() | selectable
            )

    def _install_copy_selection_filters(self):
        self.installEventFilter(self)
        for widget in self.findChildren(QWidget):
            widget.installEventFilter(self)

    def _register_copyable_row(self, row, label, value_getter):
        row.setObjectName('copySelectableRow')
        row.setProperty('copySelected', False)
        self._copy_selection_items.append(
            {
                'row': row,
                'label': label,
                'value_getter': value_getter,
            }
        )

    def _copy_item_is_visible(self, item):
        page = self.page_stack.currentWidget()
        widget = item['row']
        while widget is not None and widget is not page:
            if widget.isHidden():
                return False
            widget = widget.parentWidget()
        return widget is page

    def _copy_item_index_at(self, global_position):
        for index, item in enumerate(self._copy_selection_items):
            row = item['row']
            if (
                self._copy_item_is_visible(item)
                and row.rect().contains(row.mapFromGlobal(global_position))
            ):
                return index
        return None

    def _copy_item_index_for_label(self, label):
        for index, item in enumerate(self._copy_selection_items):
            if item['label'] is label and self._copy_item_is_visible(item):
                return index
        return None

    def _copy_selection_text(self, start, end):
        first = min(start, end)
        last = max(start, end)
        lines = []
        for item in self._copy_selection_items[first:last + 1]:
            if self._copy_item_is_visible(item):
                lines.append(
                    '{}: {}'.format(
                        item['label'].text(),
                        item['value_getter'](),
                    )
                )
        return '\n'.join(lines)

    def _clear_copy_selection(self):
        self._copy_selected_text = None
        for item in self._copy_selection_items:
            row = item['row']
            if row.property('copySelected'):
                row.setProperty('copySelected', False)
                row.style().unpolish(row)
                row.style().polish(row)
                row.update()

    def _update_copy_selection(self, start, end):
        first = min(start, end)
        last = max(start, end)
        self._copy_selected_text = self._copy_selection_text(start, end)
        for index, item in enumerate(self._copy_selection_items):
            selected = (
                first <= index <= last
                and self._copy_item_is_visible(item)
            )
            row = item['row']
            if row.property('copySelected') != selected:
                row.setProperty('copySelected', selected)
                row.style().unpolish(row)
                row.style().polish(row)
                row.update()

    def eventFilter(self, watched, event):
        event_type = event.type()
        if event_type == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                start = self._copy_item_index_for_label(watched)
                self._clear_copy_selection()
                if start is not None:
                    self._copy_drag_start = start
                    self._copy_drag_end = start
                    self._copy_drag_origin = event.globalPosition().toPoint()
                    self._copy_drag_active = False
                else:
                    self._copy_drag_start = None
                    self._copy_drag_end = None
                    self._copy_drag_origin = None
                    self._copy_drag_active = False
        elif event_type == QEvent.Type.MouseMove and self._copy_drag_start is not None:
            if not event.buttons() & Qt.MouseButton.LeftButton:
                return super().eventFilter(watched, event)
            position = event.globalPosition().toPoint()
            distance = (position - self._copy_drag_origin).manhattanLength()
            if not self._copy_drag_active:
                if distance < QApplication.startDragDistance():
                    return super().eventFilter(watched, event)
                self._copy_drag_active = True
            end = self._copy_item_index_at(position)
            if end is not None:
                self._copy_drag_end = end
                self._update_copy_selection(self._copy_drag_start, end)
            return True
        elif event_type == QEvent.Type.MouseButtonRelease:
            if (
                event.button() == Qt.MouseButton.LeftButton
                and self._copy_drag_start is not None
            ):
                if self._copy_drag_active:
                    end = self._copy_item_index_at(
                        event.globalPosition().toPoint()
                    )
                    if end is not None:
                        self._copy_drag_end = end
                    self._update_copy_selection(
                        self._copy_drag_start,
                        self._copy_drag_end,
                    )
                    if self._copy_selected_text:
                        QApplication.clipboard().setText(self._copy_selected_text)
                    self._copy_drag_start = None
                    self._copy_drag_end = None
                    self._copy_drag_origin = None
                    self._copy_drag_active = False
                    return True
                self._copy_drag_start = None
                self._copy_drag_end = None
                self._copy_drag_origin = None
        elif event_type == QEvent.Type.KeyPress:
            if (
                event.key() == Qt.Key.Key_C
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier
                and self._copy_selected_text
            ):
                QApplication.clipboard().setText(self._copy_selected_text)
                return True
            if self._copy_selected_text:
                self._clear_copy_selection()
        return super().eventFilter(watched, event)

    def _load_settings(self):
        settings = dict(DEFAULT_SETTINGS)
        for key, default in DEFAULT_SETTINGS.items():
            try:
                stored_value = self.settings_store.value(key, default)
                if isinstance(default, bool):
                    if isinstance(stored_value, str):
                        settings[key] = stored_value.strip().lower() in (
                            '1',
                            'true',
                            'yes',
                        )
                    else:
                        settings[key] = bool(stored_value)
                elif isinstance(default, float):
                    settings[key] = float(stored_value)
                else:
                    settings[key] = int(stored_value)
            except (TypeError, ValueError):
                settings[key] = default
        if (
            self.settings_store.contains('ocsort_max_age')
            and not self.settings_store.contains('tracker_max_age')
        ):
            settings['tracker_max_age'] = settings['ocsort_max_age']
        settings['background_frames'] = max(1, settings['background_frames'])
        settings['signal_frames'] = max(1, settings['signal_frames'])
        settings['rtsp_open_timeout_s'] = _clamp_rtsp_open_timeout(
            settings.get('rtsp_open_timeout_s', 5.0)
        )
        if settings['processing_max_dimension'] not in (0, 320, 640):
            settings['processing_max_dimension'] = FAST_PROCESSING_MAX_DIMENSION
        settings['artifact_sensitivity'] = min(100, max(0, settings['artifact_sensitivity']))
        settings['artifact_stable_frames'] = max(1, settings['artifact_stable_frames'])
        settings['threshold'] = min(255, max(0, settings['threshold']))
        settings['min_area'] = min(1000, max(0, settings['min_area']))
        settings['max_area'] = min(100, max(0, settings['max_area']))
        settings['fill_ratio'] = min(1.0, max(0.0, settings['fill_ratio']))
        settings['tracker_iou_threshold'] = min(1.0, max(0.0, settings['tracker_iou_threshold']))
        settings['tracker_ioumin_threshold'] = min(1.0, max(0.0, settings['tracker_ioumin_threshold']))
        settings['tracker_confirm_n'] = min(100, max(1, settings['tracker_confirm_n']))
        settings['tracker_confirm_m'] = min(100, max(1, settings['tracker_confirm_m']))
        settings['tracker_displacement_pct'] = min(100.0, max(0.0, settings['tracker_displacement_pct']))
        settings['tracker_max_age'] = min(100, max(1, settings['tracker_max_age']))
        settings['background_adaptation'] = min(
            100,
            max(0, settings['background_adaptation']),
        )
        for key in ('mog2_history',):
            settings[key] = min(100000, max(1, settings[key]))
        settings['mog2_mixtures'] = min(10, max(1, settings['mog2_mixtures']))
        for key in (
            'mog2_background_ratio',
            'mog2_complexity_reduction',
            'mog2_shadow_threshold',
        ):
            settings[key] = min(1.0, max(0.0, settings[key]))
        for key in (
            'mog2_var_threshold',
            'mog2_var_threshold_gen',
            'mog2_var_init',
            'mog2_var_min',
            'mog2_var_max',
        ):
            settings[key] = min(1000.0, max(0.1, settings[key]))
        settings['mog2_var_max'] = max(
            settings['mog2_var_min'],
            settings['mog2_var_max'],
        )
        settings['mog2_var_init'] = min(
            settings['mog2_var_max'],
            max(settings['mog2_var_min'], settings['mog2_var_init']),
        )
        settings['mog2_shadow_value'] = min(255, max(0, settings['mog2_shadow_value']))
        settings['mog2_learning_rate'] = min(
            1.0,
            max(-1.0, settings['mog2_learning_rate']),
        )
        settings['gsoc_motion_compensation'] = min(
            1,
            max(0, settings['gsoc_motion_compensation']),
        )
        settings['gsoc_samples'] = min(1000, max(1, settings['gsoc_samples']))
        settings['gsoc_hits_threshold'] = min(
            10000,
            max(1, settings['gsoc_hits_threshold']),
        )
        for key in (
            'gsoc_replace_rate',
            'gsoc_propagation_rate',
            'gsoc_alpha',
            'gsoc_beta',
            'gsoc_blinking_suppression_decay',
            'gsoc_blinking_suppression_multiplier',
            'gsoc_noise_removal_background',
            'gsoc_noise_removal_foreground',
        ):
            settings[key] = min(1.0, max(0.0, settings[key]))
        settings['gsoc_learning_rate'] = min(
            1.0,
            max(-1.0, settings['gsoc_learning_rate']),
        )
        settings['gsoc_warmup_frames'] = min(
            300,
            max(0, settings['gsoc_warmup_frames']),
        )
        settings['morph_open_size'] = min(30, max(1, settings['morph_open_size']))
        settings['morph_close_size'] = min(50, max(1, settings['morph_close_size']))
        settings['subsense_morph_open_size'] = min(30, max(0, settings['subsense_morph_open_size']))
        settings['subsense_morph_close_size'] = min(50, max(0, settings['subsense_morph_close_size']))
        return settings

    def _sanitize_settings(self, settings):
        settings['background_frames'] = max(1, settings['background_frames'])
        settings['signal_frames'] = max(1, settings['signal_frames'])
        settings['rtsp_open_timeout_s'] = _clamp_rtsp_open_timeout(
            settings.get('rtsp_open_timeout_s', 5.0)
        )
        if settings['processing_max_dimension'] not in (0, 320, 640):
            settings['processing_max_dimension'] = FAST_PROCESSING_MAX_DIMENSION
        settings['artifact_sensitivity'] = min(100, max(0, settings['artifact_sensitivity']))
        settings['artifact_stable_frames'] = max(1, settings['artifact_stable_frames'])
        settings['threshold'] = min(255, max(0, settings['threshold']))
        settings['min_area'] = min(1000, max(0, settings['min_area']))
        settings['max_area'] = min(100, max(0, settings['max_area']))
        settings['fill_ratio'] = min(1.0, max(0.0, settings['fill_ratio']))
        settings['tracker_iou_threshold'] = min(1.0, max(0.0, settings['tracker_iou_threshold']))
        settings['tracker_ioumin_threshold'] = min(1.0, max(0.0, settings['tracker_ioumin_threshold']))
        settings['tracker_confirm_n'] = min(100, max(1, settings['tracker_confirm_n']))
        settings['tracker_confirm_m'] = min(100, max(1, settings['tracker_confirm_m']))
        settings['tracker_displacement_pct'] = min(100.0, max(0.0, settings['tracker_displacement_pct']))
        settings['tracker_max_age'] = min(100, max(1, settings['tracker_max_age']))
        settings['background_adaptation'] = min(
            100,
            max(0, settings['background_adaptation']),
        )
        for key in ('mog2_history',):
            settings[key] = min(100000, max(1, settings[key]))
        settings['mog2_mixtures'] = min(10, max(1, settings['mog2_mixtures']))
        for key in (
            'mog2_background_ratio',
            'mog2_complexity_reduction',
            'mog2_shadow_threshold',
        ):
            settings[key] = min(1.0, max(0.0, settings[key]))
        for key in (
            'mog2_var_threshold',
            'mog2_var_threshold_gen',
            'mog2_var_init',
            'mog2_var_min',
            'mog2_var_max',
        ):
            settings[key] = min(1000.0, max(0.1, settings[key]))
        settings['mog2_var_max'] = max(
            settings['mog2_var_min'],
            settings['mog2_var_max'],
        )
        settings['mog2_var_init'] = min(
            settings['mog2_var_max'],
            max(settings['mog2_var_min'], settings['mog2_var_init']),
        )
        settings['mog2_shadow_value'] = min(255, max(0, settings['mog2_shadow_value']))
        settings['mog2_learning_rate'] = min(
            1.0,
            max(-1.0, settings['mog2_learning_rate']),
        )
        settings['gsoc_motion_compensation'] = min(
            1,
            max(0, settings['gsoc_motion_compensation']),
        )
        settings['gsoc_samples'] = min(1000, max(1, settings['gsoc_samples']))
        settings['gsoc_hits_threshold'] = min(
            10000,
            max(1, settings['gsoc_hits_threshold']),
        )
        for key in (
            'gsoc_replace_rate',
            'gsoc_propagation_rate',
            'gsoc_alpha',
            'gsoc_beta',
            'gsoc_blinking_suppression_decay',
            'gsoc_blinking_suppression_multiplier',
            'gsoc_noise_removal_background',
            'gsoc_noise_removal_foreground',
        ):
            settings[key] = min(1.0, max(0.0, settings[key]))
        settings['gsoc_learning_rate'] = min(
            1.0,
            max(-1.0, settings['gsoc_learning_rate']),
        )
        settings['gsoc_warmup_frames'] = min(
            300,
            max(0, settings['gsoc_warmup_frames']),
        )
        settings['morph_open_size'] = min(30, max(1, settings['morph_open_size']))
        settings['morph_close_size'] = min(50, max(1, settings['morph_close_size']))
        return settings

    def _build_selection_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 32, 40, 32)
        layout.addStretch(1)

        title = QLabel('FRAMEGUARD')
        title.setObjectName('brandTitle')
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle = QLabel('CHOOSE INPUT SOURCE AND DETECTION ALGORITHM')
        subtitle.setObjectName('brandSubtitle')
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addSpacing(24)

        card, card_layout = self._make_card('NEW DETECTION SESSION')
        source_row_widget = QWidget()
        source_row = QHBoxLayout(source_row_widget)
        source_label = QLabel('Input source')
        source_row.addWidget(source_label)
        self.source_type_combo = QComboBox()
        self.source_type_combo.addItem('Webcam', 'camera')
        self.source_type_combo.addItem('Video file', 'video')
        self.source_type_combo.addItem('IP camera (RTSP)', 'rtsp')
        self.source_type_combo.setCurrentIndex(2)
        self.source_type_combo.setToolTip(
            'Choose the input source for this session. Its matching connection controls '
            'will appear on the next screen.'
        )
        source_row.addWidget(self.source_type_combo, 1)
        card_layout.addWidget(source_row_widget)
        self._register_copyable_row(
            source_row_widget,
            source_label,
            lambda field=self.source_type_combo: field.currentText(),
        )

        algorithm_row_widget = QWidget()
        algorithm_row = QHBoxLayout(algorithm_row_widget)
        algorithm_label = QLabel('Detection algorithm')
        algorithm_row.addWidget(algorithm_label)
        self.algorithm_combo = QComboBox()
        self.algorithm_combo.addItem('MOG2', 'mog2')
        self.algorithm_combo.addItem('GSOC', 'gsoc')
        self.algorithm_combo.addItem('SuBSENSE', 'subsense')
        self.algorithm_combo.setCurrentIndex(1)  # GSOC default
        self.algorithm_combo.setToolTip(
            'Select the background-subtraction algorithm. MOG2, GSOC, and '
            'SuBSENSE are available.'
        )
        algorithm_row.addWidget(self.algorithm_combo, 1)
        card_layout.addWidget(algorithm_row_widget)
        self._register_copyable_row(
            algorithm_row_widget,
            algorithm_label,
            lambda field=self.algorithm_combo: field.currentText(),
        )

        self.processing_mode_combo = self._add_combo(
            card_layout,
            'Processing detail',
            'processing_max_dimension',
            (
                ('Fast · max 320 px', 320),
                ('Balanced · max 640 px', 640),
                ('Full source resolution', 0),
            ),
            'Limit the longest processed-frame dimension for better speed. Preview '
            'and video output keep the source dimensions; small details may be lost '
            'at lower processing resolutions.',
        )

        algorithm_hint = QLabel(
            'More detection algorithms can be added here later.'
        )
        algorithm_hint.setObjectName('hintLabel')
        algorithm_hint.setWordWrap(True)
        card_layout.addWidget(algorithm_hint)
        layout.addWidget(card, alignment=Qt.AlignmentFlag.AlignHCenter)

        self.choose_setup_button = QPushButton('Choose')
        self.choose_setup_button.setObjectName('primaryButton')
        self.choose_setup_button.clicked.connect(self._confirm_selection)
        layout.addWidget(
            self.choose_setup_button,
            alignment=Qt.AlignmentFlag.AlignHCenter,
        )
        layout.addStretch(1)
        return page

    def _confirm_selection(self):
        self.selected_source_type = self.source_type_combo.currentData()
        self.selected_algorithm = self.algorithm_combo.currentData()
        self._update_source_controls()
        self.current_source = None
        self._last_error = None
        self.source_label.setText('No source selected')
        self.live_status.setText('Waiting for input')
        self.region_count.setText('0 regions')
        self.frame_label.setText('Frame —')
        self._set_metric_text(self.fps_chip, '-- FPS')
        self._set_metric_text(self.display_fps_chip, '-- FPS')
        self._set_metric_text(self.processing_fps_label, 'process -- FPS')
        self._set_metric_text(self.latency_label, 'alert -- ms')
        self._set_metric_text(self.dropped_frames_label, 'dropped --')
        self._set_metric_text(self.display_latency_label, 'Display -- ms')
        self._set_metric_text(self.stage_timing_label, 'Stages —')
        self._display_fps = 0.0
        self._last_display_refresh = None
        self._last_display_sequence = 0
        self._last_info_sequence = 0
        self.event_label.setText('Ready')
        self.status_chip.setText('READY')
        self.start_detection_button.setText('Enable detection')
        self.alert_banner.setText('No active alerts')
        self.alert_banner.setProperty('alert', False)
        self.alert_banner.style().unpolish(self.alert_banner)
        self.alert_banner.style().polish(self.alert_banner)
        self.canvas.clear_frame()
        self.page_stack.setCurrentWidget(self.configuration_page)

    def _update_source_controls(self):
        source_labels = {
            'camera': 'WEBCAM INPUT',
            'video': 'VIDEO FILE INPUT',
            'rtsp': 'IP CAMERA INPUT',
        }
        source_type = self.selected_source_type
        self.camera_controls.setVisible(source_type == 'camera')
        self.video_controls.setVisible(source_type == 'video')
        self.rtsp_controls.setVisible(source_type == 'rtsp')
        self.output_card.setVisible(source_type == 'video')
        self._update_algorithm_controls()
        self.source_card_heading.setText(source_labels.get(source_type, 'INPUT SOURCE'))
        self.algorithm_summary.setText(
            'Algorithm: {}'.format(self.algorithm_combo.currentText())
        )

    def _update_algorithm_controls(self):
        is_mog2 = self.selected_algorithm == 'mog2'
        is_gsoc = self.selected_algorithm == 'gsoc'
        is_subsense = self.selected_algorithm == 'subsense'
        is_online_subtractor = is_mog2 or is_gsoc or is_subsense
        self.background_frames_control.setVisible(False)  # Only for CVVideoChange
        self.signal_frames_control.setVisible(False)  # Only for CVVideoChange
        self.artifact_card.setVisible(not is_online_subtractor)
        self.mog2_card.setVisible(is_mog2)
        self.gsoc_card.setVisible(is_gsoc)
        self.subsense_card.setVisible(is_subsense)

        # Tracker type visibility
        is_ocsort = self.settings_values.get('tracker_type', 'simple') == 'ocsort'
        self.simple_tracker_widget.setVisible(not is_ocsort)
        self.ocsort_tracker_widget.setVisible(is_ocsort)

    def _show_selection_page(self):
        if self._ensure_stopped():
            self.page_stack.setCurrentWidget(self.selection_page)

    def _metric_caption(self, text, tooltip):
        label = QLabel(text)
        label.setObjectName('mutedLabel')
        label.setToolTip(tooltip)
        label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self._metric_caption_labels.append(label)
        return label

    def _metric_value(self, text, object_name, tooltip, samples):
        label = QLabel(text)
        label.setObjectName(object_name)
        label.setToolTip(tooltip)
        font = QFont(QFontDatabase.systemFont(QFontDatabase.FixedFont).family())
        label.setFont(font)
        # The global stylesheet sets Segoe UI on every QWidget; keep metric
        # values monospaced so fixed widths remain stable as digits change.
        label.setStyleSheet('font-family: "{}";'.format(font.family()))
        metrics = QFontMetrics(font)
        width = max(metrics.horizontalAdvance(sample) for sample in samples) + 20
        label.setMinimumWidth(width)
        label.setMaximumWidth(width)
        label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return label

    def _set_metric_text(self, label, text):
        full_text = str(text)
        label.setToolTip(full_text)
        label.setText(
            QFontMetrics(label.font()).elidedText(
                full_text,
                Qt.TextElideMode.ElideRight,
                label.maximumWidth(),
            )
        )

    def _build_ui(self):
        self.page_stack = QStackedWidget()
        self.selection_page = self._build_selection_page()
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(16)

        header = QHBoxLayout()
        brand = QVBoxLayout()
        title = QLabel('FRAMEGUARD')
        title.setObjectName('brandTitle')
        subtitle = QLabel('REAL-TIME CHANGE DETECTION')
        subtitle.setObjectName('brandSubtitle')
        brand.addWidget(title)
        brand.addWidget(subtitle)
        header.addLayout(brand)
        self.change_setup_button = QPushButton('Change source / algorithm')
        self.change_setup_button.clicked.connect(self._show_selection_page)
        header.addWidget(self.change_setup_button)
        header.addStretch(1)
        self.status_chip = QLabel('READY')
        self.status_chip.setObjectName('statusChip')
        header.addWidget(self.status_chip)

        self._metric_caption_labels = []
        metrics = QGridLayout()
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setHorizontalSpacing(8)
        metrics.setVerticalSpacing(2)

        self.fps_chip = self._metric_value(
            '-- FPS',
            'fpsChip',
            'Frames per second read from the source.',
            ('-- FPS', '0.0 FPS', '999.9 FPS'),
        )
        self.display_fps_chip = self._metric_value(
            '-- FPS',
            'metricLabel',
            'Frames shown in the preview per second.',
            ('-- FPS', '0.0 FPS', '999.9 FPS', '999.9 display FPS'),
        )
        self.processing_fps_label = self._metric_value(
            'process -- FPS',
            'metricLabel',
            'Frames processed by the detector per second.',
            ('process -- FPS', 'process 999.9 FPS', '999.9 FPS'),
        )
        self.display_latency_label = self._metric_value(
            'Display -- ms',
            'mutedLabel',
            'Time from camera capture to preview refresh.',
            ('Display -- ms', 'Display 99999 ms', '9999.9 ms'),
        )
        self.latency_label = self._metric_value(
            'alert -- ms',
            'metricLabel',
            'Time from camera capture to the alert notification.',
            ('alert -- ms', 'alert 99999 ms', '9999.9 ms'),
        )
        self.dropped_frames_label = self._metric_value(
            'dropped --',
            'metricLabel',
            'Preview frames skipped to keep the display current.',
            ('dropped --', 'dropped >9999', 'dropped 99999', '>9999'),
        )
        self.stage_timing_label = self._metric_value(
            'Stages —',
            'mutedLabel',
            'Average processing time per detector stage, in milliseconds.',
            ('Stages —', 'Stages track=999.99, blur=999.99'),
        )

        metric_pairs = (
            ('capture', self.fps_chip, 'Source frame rate.'),
            ('display', self.display_fps_chip, 'Preview frame rate.'),
            ('throughput', self.processing_fps_label, 'Processing frame rate.'),
            ('display lag', self.display_latency_label, 'Capture to preview latency.'),
            ('alert lag', self.latency_label, 'Capture to alert latency.'),
            ('drops', self.dropped_frames_label, 'Dropped preview frames.'),
            ('stages', self.stage_timing_label, 'Per-stage timings.'),
        )
        for column, (caption, value, tooltip) in enumerate(metric_pairs):
            metrics.addWidget(self._metric_caption(caption, tooltip), 0, column)
            metrics.addWidget(value, 1, column)
        header.addLayout(metrics)
        root.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(16)
        root.addLayout(body, 1)

        sidebar_scroll = QScrollArea()
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setFixedWidth(360)
        sidebar_scroll.setFrameShape(QFrame.Shape.NoFrame)
        sidebar = QWidget()
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 4, 0)
        sidebar_layout.setSpacing(14)

        source_card, source_layout = self._make_card('INPUT SOURCE')
        self.source_card_heading = source_layout.itemAt(0).widget()

        self.camera_controls = QWidget()
        camera_controls_layout = QVBoxLayout(self.camera_controls)
        camera_controls_layout.setContentsMargins(0, 0, 0, 0)
        camera_controls_layout.setSpacing(10)
        camera_row_widget = QWidget()
        camera_row = QHBoxLayout(camera_row_widget)
        camera_row.setContentsMargins(0, 0, 0, 0)
        self.camera_index = NoWheelSpinBox()
        self.camera_index.setRange(0, 32)
        self.camera_index.setValue(0)
        self.camera_index.setKeyboardTracking(False)
        self.camera_index.setToolTip(
            'Select the webcam device number. Usually 0 is the first connected camera.\n'
            'Minimum: 0\nMaximum: 32'
        )
        camera_index_label = QLabel('Camera index')
        camera_index_label.setToolTip(self.camera_index.toolTip())
        camera_row.addWidget(camera_index_label)
        camera_row.addWidget(self.camera_index)
        camera_controls_layout.addWidget(camera_row_widget)
        self._register_copyable_row(
            camera_row_widget,
            camera_index_label,
            lambda field=self.camera_index: field.value(),
        )
        self.connect_camera_button = QPushButton('Connect webcam')
        self.connect_camera_button.setObjectName('primaryButton')
        self.connect_camera_button.setToolTip(
            'Open the selected webcam. Detection remains off until you enable it.'
        )
        self.connect_camera_button.clicked.connect(
            lambda: self._start_camera(self.camera_index.value())
        )
        camera_controls_layout.addWidget(self.connect_camera_button)

        self.video_controls = QWidget()
        video_controls_layout = QVBoxLayout(self.video_controls)
        video_controls_layout.setContentsMargins(0, 0, 0, 0)
        self.open_video_button = QPushButton('Open video file')
        self.open_video_button.setToolTip(
            'Choose a supported video file. Processing starts after the file is opened.'
        )
        self.open_video_button.clicked.connect(self._choose_video)
        video_controls_layout.addWidget(self.open_video_button)

        self.rtsp_controls = QWidget()
        rtsp_controls_layout = QVBoxLayout(self.rtsp_controls)
        rtsp_controls_layout.setContentsMargins(0, 0, 0, 0)
        rtsp_url_row_widget = QWidget()
        rtsp_url_row_layout = QVBoxLayout(rtsp_url_row_widget)
        rtsp_url_row_layout.setContentsMargins(0, 0, 0, 0)
        self.rtsp_url = QLineEdit()
        self.rtsp_url.setPlaceholderText('rtsp://camera-address:554/stream')
        self.rtsp_url.setToolTip(
            'Enter a complete rtsp:// or rtsps:// URL with the camera host and stream path. '
            'Credentials may be included in the URL but are not saved; percent-encode '
            'reserved characters.'
        )
        rtsp_url_label = QLabel('IP camera stream URL')
        rtsp_url_label.setToolTip(self.rtsp_url.toolTip())
        rtsp_url_row_layout.addWidget(rtsp_url_label)
        rtsp_url_row_layout.addWidget(self.rtsp_url)
        rtsp_controls_layout.addWidget(rtsp_url_row_widget)
        self._register_copyable_row(
            rtsp_url_row_widget,
            rtsp_url_label,
            lambda field=self.rtsp_url: field.text(),
        )
        rtsp_hint = QLabel(
            'RTSP/RTSPS supported. The URL is used for this connection only, not saved.'
        )
        rtsp_hint.setObjectName('hintLabel')
        rtsp_hint.setWordWrap(True)
        rtsp_controls_layout.addWidget(rtsp_hint)
        rtsp_transport_row_widget = QWidget()
        rtsp_transport_row_layout = QHBoxLayout(rtsp_transport_row_widget)
        rtsp_transport_row_layout.setContentsMargins(0, 0, 0, 0)
        rtsp_transport_label = QLabel('RTSP transport')
        rtsp_transport_label.setToolTip(
            'TCP is more reliable on unstable networks; UDP has lower latency but '
            'may drop frames. The selected transport is used strictly; the app '
            'never switches automatically.'
        )
        self.rtsp_transport = QComboBox()
        self.rtsp_transport.addItem('TCP', 'tcp')
        self.rtsp_transport.addItem('UDP', 'udp')
        self.rtsp_transport.setCurrentIndex(
            self.rtsp_transport.findData(
                self.settings_values.get('rtsp_transport', 'tcp')
            )
        )
        self.rtsp_transport.setToolTip(rtsp_transport_label.toolTip())
        rtsp_transport_row_layout.addWidget(rtsp_transport_label)
        rtsp_transport_row_layout.addStretch(1)
        rtsp_transport_row_layout.addWidget(self.rtsp_transport)
        rtsp_controls_layout.addWidget(rtsp_transport_row_widget)
        self._register_copyable_row(
            rtsp_transport_row_widget,
            rtsp_transport_label,
            lambda field=self.rtsp_transport: field.currentText(),
        )
        self._add_section(rtsp_controls_layout, 'Джерело та захоплення')
        timeout_row_widget = QWidget()
        timeout_row_layout = QHBoxLayout(timeout_row_widget)
        timeout_row_layout.setContentsMargins(0, 0, 0, 0)
        timeout_label = QLabel('RTSP open timeout (s) · NEW')
        self.rtsp_open_timeout = NoWheelDoubleSpinBox()
        self.rtsp_open_timeout.setRange(1.0, 30.0)
        self.rtsp_open_timeout.setSingleStep(0.5)
        self.rtsp_open_timeout.setKeyboardTracking(False)
        self.rtsp_open_timeout.setValue(
            self.settings_values['rtsp_open_timeout_s']
        )
        timeout_tooltip = (
            'Timeout for one RTSP connection attempt. The selected transport is '
            'never changed automatically.\nMinimum: 1\nMaximum: 30'
        )
        self.rtsp_open_timeout.setToolTip(timeout_tooltip)
        timeout_label.setToolTip(timeout_tooltip)
        self.rtsp_open_timeout.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_open_timeout_s', value)
        )
        timeout_row_layout.addWidget(timeout_label)
        timeout_row_layout.addStretch(1)
        timeout_row_layout.addWidget(self.rtsp_open_timeout)
        rtsp_controls_layout.addWidget(timeout_row_widget)
        self._register_copyable_row(
            timeout_row_widget,
            timeout_label,
            lambda field=self.rtsp_open_timeout: field.value(),
        )
        self.connect_rtsp_button = QPushButton('Connect IP camera')
        self.connect_rtsp_button.setToolTip(
            'Connect to the RTSP stream. Detection remains off until you enable it.'
        )
        self.connect_rtsp_button.clicked.connect(self._start_rtsp)
        rtsp_controls_layout.addWidget(self.connect_rtsp_button)

        source_layout.addWidget(self.camera_controls)
        source_layout.addWidget(self.video_controls)
        source_layout.addWidget(self.rtsp_controls)
        self.source_label = QLabel('No source selected')
        self.source_label.setObjectName('mutedLabel')
        self.source_label.setWordWrap(True)
        source_layout.addWidget(self.source_label)
        self.algorithm_summary = QLabel()
        self.algorithm_summary.setObjectName('mutedLabel')
        source_layout.addWidget(self.algorithm_summary)
        sidebar_layout.addWidget(source_card)

        copy_selection_hint = QLabel(
            'Drag from one field label to another to copy the fields between them.'
        )
        copy_selection_hint.setObjectName('hintLabel')
        copy_selection_hint.setWordWrap(True)
        sidebar_layout.addWidget(copy_selection_hint)

        action_card, action_layout = self._make_card('DETECTION')
        self.start_detection_button = QPushButton('Enable detection')
        self.start_detection_button.setObjectName('primaryButton')
        self.start_detection_button.clicked.connect(self._start_or_cancel_detection)
        action_layout.addWidget(self.start_detection_button)
        self.stop_detection_button = QPushButton('Disable detection')
        self.stop_detection_button.clicked.connect(self._disable_detection)
        action_layout.addWidget(self.stop_detection_button)
        self.merge_button = QPushButton('Add detected regions to background')
        self.merge_button.clicked.connect(lambda: self._send_command('merge'))
        action_layout.addWidget(self.merge_button)
        self.pause_button = QPushButton('Pause video processing')
        self.pause_button.clicked.connect(self._toggle_pause)
        action_layout.addWidget(self.pause_button)
        self.ignore_mask_button = QPushButton('Show/Hide masks')
        self.ignore_mask_button.setToolTip(
            'Toggle visibility of ignore regions on the video. '
            'Regions remain active for detection even when hidden.'
        )
        self.ignore_mask_button.clicked.connect(self._toggle_show_masks)
        action_layout.addWidget(self.ignore_mask_button)
        self.clear_masks_button = QPushButton('Clear masks')
        self.clear_masks_button.setToolTip('Remove all ignore regions.')
        self.clear_masks_button.clicked.connect(self._clear_ignore_masks)
        action_layout.addWidget(self.clear_masks_button)
        self.confirm_change_button = QPushButton('Confirm change (silence alarm)')
        self.confirm_change_button.setToolTip(
            'Stop the alarm sound and acknowledge the current scene change. '
            'The alarm can trigger again on the next confirmed change.'
        )
        self.confirm_change_button.clicked.connect(self._confirm_change)
        action_layout.addWidget(self.confirm_change_button)
        self.stop_source_button = QPushButton('Stop source')
        self.stop_source_button.setObjectName('dangerButton')
        self.stop_source_button.clicked.connect(self._stop_source)
        action_layout.addWidget(self.stop_source_button)
        sidebar_layout.addWidget(action_card)

        background_card, background_layout = self._make_card('BACKGROUND & ALERTS')
        self._add_section(background_layout, 'RESIZE & CORRUPTION CHECK')
        self.processing_max_dimension = self._add_combo(
            background_layout,
            'Processing detail',
            'processing_max_dimension',
            (
                ('Full', 0),
                ('Fast (640px)', 640),
                ('Fast (320px)', 320),
            ),
            'Resize frames before processing. Smaller = faster, less detail.',
        )
        self.corruption_laplacian_threshold = self._add_double(
            background_layout,
            'Laplacian sharpness threshold',
            0.0,
            200.0,
            'corruption_laplacian_threshold',
            step=1.0,
            description=(
                'Minimum Laplacian variance for a frame to be considered valid. '
                'Lower values reject fewer frames but may let corrupted frames through.'
            ),
        )
        self.corruption_gradient_std_threshold = self._add_double(
            background_layout,
            'Gradient std threshold',
            0.0,
            50.0,
            'corruption_gradient_std_threshold',
            step=0.5,
            description=(
                'Minimum standard deviation of pixel intensities. Lower values '
                'are more permissive; higher values reject flat/gradient-loss frames.'
            ),
        )
        self._add_section(background_layout, 'STABILIZATION')
        self.wind_stabilization = self._add_check(
            background_layout,
            'Wind stabilization',
            'wind_stabilization',
            'Aligns each frame to the previous one using phase correlation. '
            'Use when the camera shakes on a pole or mast and static objects glow as motion.',
        )
        self._add_section(background_layout, 'BACKGROUND BUILDING (CVVideoChange)')
        self.background_frames_control = QWidget()
        background_frames_layout = QVBoxLayout(self.background_frames_control)
        background_frames_layout.setContentsMargins(0, 0, 0, 0)
        self.background_frames = self._add_spin(
            background_frames_layout,
            'Background frames',
            1,
            100000,
            'background_frames',
        )
        background_layout.addWidget(self.background_frames_control)
        self._add_section(background_layout, 'ALERT CONFIRMATION (CVVideoChange)')
        self.signal_frames_control = QWidget()
        signal_frames_layout = QVBoxLayout(self.signal_frames_control)
        signal_frames_layout.setContentsMargins(0, 0, 0, 0)
        self.signal_frames = self._add_spin(
            signal_frames_layout,
            'Signal frames (CVVideoChange only)',
            1,
            100000,
            'signal_frames',
        )
        background_layout.addWidget(self.signal_frames_control)
        sidebar_layout.addWidget(background_card)

        artifact_card, artifact_layout = self._make_card('ARTIFACT FILTER')
        self._add_section(artifact_layout, 'ABRUPT CHANGE DETECTION')
        self.artifact_sensitivity = self._add_spin(
            artifact_layout,
            'Sensitivity',
            0,
            100,
            'artifact_sensitivity',
        )
        self.artifact_stable_frames = self._add_spin(
            artifact_layout,
            'Stable frames',
            1,
            100000,
            'artifact_stable_frames',
        )
        artifact_hint = QLabel(
            'Abrupt frames are still analyzed, but are excluded from background updates.'
        )
        artifact_hint.setObjectName('hintLabel')
        artifact_hint.setWordWrap(True)
        artifact_layout.addWidget(artifact_hint)
        self.artifact_card = artifact_card
        sidebar_layout.addWidget(self.artifact_card)

        processing_card, processing_layout = self._make_card('PROCESSING')
        self._add_section(processing_layout, 'BLOB FILTERING')
        self.min_area = self._add_spin(
            processing_layout,
            'Minimum region area',
            0, 1000, 'min_area',
        )
        self.max_area = self._add_spin(
            processing_layout,
            'Maximum region area (% of frame)',
            0, 100, 'max_area',
        )
        self.fill_ratio = self._add_double(
            processing_layout,
            'Minimum fill ratio',
            0.0,
            1.0,
            'fill_ratio',
            step=0.05,
            description=(
                'Minimum contour area / bounding-rect area. Lower values reject '
                'thin or sparse shapes. 0 disables the filter.'
            ),
        )
        self._add_section(processing_layout, 'TRACKING')
        self.tracker_type = self._add_combo(
            processing_layout,
            'Tracker type',
            'tracker_type',
            (
                ('Simple (IoU-based)', 'simple'),
                ('OC-SORT (Kalman + velocity)', 'ocsort'),
            ),
            'Select tracking algorithm. Simple uses IoU matching; OC-SORT uses Kalman filter with velocity consistency.',
        )
        self.simple_tracker_widget = QWidget()
        simple_tracker_layout = QVBoxLayout(self.simple_tracker_widget)
        simple_tracker_layout.setContentsMargins(0, 0, 0, 0)
        simple_tracker_layout.setSpacing(10)
        self._add_section(simple_tracker_layout, 'SIMPLE TRACKER (IoU-based)')
        self.tracker_iou_threshold = self._add_double(
            simple_tracker_layout,
            'Tracker IoU threshold',
            0.0,
            1.0,
            'tracker_iou_threshold',
            step=0.05,
            description=(
                'Minimum IoU overlap to match a blob to an existing track '
                'inside the frame. Higher values require stricter matching.'
            ),
        )
        self.tracker_ioumin_threshold = self._add_double(
            simple_tracker_layout,
            'Tracker IoMin threshold',
            0.0,
            1.0,
            'tracker_ioumin_threshold',
            step=0.05,
            description=(
                'Minimum IoMin overlap to match a blob to an existing track '
                'at the frame edge. Lower values are more permissive for '
                'objects appearing on the border.'
            ),
        )
        self.tracker_confirm_n = self._add_spin(
            simple_tracker_layout,
            'Tracker confirm N',
            1,
            100,
            'tracker_confirm_n',
        )
        self.tracker_confirm_m = self._add_spin(
            simple_tracker_layout,
            'Tracker confirm M',
            1,
            100,
            'tracker_confirm_m',
        )
        self.tracker_displacement_pct = self._add_double(
            simple_tracker_layout,
            'Tracker displacement %',
            0.0,
            100.0,
            'tracker_displacement_pct',
            step=1.0,
            description=(
                'Minimum displacement (as % of frame diagonal) for a track to '
                'be considered a real moving object, not grass swaying.'
            ),
        )
        processing_layout.addWidget(self.simple_tracker_widget)

        self.ocsort_tracker_widget = QWidget()
        ocsort_tracker_layout = QVBoxLayout(self.ocsort_tracker_widget)
        ocsort_tracker_layout.setContentsMargins(0, 0, 0, 0)
        ocsort_tracker_layout.setSpacing(10)
        self._add_section(ocsort_tracker_layout, 'OC-SORT TRACKER (Kalman + velocity)')
        self.ocsort_det_thresh = self._add_double(
            ocsort_tracker_layout,
            'Detection threshold (det_thresh)',
            0.0,
            1.0,
            'ocsort_det_thresh',
            step=0.05,
            description=(
                'Detection confidence threshold. Blobs with fixed_score > det_thresh '
                'are passed to the tracker. Default 0.8.'
            ),
        )
        self.ocsort_fixed_score = self._add_double(
            ocsort_tracker_layout,
            'Fixed score for blobs',
            0.0,
            1.0,
            'ocsort_fixed_score',
            step=0.05,
            description=(
                'Fixed confidence score assigned to each blob after filtering. '
                'Blobs pass to tracker if fixed_score > det_thresh. Default 1.0.'
            ),
        )
        self.tracker_max_age = self._add_spin(
            ocsort_tracker_layout,
            'Track memory (frames)',
            1,
            100,
            'tracker_max_age',
        )
        self.ocsort_min_hits = self._add_spin(
            ocsort_tracker_layout,
            'Min hits',
            1,
            10,
            'ocsort_min_hits',
        )
        self.ocsort_iou_threshold = self._add_double(
            ocsort_tracker_layout,
            'IoU threshold',
            0.0,
            1.0,
            'ocsort_iou_threshold',
            step=0.05,
            description='IoU threshold for first-round association.',
        )
        self.ocsort_delta_t = self._add_spin(
            ocsort_tracker_layout,
            'Delta T',
            1,
            10,
            'ocsort_delta_t',
        )
        self.ocsort_asso_func = self._add_combo(
            ocsort_tracker_layout,
            'Association function',
            'ocsort_asso_func',
            (
                ('IoU', 'iou'),
                ('GIoU', 'giou'),
                ('CIoU', 'ciou'),
                ('DIoU', 'diou'),
                ('Center dist', 'ct_dist'),
            ),
            'IoU metric for association.',
        )
        self.ocsort_inertia = self._add_double(
            ocsort_tracker_layout,
            'Inertia weight',
            0.0,
            1.0,
            'ocsort_inertia',
            step=0.05,
            description='Weight for velocity direction consistency (0=disable).',
        )
        self.ocsort_use_byte = self._add_check(
            ocsort_tracker_layout,
            'Use BYTE association',
            'ocsort_use_byte',
            'Enable second-round association for low-confidence detections (BYTE).',
        )
        processing_layout.addWidget(self.ocsort_tracker_widget)
        self._add_section(processing_layout, 'SHARED SETTINGS')
        self.threshold = self._add_spin(
            processing_layout,
            'Change threshold',
            0,
            255,
            'threshold',
        )
        self.background_adaptation = self._add_spin(
            processing_layout,
            'Background adaptation %',
            0,
            100,
            'background_adaptation',
        )
        # Dummy widget for backward compatibility with tests
        self.cvvideochange_processing_controls = QWidget()
        self.cvvideochange_processing_controls.hide()
        sidebar_layout.addWidget(processing_card)

        self.mog2_card, mog2_layout = self._make_card('MOG2 PARAMETERS')
        self._add_section(mog2_layout, 'PREPROCESSING')
        self.mog2_preprocessing_blur_size = self._add_spin(
            mog2_layout,
            'Preprocessing blur (0=disable)',
            0,
            31,
            'preprocessing_blur_size',
        )
        self._add_section(mog2_layout, 'BACKGROUND MODEL')
        self.mog2_history = self._add_spin(
            mog2_layout, 'History', 1, 100000, 'mog2_history'
        )
        self.mog2_mixtures = self._add_spin(
            mog2_layout, 'Gaussian mixtures', 1, 10, 'mog2_mixtures'
        )
        self.mog2_background_ratio = self._add_double(
            mog2_layout, 'Background ratio', 0.0, 1.0, 'mog2_background_ratio'
        )
        self._add_section(mog2_layout, 'VARIANCE THRESHOLDS')
        self.mog2_var_threshold = self._add_double(
            mog2_layout, 'Variance threshold', 0.1, 1000.0, 'mog2_var_threshold'
        )
        self.mog2_var_threshold_gen = self._add_double(
            mog2_layout,
            'Generation variance threshold',
            0.1,
            1000.0,
            'mog2_var_threshold_gen',
        )
        self.mog2_var_init = self._add_double(
            mog2_layout, 'Initial variance', 0.1, 1000.0, 'mog2_var_init'
        )
        self.mog2_var_min = self._add_double(
            mog2_layout, 'Minimum variance', 0.1, 1000.0, 'mog2_var_min'
        )
        self.mog2_var_max = self._add_double(
            mog2_layout, 'Maximum variance', 0.1, 1000.0, 'mog2_var_max'
        )
        self.mog2_var_init.setToolTip(
            self.mog2_var_init.toolTip()
            + '\nMust be between the minimum and maximum variance.'
        )
        self.mog2_var_min.setToolTip(
            self.mog2_var_min.toolTip()
            + '\nMust not exceed the initial or maximum variance.'
        )
        self.mog2_var_max.setToolTip(
            self.mog2_var_max.toolTip()
            + '\nMust be at least the minimum and initial variance.'
        )
        self.mog2_var_init.valueChanged.connect(
            lambda value: self._constrain_mog2_variances('mog2_var_init', value)
        )
        self.mog2_var_min.valueChanged.connect(
            lambda value: self._constrain_mog2_variances('mog2_var_min', value)
        )
        self.mog2_var_max.valueChanged.connect(
            lambda value: self._constrain_mog2_variances('mog2_var_max', value)
        )
        self.mog2_complexity_reduction = self._add_double(
            mog2_layout,
            'Complexity reduction threshold',
            0.0,
            1.0,
            'mog2_complexity_reduction',
        )
        self._add_section(mog2_layout, 'SHADOWS')
        self.mog2_detect_shadows = self._add_check(
            mog2_layout,
            'Detect shadows',
            'mog2_detect_shadows',
            'If enabled, MOG2 labels shadows separately. The detector ignores shadow pixels.',
        )
        self.mog2_shadow_value = self._add_spin(
            mog2_layout, 'Shadow mask value', 0, 255, 'mog2_shadow_value'
        )
        self.mog2_shadow_threshold = self._add_double(
            mog2_layout,
            'Shadow detection threshold',
            0.0,
            1.0,
            'mog2_shadow_threshold',
        )
        self._add_section(mog2_layout, 'LEARNING')
        self.mog2_learning_rate = self._add_double(
            mog2_layout,
            'Learning rate',
            -1.0,
            1.0,
            'mog2_learning_rate',
            step=0.01,
            description=(
                '-1 uses automatic learning; 0 freezes the model; 1 relearns the model '
                'from each frame.'
            ),
        )
        self._add_section(mog2_layout, 'MORPHOLOGY')
        self.morph_open_size = self._add_spin(
            mog2_layout,
            'Morph open kernel',
            1,
            30,
            'morph_open_size',
        )
        self.morph_close_size = self._add_spin(
            mog2_layout,
            'Morph close kernel',
            1,
            50,
            'morph_close_size',
        )
        self.mog2_shadow_value.setEnabled(self.settings_values['mog2_detect_shadows'])
        self.mog2_detect_shadows.toggled.connect(self.mog2_shadow_value.setEnabled)
        sidebar_layout.addWidget(self.mog2_card)

        self.gsoc_card, gsoc_layout = self._make_card('GSOC PARAMETERS')
        self._add_section(gsoc_layout, 'PREPROCESSING')
        self.gsoc_preprocessing_blur_size = self._add_spin(
            gsoc_layout,
            'Preprocessing blur (0=disable)',
            0,
            31,
            'preprocessing_blur_size',
        )
        self._add_section(gsoc_layout, 'MOTION COMPENSATION')
        self.gsoc_motion_compensation = self._add_combo(
            gsoc_layout,
            'Camera motion compensation',
            'gsoc_motion_compensation',
            (
                ('None', 0),
                ('Lucas-Kanade', 1),
            ),
            'Whether to compensate for camera movement using Lucas-Kanade optical flow.',
        )
        self._add_section(gsoc_layout, 'BACKGROUND MODEL')
        self.gsoc_samples = self._add_spin(
            gsoc_layout, 'Samples per pixel', 1, 1000, 'gsoc_samples'
        )
        self.gsoc_replace_rate = self._add_double(
            gsoc_layout,
            'Sample replacement rate',
            0.0,
            1.0,
            'gsoc_replace_rate',
            description=(
                'Probability of replacing an old sample; higher values adapt the '
                'background faster.'
            ),
        )
        self.gsoc_propagation_rate = self._add_double(
            gsoc_layout,
            'Neighbor propagation rate',
            0.0,
            1.0,
            'gsoc_propagation_rate',
            description='Probability that a sample propagates to neighboring pixels.',
        )
        self.gsoc_hits_threshold = self._add_spin(
            gsoc_layout, 'Hits threshold', 1, 10000, 'gsoc_hits_threshold'
        )
        self._add_section(gsoc_layout, 'THRESHOLDS')
        self.gsoc_alpha = self._add_double(
            gsoc_layout,
            'Threshold scale (alpha)',
            0.0,
            1.0,
            'gsoc_alpha',
            description='Scale coefficient for the foreground classification threshold.',
        )
        self.gsoc_beta = self._add_double(
            gsoc_layout,
            'Threshold bias (beta)',
            0.0,
            1.0,
            'gsoc_beta',
            description='Bias coefficient for the foreground classification threshold.',
        )
        self._add_section(gsoc_layout, 'BLINKING SUPPRESSION')
        self.gsoc_blinking_suppression_decay = self._add_double(
            gsoc_layout,
            'Blinking suppression decay',
            0.0,
            1.0,
            'gsoc_blinking_suppression_decay',
            description='Decay factor used to suppress flickering foreground detections.',
        )
        self.gsoc_blinking_suppression_multiplier = self._add_double(
            gsoc_layout,
            'Blinking suppression multiplier',
            0.0,
            1.0,
            'gsoc_blinking_suppression_multiplier',
            description='Strength multiplier for blinking suppression.',
        )
        self._add_section(gsoc_layout, 'NOISE REMOVAL')
        self.gsoc_noise_removal_background = self._add_double(
            gsoc_layout,
            'Background noise removal',
            0.0,
            1.0,
            'gsoc_noise_removal_background',
            step=0.0001,
            description='Noise-removal strength for pixels classified as background.',
        )
        self.gsoc_noise_removal_foreground = self._add_double(
            gsoc_layout,
            'Foreground noise removal',
            0.0,
            1.0,
            'gsoc_noise_removal_foreground',
            step=0.0001,
            description='Noise-removal strength for pixels classified as foreground.',
        )
        self._add_section(gsoc_layout, 'LEARNING')
        self.gsoc_learning_rate = self._add_double(
            gsoc_layout,
            'Learning rate',
            -1.0,
            1.0,
            'gsoc_learning_rate',
            step=0.01,
            description=(
                '-1 uses automatic learning; 0 freezes the model; 1 relearns the model '
                'from each frame.'
            ),
        )
        self.gsoc_warmup_frames = self._add_spin(
            gsoc_layout,
            'Warm-up frames',
            0,
            300,
            'gsoc_warmup_frames',
        )
        self._add_section(gsoc_layout, 'MORPHOLOGY')
        self.morph_open_size = self._add_spin(
            gsoc_layout,
            'Morph open kernel',
            1,
            30,
            'morph_open_size',
        )
        self.morph_close_size = self._add_spin(
            gsoc_layout,
            'Morph close kernel',
            1,
            50,
            'morph_close_size',
        )
        sidebar_layout.addWidget(self.gsoc_card)

        self.subsense_card, subsense_layout = self._make_card('SuBSENSE PARAMETERS')
        self._add_section(subsense_layout, 'PREPROCESSING')
        # Note: SuBSENSE doesn't use preprocessing blur (works on grayscale directly)
        self._add_section(subsense_layout, 'LBSP DESCRIPTORS')
        self.subsense_rel_lbsp_threshold = self._add_double(
            subsense_layout,
            'LBSP relative threshold',
            0.0,
            1.0,
            'subsense_rel_lbsp_threshold',
            step=0.001,
            description='Relative similarity threshold for LBSP descriptor matching.',
        )
        self.subsense_desc_dist_threshold_offset = self._add_spin(
            subsense_layout,
            'Descriptor distance threshold offset',
            0,
            20,
            'subsense_desc_dist_threshold_offset',
        )
        self._add_section(subsense_layout, 'COLOR DISTANCE')
        self.subsense_min_color_dist_threshold = self._add_spin(
            subsense_layout,
            'Min color distance threshold',
            1,
            255,
            'subsense_min_color_dist_threshold',
        )
        self._add_section(subsense_layout, 'BACKGROUND MODEL')
        self.subsense_bg_samples = self._add_spin(
            subsense_layout,
            'Background samples per pixel',
            1,
            200,
            'subsense_bg_samples',
        )
        self.subsense_required_bg_samples = self._add_spin(
            subsense_layout,
            'Required BG samples',
            1,
            50,
            'subsense_required_bg_samples',
        )
        self.subsense_samples_for_moving_avgs = self._add_spin(
            subsense_layout,
            'Samples for moving averages',
            10,
            500,
            'subsense_samples_for_moving_avgs',
        )
        self._add_section(subsense_layout, 'MORPHOLOGY')
        self.subsense_morph_open_size = self._add_spin(
            subsense_layout,
            'Morph open kernel (0=disable)',
            0,
            30,
            'subsense_morph_open_size',
        )
        self.subsense_morph_close_size = self._add_spin(
            subsense_layout,
            'Morph close kernel (0=disable)',
            0,
            50,
            'subsense_morph_close_size',
        )
        # Note: pybgs SuBSENSE doesn't expose params at runtime; changes require model reset
        sidebar_layout.addWidget(self.subsense_card)

        self.reset_parameters_button = QPushButton('Reset parameters to defaults')
        self.reset_parameters_button.setToolTip(
            'Restore shared and algorithm parameters. The input source, RTSP URL, '
            'video output path, and processing detail are not changed.'
        )
        self.reset_parameters_button.clicked.connect(self._reset_parameters)
        sidebar_layout.addWidget(self.reset_parameters_button)

        self.save_parameters_button = QPushButton('Save parameters to file')
        self.save_parameters_button.setToolTip(
            'Save all current parameters to a JSON file that can be loaded later.'
        )
        self.save_parameters_button.clicked.connect(self._save_parameters)
        sidebar_layout.addWidget(self.save_parameters_button)

        self.load_parameters_button = QPushButton('Load parameters from file')
        self.load_parameters_button.setToolTip(
            'Load parameters from a JSON file previously saved by this app.'
        )
        self.load_parameters_button.clicked.connect(self._load_parameters)
        sidebar_layout.addWidget(self.load_parameters_button)

        self.output_card, output_layout = self._make_card('VIDEO OUTPUT')
        output_row_widget = QWidget()
        output_row = QHBoxLayout(output_row_widget)
        output_row.setContentsMargins(0, 0, 0, 0)
        output_label = QLabel('Output path')
        self.output_path = QLineEdit('output.avi')
        self.output_path.setPlaceholderText('output.avi')
        self.output_path.setToolTip(
            'Choose the destination path for the annotated video. Output is saved as AVI.'
        )
        output_row.addWidget(output_label)
        output_row.addWidget(self.output_path, 1)
        self.output_browse_button = QPushButton('Browse')
        self.output_browse_button.setToolTip(
            'Choose where to save the annotated AVI file.'
        )
        self.output_browse_button.clicked.connect(self._choose_output)
        output_row.addWidget(self.output_browse_button)
        self.output_path.textEdited.connect(self._mark_custom_output)
        output_layout.addWidget(output_row_widget)
        self._register_copyable_row(
            output_row_widget,
            output_label,
            lambda field=self.output_path: field.text(),
        )
        output_hint = QLabel(
            'Processed video is saved as an annotated AVI.'
        )
        output_hint.setObjectName('hintLabel')
        output_hint.setWordWrap(True)
        output_layout.addWidget(output_hint)
        self.screenshot_card, screenshot_layout = self._make_card('EVENT SCREENSHOTS')
        if self.session_dir is None:
            session_text = 'Event screenshots are saved in a numbered session folder.'
        else:
            session_path = self.session_dir.relative_to(Path(__file__).resolve().parent)
            session_text = 'Event screenshots: {}'.format(session_path)
        self.session_label = QLabel(session_text)
        self.session_label.setObjectName('hintLabel')
        self.session_label.setWordWrap(True)
        screenshot_layout.addWidget(self.session_label)
        sidebar_layout.addWidget(self.output_card)
        sidebar_layout.addWidget(self.screenshot_card)

        sidebar_layout.addStretch(1)
        sidebar_scroll.setWidget(sidebar)
        body.addWidget(sidebar_scroll)

        content = QVBoxLayout()
        content.setSpacing(12)
        status_row = QHBoxLayout()
        self.live_status = QLabel('Waiting for input')
        self.live_status.setObjectName('sectionTitle')
        status_row.addWidget(self.live_status)
        status_row.addStretch(1)
        self.region_count = QLabel('0 regions')
        self.region_count.setObjectName('metricLabel')
        status_row.addWidget(self.region_count)
        content.addLayout(status_row)

        self.alert_banner = QLabel('No active alerts')
        self.alert_banner.setObjectName('alertBanner')
        content.addWidget(self.alert_banner)

        self.canvas = VideoCanvas()
        self.canvas.setObjectName('videoCanvas')
        content.addWidget(self.canvas, 1)

        footer = QHBoxLayout()
        self.frame_label = QLabel('Frame —')
        self.frame_label.setObjectName('mutedLabel')
        footer.addWidget(self.frame_label)
        footer.addStretch(1)
        self.event_label = QLabel('Ready')
        self.event_label.setObjectName('mutedLabel')
        footer.addWidget(self.event_label)
        content.addLayout(footer)
        body.addLayout(content, 1)

        self.configuration_page = central
        self.page_stack.addWidget(self.selection_page)
        self.page_stack.addWidget(self.configuration_page)
        self.setCentralWidget(self.page_stack)
        if self.selected_source_type is None:
            self.page_stack.setCurrentWidget(self.selection_page)
        else:
            source_index = self.source_type_combo.findData(self.selected_source_type)
            if source_index >= 0:
                self.source_type_combo.setCurrentIndex(source_index)
            self._update_source_controls()
            self.page_stack.setCurrentWidget(self.configuration_page)
        self._update_algorithm_controls()
        self._set_running_controls(False)

    @staticmethod
    def _make_card(title):
        card = QFrame()
        card.setObjectName('card')
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        heading = QLabel(title)
        heading.setObjectName('cardHeading')
        layout.addWidget(heading)
        return card, layout

    def _add_section(self, layout, title):
        """Add a section header within a card."""
        heading = QLabel(title)
        heading.setObjectName('sectionHeading')
        heading.setStyleSheet('font-weight: bold; color: #888; margin-top: 8px; margin-bottom: 4px;')
        layout.addWidget(heading)

    def _add_spin(self, layout, label, minimum, maximum, key):
        descriptions = {
            'background_frames': (
                'Number of frames used by CVVideoChange to build the background. '
                'Changing it during live detection starts a new background calibration.'
            ),
            'signal_frames': (
                'Consecutive changed frames required for a normal scene-change alert. '
                'Higher values reduce brief alerts but increase delay. Used with live '
                'sources and MOG2.'
            ),
            'artifact_sensitivity': (
                'Sensitivity for abrupt changes against the background: 0 flags only '
                'the strongest jumps; 100 flags the smallest changes as artifacts. '
                'Used with live cameras.'
            ),
            'artifact_stable_frames': (
                'Consecutive frames an abrupt change must persist before its alert is '
                'accepted. Used with live cameras.'
            ),
            'threshold': (
                'Pixel-difference threshold from 0 to 255. Lower values detect subtler '
                'changes; higher values require stronger differences.'
            ),
            'min_area': (
                'Minimum detected region area in pixels. Smaller regions are ignored.'
            ),
            'max_area': (
                'Maximum detected region area as a percentage of the frame area. '
                'Larger regions are ignored (e.g. shadow of a cloud, global '
                'illumination change). 0 disables.'
            ),
            'fill_ratio': (
                'Minimum contour area divided by bounding-rect area. Lower values '
                'reject thin or sparse shapes. 0 disables the filter.'
            ),
            'tracker_confirm_n': (
                'Number of frames (out of M) a track must be matched to confirm.'
            ),
            'tracker_confirm_m': (
                'Window size (M) for track confirmation.'
            ),
            'tracker_max_age': (
                'Frames a confirmed track is kept without a detection. The same '
                'value controls OC-SORT max_age and the SimpleTracker miss limit, '
                'and determines how long its id stays in the banner after the '
                'object disappears.'
            ),
            'tracker_displacement_pct': (
                'Minimum displacement as % of frame diagonal to confirm a real '
                'moving object, not grass swaying.'
            ),
            'background_adaptation': (
                'Background update speed. 0 pauses adaptation; 100 uses the strongest '
                'adaptation.'
            ),
            'mog2_history': (
                'Number of recent frames used by MOG2 to model the background. Larger '
                'values adapt more slowly and retain longer history.'
            ),
            'mog2_mixtures': (
                'Maximum number of Gaussian distributions per pixel. More mixtures can '
                'model complex backgrounds but use more memory and processing.'
            ),
            'mog2_shadow_value': (
                'Grayscale value used to mark pixels classified as shadows in the MOG2 '
                'foreground mask.'
            ),
            'gsoc_samples': (
                'Number of background samples maintained at every pixel. More samples '
                'can model complex backgrounds at higher memory and processing cost.'
            ),
            'gsoc_hits_threshold': (
                'Number of positive matches required before a sample can be replaced.'
            ),
            'gsoc_warmup_frames': (
                'Number of frames to process without generating alerts after '
                'start or reconnect, so GSOC can build background statistics.'
            ),
            'morph_open_size': (
                'Elliptical MORPH_OPEN kernel size for GSOC and MOG2. '
                'Removes small noise and snow.'
            ),
            'morph_close_size': (
                'Elliptical MORPH_CLOSE kernel size for GSOC and MOG2. '
                'Joins broken parts of objects.'
            ),
            'preprocessing_blur_size': (
                'Gaussian blur kernel size applied before MOG2/GSOC. '
                'Odd values only (1, 3, 5...). 0 disables blur. '
                'Blurring reduces noise but increases latency slightly.'
            ),
            'tracker_ioumin_threshold': (
                'Minimum IoMin overlap to match a blob to an existing track '
                'at the frame edge. Lower values are more permissive for '
                'objects appearing on the border.'
            ),
            'subsense_rel_lbsp_threshold': (
                'Relative similarity threshold for LBSP descriptor matching. '
                'Lower values are stricter; 0.333 is the default. '
                'Applied when the SuBSENSE model is created or restarted.'
            ),
            'subsense_desc_dist_threshold_offset': (
                'Offset added to descriptor distance threshold for self-balancing. '
                'Higher values make the detector more tolerant to descriptor variations. '
                'Applied when the SuBSENSE model is created or restarted.'
            ),
            'subsense_min_color_dist_threshold': (
                'Minimum color distance for pixel similarity (initial R value). '
                'Pixels with smaller color differences are considered similar. '
                'Applied when the SuBSENSE model is created or restarted.'
            ),
            'subsense_bg_samples': (
                'Number of background samples per pixel (N). More samples can model '
                'complex backgrounds but use more memory. '
                'Applied when the SuBSENSE model is created or restarted.'
            ),
            'subsense_required_bg_samples': (
                'Number of matching samples required to classify a pixel as background '
                '(#_min). Lower values make the detector more sensitive. '
                'Applied when the SuBSENSE model is created or restarted.'
            ),
            'subsense_samples_for_moving_avgs': (
                'Number of samples used to compute learning rate moving averages. '
                'Affects how quickly the model adapts. '
                'Applied when the SuBSENSE model is created or restarted.'
            ),
            'subsense_morph_open_size': (
                'Elliptical MORPH_OPEN kernel size for SuBSENSE. '
                'Removes small noise. Set to 0 to disable.'
            ),
            'subsense_morph_close_size': (
                'Elliptical MORPH_CLOSE kernel size for SuBSENSE. '
                'Joins broken parts of objects. Set to 0 to disable.'
            ),
            'ocsort_det_thresh': (
                'Detection confidence threshold. Detections above this are used for '
                'first-round association. We use fixed score 0.8 for all blobs.'
            ),
            'tracker_max_age': (
                'Frames a confirmed track is kept without detection before it is '
                'retired. Applies to both trackers; its id leaves the banner on '
                'retirement.'
            ),
            'ocsort_min_hits': (
                'Minimum hits to confirm a track (confirm N).'
            ),
            'ocsort_iou_threshold': (
                'IoU threshold for first-round association.'
            ),
            'ocsort_delta_t': (
                'Time steps for velocity estimation (observation history).'
            ),
            'ocsort_asso_func': (
                'IoU metric for association (iou, giou, ciou, diou, ct_dist).'
            ),
            'ocsort_inertia': (
                'Weight for velocity direction consistency (0=disable).'
            ),
            'ocsort_use_byte': (
                'Enable second-round association for low-confidence detections (BYTE).'
            ),
        }
        spin = NoWheelSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(self.settings_values[key])
        spin.setKeyboardTracking(False)
        spin.valueChanged.connect(lambda value, setting=key: self._setting_changed(setting, value))
        tooltip = '{}\nMinimum: {}\nMaximum: {}'.format(
            descriptions[key],
            minimum,
            maximum,
        )
        spin.setToolTip(tooltip)
        row_widget = QWidget()
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        text = QLabel(label)
        text.setToolTip(tooltip)
        row.addWidget(text)
        row.addStretch(1)
        row.addWidget(spin)
        layout.addWidget(row_widget)
        self._register_copyable_row(
            row_widget,
            text,
            lambda field=spin: field.value(),
        )
        return spin

    def _add_double(
        self,
        layout,
        label,
        minimum,
        maximum,
        key,
        step=0.1,
        description=None,
    ):
        descriptions = {
            'mog2_background_ratio': (
                'Background threshold ratio used to decide when a component becomes '
                'part of the background model.'
            ),
            'mog2_var_threshold': (
                'Squared Mahalanobis distance threshold for classifying a pixel as '
                'foreground.'
            ),
            'mog2_var_threshold_gen': (
                'Squared Mahalanobis distance threshold for matching a sample to an '
                'existing Gaussian component.'
            ),
            'mog2_var_init': 'Initial variance assigned to newly created Gaussian components.',
            'mog2_var_min': 'Lower bound for the variance of Gaussian components.',
            'mog2_var_max': 'Upper bound for the variance of Gaussian components.',
            'mog2_complexity_reduction': (
                'Pruning strength for low-weight Gaussian components. 0 disables '
                'complexity reduction.'
            ),
            'mog2_shadow_threshold': (
                'Shadow color-similarity threshold. Higher values allow more pixel '
                'variation when classifying shadows.'
            ),
            'mog2_learning_rate': (
                'Rate used to update the MOG2 background model on each frame.'
            ),
        }
        spin = NoWheelDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setKeyboardTracking(False)
        spin.setValue(self.settings_values[key])
        spin.valueChanged.connect(
            lambda value, setting=key: self._setting_changed(setting, value)
        )
        tooltip = '{}\nMinimum: {}\nMaximum: {}'.format(
            description or descriptions[key],
            minimum,
            maximum,
        )
        spin.setToolTip(tooltip)
        row_widget = QWidget()
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        text = QLabel(label)
        text.setToolTip(tooltip)
        row.addWidget(text)
        row.addStretch(1)
        row.addWidget(spin)
        layout.addWidget(row_widget)
        self._register_copyable_row(
            row_widget,
            text,
            lambda field=spin: field.value(),
        )
        return spin

    def _add_check(self, layout, label, key, description):
        row_widget = QWidget()
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        checkbox = QCheckBox(label)
        checkbox.setChecked(self.settings_values[key])
        checkbox.setToolTip(description)
        checkbox.toggled.connect(
            lambda checked, setting=key: self._setting_changed(setting, checked)
        )
        row.addWidget(checkbox)
        row.addStretch(1)
        layout.addWidget(row_widget)
        self._register_copyable_row(
            row_widget,
            checkbox,
            lambda field=checkbox: 'Enabled' if field.isChecked() else 'Disabled',
        )
        return checkbox

    def _add_combo(self, layout, label, key, options, description):
        combo = QComboBox()
        for option_label, value in options:
            combo.addItem(option_label, value)
        combo.setCurrentIndex(combo.findData(self.settings_values[key]))
        combo.setToolTip(description)
        combo.currentIndexChanged.connect(
            lambda _index, setting=key, field=combo: self._setting_changed(
                setting,
                field.currentData(),
            )
        )
        row_widget = QWidget()
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        text = QLabel(label)
        text.setToolTip(description)
        row.addWidget(text)
        row.addStretch(1)
        row.addWidget(combo)
        layout.addWidget(row_widget)
        self._register_copyable_row(
            row_widget,
            text,
            lambda field=combo: field.currentText(),
        )
        return combo

    def _constrain_mog2_variances(self, changed_key, changed_value):
        minimum = self.mog2_var_min.value()
        initial = self.mog2_var_init.value()
        maximum = self.mog2_var_max.value()
        if changed_key == 'mog2_var_min':
            minimum = changed_value
            maximum = max(maximum, minimum)
            initial = min(maximum, max(minimum, initial))
        elif changed_key == 'mog2_var_init':
            initial = changed_value
            minimum = min(minimum, initial)
            maximum = max(maximum, initial)
        else:
            maximum = changed_value
            minimum = min(minimum, maximum)
            initial = min(maximum, max(minimum, initial))

        values = {
            'mog2_var_min': minimum,
            'mog2_var_init': initial,
            'mog2_var_max': maximum,
        }
        fields = {
            'mog2_var_min': self.mog2_var_min,
            'mog2_var_init': self.mog2_var_init,
            'mog2_var_max': self.mog2_var_max,
        }
        for key, value in values.items():
            field = fields[key]
            if field.value() != value:
                field.blockSignals(True)
                field.setValue(value)
                field.blockSignals(False)
                self._setting_changed(key, value)

    def _restore_controls(self):
        self.background_frames.setValue(self.settings_values['background_frames'])
        self.signal_frames.setValue(self.settings_values['signal_frames'])
        self.artifact_sensitivity.setValue(self.settings_values['artifact_sensitivity'])
        self.artifact_stable_frames.setValue(self.settings_values['artifact_stable_frames'])
        self.threshold.setValue(self.settings_values['threshold'])
        self.min_area.setValue(self.settings_values['min_area'])
        self.max_area.setValue(self.settings_values['max_area'])
        self.fill_ratio.setValue(self.settings_values['fill_ratio'])
        self.tracker_iou_threshold.setValue(
            self.settings_values['tracker_iou_threshold']
        )
        self.tracker_ioumin_threshold.setValue(
            self.settings_values['tracker_ioumin_threshold']
        )
        self.tracker_confirm_n.setValue(self.settings_values['tracker_confirm_n'])
        self.tracker_confirm_m.setValue(self.settings_values['tracker_confirm_m'])
        self.tracker_max_age.setValue(self.settings_values['tracker_max_age'])
        self.tracker_displacement_pct.setValue(
            self.settings_values['tracker_displacement_pct']
        )
        self.background_adaptation.setValue(self.settings_values['background_adaptation'])
        for key, field in self._mog2_numeric_fields().items():
            field.setValue(self.settings_values[key])
        self.mog2_detect_shadows.setChecked(
            self.settings_values['mog2_detect_shadows']
        )
        self.gsoc_motion_compensation.setCurrentIndex(
            self.gsoc_motion_compensation.findData(
                self.settings_values['gsoc_motion_compensation']
            )
        )
        for key, field in self._gsoc_numeric_fields().items():
            field.setValue(self.settings_values[key])
        self.corruption_laplacian_threshold.setValue(
            self.settings_values['corruption_laplacian_threshold']
        )
        self.corruption_gradient_std_threshold.setValue(
            self.settings_values['corruption_gradient_std_threshold']
        )
        self.rtsp_transport.setCurrentIndex(
            self.rtsp_transport.findData(self.settings_values['rtsp_transport'])
        )
        self.rtsp_open_timeout.setValue(
            self.settings_values['rtsp_open_timeout_s']
        )
        self.wind_stabilization.setChecked(self.settings_values['wind_stabilization'])
        self.morph_open_size.setValue(self.settings_values['morph_open_size'])
        self.morph_close_size.setValue(self.settings_values['morph_close_size'])

    def _parameter_controls(self):
        return {
            'background_frames': self.background_frames,
            'signal_frames': self.signal_frames,
            'artifact_sensitivity': self.artifact_sensitivity,
            'artifact_stable_frames': self.artifact_stable_frames,
            'threshold': self.threshold,
            'min_area': self.min_area,
            'max_area': self.max_area,
            'fill_ratio': self.fill_ratio,
            'tracker_iou_threshold': self.tracker_iou_threshold,
            'tracker_ioumin_threshold': self.tracker_ioumin_threshold,
            'tracker_confirm_n': self.tracker_confirm_n,
            'tracker_confirm_m': self.tracker_confirm_m,
            'tracker_displacement_pct': self.tracker_displacement_pct,
            'tracker_max_age': self.tracker_max_age,
            'ocsort_det_thresh': self.ocsort_det_thresh,
            'ocsort_min_hits': self.ocsort_min_hits,
            'ocsort_iou_threshold': self.ocsort_iou_threshold,
            'ocsort_delta_t': self.ocsort_delta_t,
            'ocsort_asso_func': self.ocsort_asso_func,
            'ocsort_inertia': self.ocsort_inertia,
            'ocsort_use_byte': self.ocsort_use_byte,
            'background_adaptation': self.background_adaptation,
            'mog2_detect_shadows': self.mog2_detect_shadows,
            'wind_stabilization': self.wind_stabilization,
            'morph_open_size': self.morph_open_size,
            'morph_close_size': self.morph_close_size,
            **self._mog2_numeric_fields(),
            **self._gsoc_fields(),
            'rtsp_transport': self.rtsp_transport,
            'rtsp_open_timeout_s': self.rtsp_open_timeout,
            'corruption_laplacian_threshold': self.corruption_laplacian_threshold,
            'corruption_gradient_std_threshold': (
                self.corruption_gradient_std_threshold
            ),
        }

    def _reset_parameters(self):
        defaults = {
            key: value
            for key, value in DEFAULT_SETTINGS.items()
            if key != 'processing_max_dimension'
        }
        self.settings_values.update(defaults)
        for key, field in self._parameter_controls().items():
            previous_signals_blocked = field.blockSignals(True)
            try:
                default = defaults[key]
                if isinstance(field, QComboBox):
                    field.setCurrentIndex(field.findData(default))
                elif isinstance(field, QCheckBox):
                    field.setChecked(default)
                else:
                    field.setValue(default)
            finally:
                field.blockSignals(previous_signals_blocked)

        for key, value in defaults.items():
            self.settings_store.setValue(key, value)
        if self.worker is not None and self.worker.isRunning():
            self.worker.update_settings(self.settings_values)

    def _setting_changed(self, key, value):
        self.settings_values[key] = value
        self.settings_store.setValue(key, value)
        if self.worker is not None and self.worker.isRunning():
            self.worker.update_settings(self.settings_values)
        if key == 'tracker_type':
            self._update_algorithm_controls()

    def _save_parameters(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            'Save parameters',
            'frameguard_params.json',
            'JSON files (*.json);;All files (*)',
        )
        if not path:
            return
        try:
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump(self._settings_snapshot(), handle, indent=2)
        except OSError as error:
            QMessageBox.warning(self, 'Save failed', str(error))
            return
        self._set_status('Parameters saved to {}'.format(path))

    def _load_parameters(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            'Load parameters',
            '',
            'JSON files (*.json);;All files (*)',
        )
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                loaded = json.load(handle)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, 'Load failed', str(error))
            return
        if not isinstance(loaded, dict):
            QMessageBox.warning(
                self,
                'Invalid file',
                'The file does not contain a valid parameter object.',
            )
            return
        settings = dict(DEFAULT_SETTINGS)
        for key, default in DEFAULT_SETTINGS.items():
            if key not in loaded:
                continue
            value = loaded[key]
            try:
                if isinstance(default, bool):
                    settings[key] = bool(value)
                elif isinstance(default, float):
                    settings[key] = float(value)
                else:
                    settings[key] = int(value)
            except (TypeError, ValueError):
                settings[key] = default
        settings = self._sanitize_settings(settings)
        self.settings_values = settings
        for key, value in settings.items():
            self.settings_store.setValue(key, value)
        self._restore_controls()
        if self.worker is not None and self.worker.isRunning():
            self.worker.update_settings(self.settings_values)
        self._set_status('Parameters loaded from {}'.format(path))

    def _settings_snapshot(self):
        return dict(self.settings_values)

    def _mog2_numeric_fields(self):
        return {
            'mog2_history': self.mog2_history,
            'mog2_mixtures': self.mog2_mixtures,
            'mog2_background_ratio': self.mog2_background_ratio,
            'mog2_var_threshold': self.mog2_var_threshold,
            'mog2_var_threshold_gen': self.mog2_var_threshold_gen,
            'mog2_var_init': self.mog2_var_init,
            'mog2_var_min': self.mog2_var_min,
            'mog2_var_max': self.mog2_var_max,
            'mog2_complexity_reduction': self.mog2_complexity_reduction,
            'mog2_shadow_value': self.mog2_shadow_value,
            'mog2_shadow_threshold': self.mog2_shadow_threshold,
            'mog2_learning_rate': self.mog2_learning_rate,
            'preprocessing_blur_size': self.mog2_preprocessing_blur_size,
        }

    def _gsoc_numeric_fields(self):
        return {
            'gsoc_samples': self.gsoc_samples,
            'gsoc_replace_rate': self.gsoc_replace_rate,
            'gsoc_propagation_rate': self.gsoc_propagation_rate,
            'gsoc_hits_threshold': self.gsoc_hits_threshold,
            'gsoc_alpha': self.gsoc_alpha,
            'gsoc_beta': self.gsoc_beta,
            'gsoc_blinking_suppression_decay': self.gsoc_blinking_suppression_decay,
            'gsoc_blinking_suppression_multiplier': (
                self.gsoc_blinking_suppression_multiplier
            ),
            'gsoc_noise_removal_background': self.gsoc_noise_removal_background,
            'gsoc_noise_removal_foreground': self.gsoc_noise_removal_foreground,
            'gsoc_learning_rate': self.gsoc_learning_rate,
            'gsoc_warmup_frames': self.gsoc_warmup_frames,
            'preprocessing_blur_size': self.gsoc_preprocessing_blur_size,
            'morph_open_size': self.morph_open_size,
            'morph_close_size': self.morph_close_size,
        }

    def _gsoc_fields(self):
        return {
            'gsoc_motion_compensation': self.gsoc_motion_compensation,
            **self._gsoc_numeric_fields(),
        }

    def _subsense_fields(self):
        return {
            'subsense_rel_lbsp_threshold': self.subsense_rel_lbsp_threshold,
            'subsense_desc_dist_threshold_offset': self.subsense_desc_dist_threshold_offset,
            'subsense_min_color_dist_threshold': self.subsense_min_color_dist_threshold,
            'subsense_bg_samples': self.subsense_bg_samples,
            'subsense_required_bg_samples': self.subsense_required_bg_samples,
            'subsense_samples_for_moving_avgs': self.subsense_samples_for_moving_avgs,
            'subsense_morph_open_size': self.subsense_morph_open_size,
            'subsense_morph_close_size': self.subsense_morph_close_size,
        }

    def _choose_video(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            'Open video',
            '',
            'Video files (*.avi *.mp4 *.mov *.mkv *.m4v);;All files (*)',
        )
        if path:
            self._start_video(path)

    def _choose_output(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            'Save annotated video',
            self.output_path.text() or 'output.avi',
            'AVI video (*.avi)',
        )
        if path:
            if not path.lower().endswith('.avi'):
                path += '.avi'
            self.output_path.setText(path)
            self.output_path_custom = True

    def _mark_custom_output(self, text):
        self.output_path_custom = text != 'output.avi'

    def _start_camera(self, camera_index):
        if self._ensure_stopped():
            self._start_worker('camera', camera_index, '', None)

    def _start_rtsp(self):
        url = self.rtsp_url.text().strip()
        if not is_valid_rtsp_url(url):
            QMessageBox.warning(
                self,
                'Invalid RTSP URL',
                'Enter a valid rtsp:// or rtsps:// URL with a camera host.',
            )
            return
        if self._ensure_stopped():
            self._start_worker(
                'rtsp',
                url,
                '',
                None,
                self.rtsp_transport.currentData(),
            )

    def _start_video(self, path, output=None, fps=None):
        if not self._ensure_stopped():
            return
        source_path = Path(path)
        if not source_path.is_file():
            QMessageBox.warning(self, 'Video unavailable', 'File not found:\n{}'.format(path))
            return
        if output:
            output_path = Path(output)
            if output_path.suffix.lower() != '.avi':
                output_path = Path(str(output_path) + '.avi')
            self.output_path.setText(str(output_path))
        elif not self.output_path_custom:
            self.output_path.setText(
                str(source_path.with_name(source_path.stem + '_detected.avi'))
            )
        output_path = Path(self.output_path.text().strip() or 'output.avi')
        if output_path.suffix.lower() != '.avi':
            output_path = Path(str(output_path) + '.avi')
            self.output_path.setText(str(output_path))
        if source_path.resolve() == output_path.resolve():
            QMessageBox.warning(
                self,
                'Invalid output path',
                'The output video cannot replace the input video.',
            )
            return
        self._start_worker('video', str(source_path), str(output_path), fps)

    def _start_worker(self, source_type, source, output_path, output_fps, rtsp_transport='tcp'):
        self._last_error = None
        if source_type == 'camera':
            self.current_source = 'Webcam {}'.format(source)
        elif source_type == 'rtsp':
            self.current_source = 'IP camera (RTSP)'
        else:
            self.current_source = Path(source).name
        self.worker_source_type = source_type
        self.source_label.setText(self.current_source)
        self.last_frame_sequence = 0
        self._last_display_sequence = 0
        self._last_info_sequence = 0
        self._display_fps = 0.0
        self._last_display_refresh = None
        worker = CaptureWorker(
            source_type,
            source,
            output_path,
            self._settings_snapshot(),
            output_fps,
            self.screenshot_writer,
            self.selected_algorithm,
            rtsp_transport,
            self.canvas.ignore_regions,
        )
        self.worker = worker
        worker.statusChanged.connect(
            lambda message, source_worker=worker: (
                self._set_status(message)
                if source_worker is self.worker
                else None
            )
        )
        worker.errorOccurred.connect(
            lambda message, source_worker=worker: (
                self._show_error(message)
                if source_worker is self.worker
                else None
            )
        )
        worker.alertRaised.connect(
            lambda message, source_worker=worker: (
                self._show_alert(message)
                if source_worker is self.worker
                else None
            )
        )
        worker.finished.connect(
            lambda source_worker=worker: self._worker_finished(source_worker)
        )
        worker.start()
        self._set_running_controls(True)
        self.status_chip.setText('CONNECTING')
        self._stop_alarm()
        self.alert_banner.setText('Monitoring started')
        self.alert_banner.setProperty('alert', False)
        self.alert_banner.style().unpolish(self.alert_banner)
        self.alert_banner.style().polish(self.alert_banner)

    def _ensure_stopped(self):
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(
                self,
                'Source already active',
                'Stop the current source before opening another one.',
            )
            return False
        return True

    def _send_command(self, command):
        if self.worker is not None and self.worker.isRunning():
            self.worker.request(command)

    def _start_or_cancel_detection(self):
        if (
            self.worker is None
            or not self.worker.isRunning()
            or self.worker_source_type not in ('camera', 'rtsp')
        ):
            return
        if self.selected_algorithm in ('mog2', 'gsoc', 'subsense'):
            self._send_command('start_detection')
            self.start_detection_button.setText('Detection active')
            self.start_detection_button.setEnabled(False)
            return
        if self.start_detection_button.text() == 'Cancel calibration':
            self._send_command('cancel_calibration')
            self.start_detection_button.setText('Enable detection')
            self.background_frames.setEnabled(True)
        else:
            self._send_command('start_detection')
            self.start_detection_button.setText('Cancel calibration')

    def _disable_detection(self):
        self._send_command('disable_detection')
        self.start_detection_button.setText('Enable detection')
        self.start_detection_button.setEnabled(True)

    def _toggle_pause(self):
        if (
            self.worker is None
            or not self.worker.isRunning()
            or self.worker_source_type != 'video'
        ):
            return
        self._send_command('pause')
        if self.pause_button.text() == 'Pause video processing':
            self.pause_button.setText('Resume video processing')
        else:
            self.pause_button.setText('Pause video processing')

    def _toggle_show_masks(self):
        self.canvas.toggle_show_regions()
        self._set_status(
            'Ignore masks visible' if self.canvas.show_regions else 'Ignore masks hidden'
        )

    def _clear_ignore_masks(self):
        self.canvas.clear_ignore_regions()
        self._set_status('Ignore masks cleared')

    def _stop_source(self):
        if self.worker is not None and self.worker.isRunning():
            self.worker.request('stop')
            self.status_chip.setText('STOPPING')

    def _worker_finished(self, finished_worker=None):
        if finished_worker is not None and finished_worker is not self.worker:
            return
        event_text = self.event_label.text().lower()
        if self._last_error is not None:
            self.status_chip.setText('ERROR')
        elif 'finished' in event_text:
            self.status_chip.setText('COMPLETE')
        elif 'stopped' in event_text:
            self.status_chip.setText('STOPPED')
        else:
            self.status_chip.setText('READY')
        self._set_running_controls(False)
        self.worker_source_type = None
        self.start_detection_button.setText('Enable detection')
        self.pause_button.setText('Pause video processing')

    def _set_running_controls(self, running):
        self.change_setup_button.setEnabled(not running)
        self.connect_camera_button.setEnabled(not running)
        self.connect_rtsp_button.setEnabled(not running)
        self.open_video_button.setEnabled(not running)
        self.camera_index.setEnabled(not running)
        self.rtsp_url.setEnabled(not running)
        self.stop_source_button.setEnabled(running)
        is_camera = running and self.worker_source_type in ('camera', 'rtsp')
        is_video = running and self.worker_source_type == 'video'
        is_mog2 = running and self.selected_algorithm == 'mog2'
        is_gsoc = running and self.selected_algorithm == 'gsoc'
        is_subsense = running and self.selected_algorithm == 'subsense'
        is_cvvideochange = running and self.selected_algorithm == 'cvvideochange'
        is_online_subtractor = is_mog2 or is_gsoc or is_subsense
        self.start_detection_button.setEnabled(is_camera)
        self.stop_detection_button.setEnabled(is_camera)
        self.merge_button.setEnabled(is_camera and not is_online_subtractor)
        self.pause_button.setEnabled(is_video)
        is_live_source = running and self.worker_source_type in ('camera', 'rtsp')
        self.background_frames.setEnabled(
            not is_online_subtractor
            and (not running or is_live_source)
        )
        self.signal_frames_control.setEnabled(not is_video and is_cvvideochange)
        for field in (self.artifact_sensitivity, self.artifact_stable_frames):
            field.setEnabled(not is_video)
        for field in (
            *self._mog2_numeric_fields().values(),
            self.mog2_detect_shadows,
        ):
            field.setEnabled(not running or is_mog2)
        for field in self._gsoc_fields().values():
            field.setEnabled(not running or is_gsoc)
        for field in self._subsense_fields().values():
            field.setEnabled(not running or is_subsense)
        if self.selected_algorithm == 'mog2':
            self.mog2_shadow_value.setEnabled(
                self.mog2_detect_shadows.isChecked()
                and (not running or is_mog2)
            )
        self.output_path.setEnabled(not running)
        self.output_browse_button.setEnabled(not running)

    def _set_status(self, message):
        self.event_label.setText(message)
        self.live_status.setText(message)
        if 'lost' in message.lower():
            self.status_chip.setText('SIGNAL LOST')
        elif 'finished' in message.lower():
            self.status_chip.setText('COMPLETE')
        elif 'stopped' in message.lower():
            self.status_chip.setText('STOPPED')
        elif 'paused' in message.lower():
            self.status_chip.setText('PAUSED')
        elif 'processing' in message.lower() or 'active' in message.lower():
            self.status_chip.setText('RUNNING')
        elif 'background' in message.lower():
            self.status_chip.setText('CALIBRATING')
        else:
            self.status_chip.setText('CONNECTED')

    def _show_error(self, message):
        self._last_error = message
        self.status_chip.setText('ERROR')
        self.event_label.setText(message)
        QMessageBox.critical(self, 'Processing error', message)

    def _show_alert(self, message):
        print(message)
        self.event_label.setText(message)
        self._start_alarm()

    def _start_alarm(self):
        if self._alarm_active:
            return
        self._alarm_active = True
        if winsound is None:
            return
        try:
            winsound.PlaySound(
                'SystemExclamation',
                winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_LOOP,
            )
        except Exception:
            pass

    def _stop_alarm(self):
        if not self._alarm_active:
            return
        self._alarm_active = False
        if winsound is None:
            return
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass

    def _confirm_change(self):
        self._stop_alarm()
        self._set_status('Change acknowledged · alarm silenced')

    def _screenshots_saved(self, event_number, saved_count):
        if self.session_dir is None:
            return
        session_path = self.session_dir.relative_to(Path(__file__).resolve().parent)
        self.event_label.setText(
            'Saved {} PNG frame(s) for event {:03d} · {}'.format(
                saved_count,
                event_number,
                session_path,
            )
        )

    def _show_screenshot_error(self, message):
        self._last_error = message
        self.status_chip.setText('ERROR')
        self.event_label.setText(message)
        QMessageBox.critical(self, 'Screenshot save error', message)

    def _update_display_fps(self):
        now = time.perf_counter()
        if self._last_display_refresh is not None:
            elapsed = max(now - self._last_display_refresh, 1e-6)
            instantaneous = 1.0 / elapsed
            self._display_fps = (
                instantaneous
                if self._display_fps == 0
                else 0.9 * self._display_fps + 0.1 * instantaneous
            )
        self._last_display_refresh = now
        self._set_metric_text(
            self.display_fps_chip, '{:.1f} FPS'.format(self._display_fps)
        )

    def _set_latency_labels(self, display, metrics):
        captured_at = float(display.get('captured_at', 0.0))
        display_ms = (
            max(0.0, (time.perf_counter() - captured_at) * 1000.0)
            if captured_at > 0
            else 0.0
        )
        alert_ms = float(metrics.get('alert_latency_ms', 0.0))
        self._set_metric_text(
            self.display_latency_label, 'Display {:.0f} ms'.format(display_ms)
        )
        self._set_metric_text(
            self.latency_label, 'alert {:.0f} ms'.format(alert_ms)
        )
        self._set_metric_text(
            self.dropped_frames_label,
            'dropped {}'.format(int(metrics.get('dropped_frames', 0))),
        )
        self._set_metric_text(
            self.processing_fps_label,
            'process {:.1f} FPS'.format(float(metrics.get('processing_fps', 0.0))),
        )
        timings = metrics.get('stage_timings') or {}
        self._set_metric_text(
            self.stage_timing_label,
            'Stages ' + ', '.join(
                '{}={:.2f}'.format(stage, value)
                for stage, value in timings.items()
            ) if timings else 'Stages —',
        )

    def _apply_frame_info(self, info):
        self.live_status.setText(info['state'])
        if info['state'].startswith('WARMING UP'):
            self.status_chip.setText('CALIBRATING')
            self.start_detection_button.setText('Cancel calibration')
            self.start_detection_button.setEnabled(True)
        elif info['state'] == 'DETECTION ACTIVE':
            self.status_chip.setText('DETECTING')
            self.background_frames.setEnabled(
                self.selected_algorithm not in ('mog2', 'gsoc')
            )
            self.start_detection_button.setText('Detection active')
            self.start_detection_button.setEnabled(False)
        elif self.worker_source_type in ('camera', 'rtsp'):
            self.status_chip.setText('LIVE')
            self.background_frames.setEnabled(
                self.selected_algorithm not in ('mog2', 'gsoc')
            )
            if self.start_detection_button.text() not in (
                'Cancel calibration',
                'Detection active',
            ):
                self.start_detection_button.setText('Enable detection')
                self.start_detection_button.setEnabled(True)
        else:
            self.status_chip.setText('PROCESSING')
        self._set_metric_text(self.fps_chip, '{:.1f} FPS'.format(info['fps']))
        self.region_count.setText(
            '{} region{}'.format(info['nblobs'], '' if info['nblobs'] == 1 else 's')
        )
        if info['total_frames']:
            self.frame_label.setText(
                'Frame {:,} / {:,}'.format(info['frame_index'], info['total_frames'])
            )
        else:
            self.frame_label.setText('Frame {:,}'.format(info['frame_index']))
        metrics = info.get('metrics')
        if metrics is not None:
            self._set_latency_labels(
                {'captured_at': metrics.get('captured_at', 0.0)}, metrics
            )
        active_ids = list(info.get('active_ids', []))
        if active_ids:
            banner_text = 'New moving object detected · {}'.format(
                ', '.join('#{}'.format(track_id) for track_id in active_ids)
            )
            if (
                self.alert_banner.text() != banner_text
                or not self.alert_banner.property('alert')
            ):
                self.alert_banner.setText(banner_text)
                self.alert_banner.setProperty('alert', True)
                self.alert_banner.style().unpolish(self.alert_banner)
                self.alert_banner.style().polish(self.alert_banner)
        elif self.alert_banner.property('alert'):
            self.alert_banner.setText('Monitoring · no confirmed change')
            self.alert_banner.setProperty('alert', False)
            self.alert_banner.style().unpolish(self.alert_banner)
            self.alert_banner.style().polish(self.alert_banner)
        if info['artifact_suspicious']:
            self.event_label.setText('Abrupt frame · background update held')

    def _refresh_frame(self):
        worker = self.worker
        if worker is None or not worker.isRunning():
            return

        if self.worker_source_type in ('camera', 'rtsp'):
            display = worker.take_display_frame()
            if display is not None and display['sequence'] != self._last_display_sequence:
                self._last_display_sequence = display['sequence']
                overlay = worker.take_overlay()
                age = max(
                    0,
                    display['sequence'] - int(overlay.get('sequence', display['sequence'])),
                )
                self.canvas.set_frame(
                    display['frame'],
                    overlay_boxes=overlay.get('boxes', []),
                    overlay_age=age,
                )
                self._update_display_fps()
                self._set_latency_labels(display, worker.take_metrics())

        latest = worker.take_latest_frame()
        if latest is None or latest['sequence'] == self.last_frame_sequence:
            return
        self.last_frame_sequence = latest['sequence']
        if self.worker_source_type not in ('camera', 'rtsp'):
            self.canvas.set_frame(latest['frame'])
            self._update_display_fps()
        self._apply_frame_info(latest['info'])

    def _apply_styles(self):
        self.setStyleSheet(
            """
            QWidget {
                background: #0b1220;
                color: #e6edf7;
                font-family: "Segoe UI";
                font-size: 13px;
            }
            QFrame#card {
                background: #111b2b;
                border: 1px solid #24334a;
                border-radius: 12px;
            }
            QWidget#copySelectableRow[copySelected="true"] {
                background: #1b2c45;
                border: 1px solid #6aa9ee;
                border-radius: 5px;
            }
            QLabel#brandTitle {
                color: #f1f5fb;
                font-size: 22px;
                font-weight: 700;
                letter-spacing: 2px;
            }
            QLabel#brandSubtitle, QLabel#cardHeading {
                color: #8da3c1;
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 1.2px;
            }
            QLabel#sectionTitle {
                color: #f1f5fb;
                font-size: 16px;
                font-weight: 600;
            }
            QLabel#mutedLabel, QLabel#hintLabel {
                color: #8da0ba;
                font-size: 11px;
            }
            QLabel#metricLabel {
                color: #b7c8df;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#statusChip, QLabel#fpsChip {
                background: #15243a;
                border: 1px solid #2d4565;
                border-radius: 10px;
                color: #cfe0f8;
                font-size: 11px;
                font-weight: 700;
                padding: 8px 12px;
            }
            QLabel#fpsChip { color: #83e1bd; }
            QLabel#alertBanner {
                background: #14243a;
                border: 1px solid #284465;
                border-radius: 9px;
                color: #b7d1ef;
                font-weight: 600;
                padding: 10px 14px;
            }
            QLabel#alertBanner[alert="true"] {
                background: #431e27;
                border-color: #9d3948;
                color: #ffced2;
            }
            QWidget#videoCanvas {
                background: #080d16;
                border: 1px solid #24334a;
                border-radius: 12px;
            }
            QPushButton {
                background: #1c2a3e;
                border: 1px solid #30445f;
                border-radius: 8px;
                color: #e6edf7;
                min-height: 36px;
                padding: 0 12px;
                text-align: left;
            }
            QPushButton:hover { background: #263a55; }
            QPushButton:disabled { color: #607087; background: #141d2a; }
            QPushButton#primaryButton {
                background: #167a68;
                border-color: #209a7e;
                color: white;
                font-weight: 700;
            }
            QPushButton#primaryButton:hover { background: #1b927b; }
            QPushButton#dangerButton {
                background: #38202a;
                border-color: #6b3542;
                color: #ffd5d9;
            }
            QSpinBox, QDoubleSpinBox, QLineEdit, QComboBox {
                background: #0b1422;
                border: 1px solid #2b3d56;
                border-radius: 6px;
                color: #e6edf7;
                min-height: 30px;
                padding: 0 7px;
                selection-background-color: #167a68;
            }
            QSpinBox:focus, QLineEdit:focus { border-color: #2aa88d; }
            QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }
            QScrollBar:vertical {
                background: #0b1220;
                width: 8px;
                margin: 0;
            }
            QScrollBar::handle:vertical {
                background: #30445f;
                border-radius: 4px;
                min-height: 25px;
            }
            """
        )

    def closeEvent(self, event):
        self._stop_alarm()
        self.settings_store.sync()
        if self.worker is not None and self.worker.isRunning():
            self.worker.request('stop')
            if not self.worker.wait(2500):
                QMessageBox.warning(
                    self,
                    'Stopping source',
                    'The camera or video source is still shutting down.',
                )
                event.ignore()
                return
        if self.screenshot_writer is not None and self.screenshot_writer.isRunning():
            if not self.screenshot_writer.stop_saving():
                QMessageBox.warning(
                    self,
                    'Saving screenshots',
                    'Event screenshots are still being saved.',
                )
                event.ignore()
                return
        event.accept()


def parse_arguments(argv):
    parser = argparse.ArgumentParser(description='Real-time change detection')
    parser.add_argument('-i', '--input', help='open a video file')
    parser.add_argument(
        '-w',
        '--webcam',
        nargs='?',
        const=0,
        type=int,
        help='connect to a webcam (default index: 0)',
    )
    parser.add_argument('-o', '--output', default='output', help='annotated AVI output path')
    parser.add_argument('-f', '--fps', type=float, help='output video frame rate')
    parser.add_argument('-b', '--bg-init', type=int, help='background initialization frames')
    parser.add_argument('-nl', '--no-loop', action='store_true', help='process a video once')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_arguments(sys.argv[1:] if argv is None else argv)
    if args.input and args.webcam is not None:
        raise SystemExit('Choose either a video file or a webcam, not both.')
    if args.bg_init is not None and args.bg_init <= 0:
        raise SystemExit('Background initialization frame count must be positive.')
    if args.fps is not None and args.fps <= 0:
        raise SystemExit('Output frame rate must be greater than zero.')

    app = QApplication(sys.argv[:1])
    app.setStyle('Fusion')
    app.setApplicationName('Frameguard')
    app.setOrganizationName('CVVideoChangeDetection')
    try:
        session_dir = create_session_directory()
    except OSError as exc:
        raise SystemExit(
            'Could not create the screenshots session folder: {}'.format(exc)
        ) from exc
    window = MainWindow(args, session_dir)
    if args.bg_init is not None:
        window.background_frames.setValue(args.bg_init)
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
