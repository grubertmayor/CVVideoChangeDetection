import mkl_compat  # noqa: F401  (must precede numpy import)
import argparse
import contextlib
import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import itertools
import threading
import time
import traceback
from collections import deque, namedtuple
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import cv2
import logging
import math
import numpy as np
from PySide6.QtCore import (
    QProcess,
    QProcessEnvironment,
    QEvent,
    QLocale,
    QSettings,
    QRect,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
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
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from analysis_stride import AnalysisStride
from frame_processor import (
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    OCSortTracker,
    SubsenseFrameProcessor,
)
from motion_confirmer import (
    REFERENCE_FPS,
    minimum_confirmed_speed_bodies_per_second,
)
from params import (
    DEFAULT_ALGORITHM,
    INTERNAL_KEYS,
    PARAM_SPECS,
    PIPELINE_ORDER,
    SHOW_NEW_BADGE,
    default_settings,
    LEGACY_MIN_AREA_KEY,
    LEGACY_SUBSENSE_MORPH_KEYS,
    migrate_min_area_settings,
    migrate_morphology_settings,
    migrate_night_settings,
    migrate_rtsp_timeout,
    RTSP_TIMEOUT_MIGRATION,
    rtsp_open_seconds,
    migrate_algorithm,
    migrate_warmup_settings,
    model_restart_keys,
    option_label,
    sanitize_settings,
    SUBSECTION_LABELS,
)
from roi import RoiState, normalize_rects, _clamp
from exposure_guard import WARMUP_REASON_EXPOSURE
import gst_support
import video_pairs
import video_reconnect
from rtsp_secrets import mask_rtsp_text, mask_rtsp_url  # noqa: F401  (re-exported)
from corruption import CORRUPTED, DEGRADED, RECOVERED, CorruptionFilter
from gst_capture import GstreamerOpenError, GstRtspCapture
from pyav_capture import PyAvOpenError, PyAvRtspCapture, srt_url
from event_snapshots import EventSnapshots, annotate, crop_rect, event_file_names
import alarm
from stabilizer import FrameStabilizer
from robot.journal import WARNING as JOURNAL_WARNING
from robot.secret_arg import by_env
from robot.cameras import Camera, Layout
from robot.journal import INFO as JOURNAL_INFO
from robot.robot_profiles import ProfileStore
from ui import detection_state, strings as S
from ui.actions import Actions, STOP_PAUSE
from ui.camera_session import CameraSession
from ui.extra_camera import ExtraCamera
from ui.global_hotkey import GlobalHotkey
from ui.journal_model import SOURCE_SCREEN, UiJournal
from ui.main_window import TAB_ROBOT, IpPage
from ui.panels import PanelMover
from ui.robot_control import RobotControl
from ui.robot_pages import RobotPages
from ui.action_bindings import ActionBindings, BindingsSection
from ui.driving_mode import DrivingMode
from ui.recording import VideoRecordControl
from ui.settings_pages import FilesPage, PrivacyPage, ServicePage
from sample_recorder import AFTER_S, BEFORE_S, SampleRecorder, samples_folder
from ui.detector_panels import DetectorCameraChoice, EventsGallery, SampleBox, StageTable
from ui.top_bar import BAD as CHIP_BAD, OFF as CHIP_OFF, OK as CHIP_OK, WARN as CHIP_WARN, set_chip
from ui.video_check import Source as VideoCheckSource, VideoCheckPage, setting_words
from ui import waiting_changes
from ui.waiting_changes import ALGORITHM, CAMERA, WaitingChanges, mark
from ui.video_plate import FFMPEG_TIP, MENU_TIP, STREAM_LABELS, VideoPlate, state_words, widest
from ui.wheel import keep_wheel_for_scrolling


FAST_PROCESSING_MAX_DIMENSION = 320

# Source-block controls are hand-written because this registry has no text type.
# They must never be hidden by the generated-row cleanup.
SOURCE_WIDGET_KEYS = frozenset({
    'rtsp_url',
    'rtsp_transport',
    'rtsp_open_timeout_s',
    'rtsp_stall_timeout_ms',
    'rtsp_reconnect_backoff_max_s',
    'rtsp_old_session_keep_s',
    'rtsp_latency_guard_ms',
    'rtsp_catchup_timeout_s',
    'rtsp_gap_hold',
    'capture_backend',
    'rtsp_udp_buffer_kb',
    'gst_latency_ms',
    'gst_decoder',
    'gst_drop_on_latency',
    'gst_retransmission',
    'weak_link_mode',
    'srt_latency_ms',
})
# S12 P1: 'video_pairs' (each backend + transport pair's own values) travels with the other video options
VIDEO_OPTIONS = sorted((SOURCE_WIDGET_KEYS - {'rtsp_url', 'rtsp_transport', 'weak_link_mode'}) | {'video_pairs'})


def camera_options(camera, options):
    """Only options consumed by this backend and transport can require a reopen."""
    backend = options['capture_backend']
    keys = {'capture_backend', 'rtsp_open_timeout_s', 'rtsp_stall_timeout_ms'}
    if camera.transport == 'srt':
        keys.add('srt_latency_ms')
    if backend == 'pyav':
        keys.update(('rtsp_gap_hold', 'rtsp_old_session_keep_s'))
    elif backend == 'gstreamer':
        keys.add('gst_decoder')
        if camera.transport == 'udp':
            keys.update(('gst_retransmission', 'rtsp_old_session_keep_s'))
    used = {key: options[key] for key in keys}
    # S12 P1: the values of this camera's own pair (another pair's change does not reopen it)
    used.update({'pair:' + key: value for key, value in video_pairs.values(options, backend, camera.transport).items()})
    return used

# S13 U6: rows of Налаштування -> Відео that only some pairs use
PAIR_ROWS = tuple(video_pairs.PAIR_KEYS) + ('rtsp_gap_hold', 'rtsp_old_session_keep_s', 'gst_decoder', 'gst_retransmission',
                                            'srt_latency_ms')
CAMERA_WINDOWS_KEY = 'ui/camera_windows/'          # + profile: where each camera window was left

LOG = logging.getLogger('app')
_LOG_INTERVAL_S = 10.0
_last_logged = {}
_last_logged_lock = threading.Lock()
_hud_problems = {}


def worker_hud_state(worker, key):
    """``worker.hud_state()`` as (state, detail), or None when the worker gives none (an empty or broken
    state: a stand-in or a worker being replaced). The problem is logged once per change for ``key``,
    never every frame; a good state clears it, so the next problem is logged again."""
    try:
        state, detail = worker.hud_state()
    except (TypeError, ValueError) as error:
        problem = '{}: {}'.format(type(error).__name__, error)
        if _hud_problems.get(key) != problem:
            _hud_problems[key] = problem
            LOG.warning('Video HUD (%s): no state from the worker: %s', key, problem)
        return None
    if _hud_problems.pop(key, None) is not None:
        LOG.info('Video HUD (%s): the worker state is back', key)
    return state, detail


# Latency guard: the lag must stay above the setting this long (a catch-up burst
# after a short hiccup is cleared by the reader's newest-frame drop on its own).
LATENCY_GUARD_HOLD_S = 0.5
# The lag baseline may creep up this fast to follow camera/PC clock drift; a
# real backlog grows hundreds of ms per second.
LAG_BASELINE_DRIFT_MS_PER_S = 10.0


def _log_rate_limited(key, message, *args):
    """LOG.warning at most once per _LOG_INTERVAL_S for ``key``."""
    now = time.monotonic()
    with _last_logged_lock:
        if now - _last_logged.get(key, -_LOG_INTERVAL_S) < _LOG_INTERVAL_S:
            return
        _last_logged[key] = now
    LOG.warning(message, *args)

# FFmpeg options the RTSP open passes (OpenCV format: key;value|key;value). Names checked
# against this OpenCV build's libavformat (>= 59: 'timeout' is the RTSP socket I/O timeout,
# 'stimeout' no longer exists).
FFMPEG_RTSP_OPTION_NAMES = frozenset({
    'rtsp_transport', 'fflags', 'flags', 'max_delay', 'reorder_queue_size', 'buffer_size',
    'timeout', 'rw_timeout', 'probesize', 'analyzeduration',
})
_FFMPEG_OPTION_WARNINGS = set()


def _opencv_avformat_major():
    match = re.search(r'avformat:\s+YES \((\d+)\.', cv2.getBuildInformation())
    return int(match.group(1)) if match else None


def supported_ffmpeg_options(options, avformat_major=None):
    """``options`` without names this libavformat does not know; each unknown name is logged once."""
    if avformat_major is None:
        avformat_major = _opencv_avformat_major()
    known = set(FFMPEG_RTSP_OPTION_NAMES)
    if avformat_major is not None and avformat_major < 59:
        # before FFmpeg 5 'timeout' meant the listen timeout; the socket I/O timeout was 'stimeout'
        known.discard('timeout')
        known.add('stimeout')
        if 'timeout' in options:
            options = dict(options)
            options['stimeout'] = options.pop('timeout')
    kept = {}
    for name, value in options.items():
        if name in known:
            kept[name] = value
        elif name not in _FFMPEG_OPTION_WARNINGS:
            _FFMPEG_OPTION_WARNINGS.add(name)
            LOG.warning('FFmpeg option %r is not supported by libavformat %s; skipped', name, avformat_major)
    return kept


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

# The registry is the single source of truth for defaults and limits.
DEFAULT_SETTINGS = default_settings()
# Optimised presets (tools/opt/stage6_final.py): presets/<name>.json, values + meta.
ROOT_DIR = Path(__file__).resolve().parent
PRESETS_DIR = ROOT_DIR / 'presets'
OPTIMAL_PRESETS = (
    ('subsense_day', 'SuBSENSE — день'),
    ('subsense_night', 'SuBSENSE — ніч'),
    ('gsoc_day', 'GSOC — день'),
    ('gsoc_night', 'GSOC — ніч'),
)


def load_optimal_preset(name):
    """(algorithm, {key: value}) of presets/<name>.json, registry keys only."""
    data = json.loads((PRESETS_DIR / '{}.json'.format(name)).read_text(encoding='utf-8'))
    meta = data.pop('meta', {}) or {}
    data = migrate_min_area_settings(data) if 'min_area' in data and 'min_area_px' not in data else data
    data = migrate_morphology_settings(data)
    if not data.get(RTSP_TIMEOUT_MIGRATION):
        migrate_rtsp_timeout(data)
    values = {key: value for key, value in data.items() if key in PARAM_SPECS}
    # every preset was tuned on gray SuBSENSE input (P2.2): applying one turns colour off
    values.setdefault('subsense_color_input', False)
    algorithm = meta.get('algorithm')
    return (migrate_algorithm(algorithm)[0] if algorithm else None), values

# Changes to registry 'restarts_model' keys reach a running worker only after
# this long without another such change, so one burst of edits costs one
# model reset (and one warm-up) instead of one per keystroke or arrow click.
MODEL_APPLY_DELAY_MS = 500
DECODER_MAX_HELD_FRAMES = 2.0         # S13 A7: a GStreamer decoder that keeps more frames is named as slow
HARDWARE_DECODER_SLOW_MS = 45.0       # ... and a hardware one above the software decoder's ~15 ms + 30 ms
MODEL_PENDING_STATUS = 'Зміни параметрів моделі буде застосовано…'

# Output of CaptureWorker._stabilized_detection_frame.  ``frame`` is None when
# the frame was corrupted (``corruption_reason`` then says why).
DetectionFrame = namedtuple(
    'DetectionFrame', ('frame', 'shift', 'corruption_reason', 'rereferenced')
)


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
    return parsed.scheme.lower() in ('rtsp', 'rtsps', 'srt') and bool(parsed.hostname)    # srt: S7 V7


def is_srt_url(value):
    return isinstance(value, str) and value.strip().lower().startswith('srt://')


SRT_NO_BACKEND = ('SRT ({}) у цій програмі читає лише PyAV, і лише якщо його FFmpeg має libsrt. Оберіть PyAV або '
                  'візьміть SRT через локальний шлюз: pixi run srt_gateway <srt-URL> — і підключайтесь до '
                  'rtsp://127.0.0.1:8564/robot (docs/weak_link_video.md)')
SRT_NO_LIBSRT = ('у FFmpeg цього PyAV немає SRT (libsrt). Візьміть SRT через локальний шлюз: pixi run srt_gateway '
                 '<srt-URL> — і підключайтесь до rtsp://127.0.0.1:8564/robot (docs/weak_link_video.md)')


def normalize_rtsp_transport(value):
    """Return the single transport selected by the user."""
    transport = str(value or 'tcp').lower()
    return transport if transport in ('tcp', 'udp') else 'tcp'


# Operator-facing frame states (CaptureWorker._frame_info).
STATE_WARMING_UP = 'ПРОГРІВАННЯ'
STATE_DETECTING = 'ДЕТЕКЦІЯ АКТИВНА'
STATE_PREVIEW = 'ПЕРЕГЛЯД НАЖИВО'
STATE_EXPOSURE = 'Зміна експозиції · прогрівання'


def state_of_detection(state):
    """off / warming / on of a frame's state text, None when it does not tell (a damaged frame)."""
    if state.startswith((STATE_WARMING_UP, STATE_EXPOSURE)):
        return detection_state.WARMING
    if state.startswith(STATE_DETECTING):
        return detection_state.ON
    return detection_state.OFF if state == STATE_PREVIEW else None

# rtsp_status accepts these internal keys (and any ready Ukrainian text).
RTSP_STATE_TEXT = {
    'connecting': 'підключення',
    'connected': 'підключено',
    'connection failed': 'не вдалося підключитися',
    'stream lost': 'потік втрачено',
    'restored': 'потік відновлено',
}


def _with_ids(boxes, ids):
    """Boxes as (x1, y1, x2, y2, track_id): the id rides along to the canvas label (None if unknown)."""
    ids = list(ids or [])
    if len(ids) != len(boxes):
        ids = [None] * len(boxes)
    return [tuple(box[:4]) + (track_id,) for box, track_id in zip(boxes, ids)]


def track_label_text(track_id):
    return S.NEW_OBJECT_LABEL if track_id is None else '{} #{}'.format(S.NEW_OBJECT_LABEL, track_id)


LAST_SOURCE_KEY = 'ui/last_source'        # S10 U2: the start window's last choice
HUD_KBPS_KEY = 'ui/hud_kbps'              # S10 U3: the old check box; read once and removed (_old_kbps_switch)
HUD_PLATE_ALPHA = 150                      # S15 V4: white letters stay readable on a white wall (contrast > 4.5)
ROI_HINT_CLASSIC = ('R або подвійний клік - режим редагування · ЛКМ+перетягування - додати · ПКМ - видалити · '
                    'потім «Ігнорувати вибрані зони»')
ROI_HINT_IP = ROI_HINT_CLASSIC
CHECK_URL_VARIABLE = 'FRAMEGUARD_CAMERA_URL'     # «Перевірити потік…»: the URL goes to the child by the environment
LAST_PROFILE_KEY = 'ui/last_profile'


def last_choice_text(source, profile, names):
    """«Останній: IP-камери і робот · robot2» (a profile that is gone says so)."""
    words = {'camera': S.SOURCE_WEBCAM, 'video': S.SOURCE_VIDEO, 'rtsp': S.SOURCE_IP}.get(source, source)
    if source == 'rtsp':
        if not profile:
            words += ' · ' + S.NO_ROBOT
        elif profile in names:
            words += ' · ' + profile
        else:
            words += ' · {} (профілю вже немає)'.format(profile)
    return S.LAST_CHOICE.format(words)


BOX_GAP_LINE_S = 5.0
SHADOW_LINE_S = 60.0
HELD_LINE_S = 5.0
HELD_REASONS = {'still': 'нічого нового в кадрі', 'restless': 'там постійно щось ворушиться'}
BOX_GAP_REASONS = {
    'frames': 'не було кадрів (зв’язок)',
    'reset': 'зміна яскравості',
    'mask': 'детектор його не бачив (сховався або злився з фоном)',
    'filtered': 'видима частина замала, її відкинув фільтр',
    'unconfirmed': 'на його місці був інший рух без доказу',
}


def box_gap_text(number, seconds, reason, back=True):
    """S13 T7: «Об’єкт #5: бокс зник на 2,1 с · причина: зміна яскравості»."""
    return ('Об’єкт #{}: бокс зник на {} с · причина: {}' if back else
            'Об’єкт #{}: бокс зник і за {} с не повернувся · причина: {}').format(
        number, '{:.1f}'.format(seconds).replace('.', ','), BOX_GAP_REASONS.get(reason, reason))


def box_gap_totals(gaps):
    """Tooltip lines of the detector metrics: every reason, how often, how long."""
    if not gaps:
        return 'Бокси об’єктів не зникали.'
    rows = sorted(gaps.items(), key=lambda item: -item[1][1])
    return 'Скільки разів бокс об’єкта зникав:\n' + '\n'.join(
        '{}: {} ({} с)'.format(BOX_GAP_REASONS.get(reason, reason), count, '{:.1f}'.format(total).replace('.', ','))
        for reason, (count, total) in rows)


def shadow_line_text(count):
    """The journal line of the shadow filter (S14 S)."""
    return 'Тінь або сонце, не об’єкт: відкинуто плям — {}'.format(count)


def held_line_text(number, why, more=0):
    """The journal line of an object the second look keeps back (S21)."""
    return 'Притримано об’єкт #{}: {}'.format(number, HELD_REASONS[why]) + (' (і ще {})'.format(more) if more else '')


def held_total_text(count):
    return 'Притримано перед тривогою (програма перепитала картинку, чи там справді щось нове): {}.'.format(count or 0)


def shadow_totals_text(shadows):
    dropped, doubt = shadows or (0, 0)
    return ('Плями, які детектор визнав тінню чи сонцем і не передав трекеру (рахується кожна пляма на кожному кадрі): '
            '{}. Плям на гладкому тлі, де відрізнити тінь від об’єкта не можна (вважаються об’єктами): {}.').format(dropped, doubt)


CLEANED_NAMES = {'same': 'місце вже як порожня сцена', 'soft': 'м’яка тінь біля об’єкта', 'lit': 'лише інше освітлення',
                 'uncovered': 'старе місце, звідки пішли'}
CAMERA_TURNED_LINE = 'Камеру зрушено, вчу фон заново'


def cleaned_text(cleaned):
    """How many parts of the mask each step of mask_cleaner removed (S15 D1)."""
    return 'Очищення маски прибрало зайвих частин: ' + ', '.join(
        '{} — {}'.format(name, (cleaned or {}).get(step, 0)) for step, name in CLEANED_NAMES.items()) + '.'


def _frame_time(details):
    """Seconds of a live frame for the trackers (S13 T1): the stream's own time on this PC's clock when it is known (what
    waited in a queue is not late motion), else the moment of capture."""
    captured_at = float(details.get('captured_at') or 0.0)
    if captured_at <= 0:
        return None
    return captured_at - float(details.get('stream_lag_ms') or 0.0) / 1000.0


def new_object_alert_text(track_id):
    """The alert line of a new confirmed track (event line, journal)."""
    return S.NEW_OBJECT_ALERT.format(track_id)


def regions_text(count):
    """«1 регіон», «3 регіони», «5 регіонів» (Ukrainian plural)."""
    count = int(count)
    if count % 10 == 1 and count % 100 != 11:
        form = S.REGIONS[1]
    elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        form = S.REGIONS[2]
    else:
        form = S.REGIONS[5]
    return form.format(count)


def track_label_rect(box, width, height, image):
    """Where a box label goes (all QRect, canvas px): on top of the box, or inside it at the image's top edge.

    Shifted left when it would leave the image on the right.
    """
    top = box.top() - height - 1          # clear of the 2 px box line
    if top < image.top():
        top = max(box.top(), image.top())
    left = min(box.left(), image.right() + 1 - width)
    left = max(left, image.left())
    return QRect(left, top, width, height)


def rtsp_status(transport, state):
    if str(transport).lower() == 'srt':
        return 'SRT · {}'.format(RTSP_STATE_TEXT.get(state, state))
    return 'RTSP · {} · {}'.format(
        normalize_rtsp_transport(transport).upper(),
        RTSP_STATE_TEXT.get(state, state),
    )


_NOT_RESPONDING = re.compile(r'timed out|timeout|\b(?:-138|10060|10061|10065|10051)\b|connection refused'
                             r'|no route to host|network is unreachable|failed to resolve|could not resolve'
                             r'|host is down|i/o error')


def camera_label(source, name=None):
    """How a camera is shown: «its name», else its URL with the host masked (203.0.*.*), the port as ****, the
    path and every credential or token left out (S7 V3)."""
    if name:
        return '«{}»'.format(name)
    try:
        parsed = urlsplit(str(source))
        host, port = parsed.hostname, parsed.port
    except ValueError:
        try:
            host, port = urlsplit(str(source)).hostname, True     # a bad port: still mask it
        except ValueError:
            return 'rtsp://…'
    if not host:
        return 'rtsp://…'
    from robot.privacy import mask_host
    return '{}://{}{}/…'.format(parsed.scheme or 'rtsp', mask_host(host), ':****' if port else '')


def mask_camera_text(text, source, name=None):
    """`text` with everything of `source` that identifies the camera replaced: the URL itself (any form),
    host, port, path, user, password and query values; other URLs and addresses masked as usual."""
    out = mask_rtsp_text(str(text or ''))
    label = camera_label(source, name)
    try:
        parsed = urlsplit(str(source))
        port = parsed.port               # raises for a typo such as ':70000' or ':554a'
    except ValueError:
        parsed, port = urlsplit(''), None
        _log_rate_limited('camera-mask', 'Camera URL does not parse; masking it as text only')
    if parsed is not None and parsed.hostname:
        out = re.sub(r'rtsps?://[^\s\'"()<>]*' + re.escape(parsed.hostname) + r'[^\s\'"()<>]*', label, out,
                     flags=re.I)
        secrets = [parsed.password, parsed.username, parsed.path.strip('/') if len(parsed.path) > 1 else None]
        secrets += [value for _key, value in parse_qsl(parsed.query) if value]
        for secret in sorted({x for x in secrets if x and len(x) >= 3}, key=len, reverse=True):
            out = out.replace(secret, '***')
        out = re.sub(re.escape(parsed.hostname) + (r':\d+' if port else ''), label, out, flags=re.I)
        if port:
            out = re.sub(r'(?<![\d.]){}(?!\d)'.format(port), '****', out)
    from robot.privacy import mask
    return mask(out)


def rtsp_connection_error(transport, error_text='', source='', name=None):
    """User-facing reason for a failed RTSP open (Ukrainian); the camera shown by name or masked (S7 V3).

    FFmpeg via OpenCV never passes the RTSP status (the app asks ffprobe, see
    ffmpeg_rtsp_failure_text); GStreamer reports a 461 as "No supported stream
    was found ... allow more transport protocols". Only a 461 suggests the other transport: a timeout or a
    refusal is the link, the tunnel or the address, and the other transport would fail the same way.
    """
    transport = normalize_rtsp_transport(transport)
    other = 'UDP' if transport == 'tcp' else 'TCP'
    text = str(error_text or '')
    lowered = text.lower()
    timeout = re.search(r'no frame within (\d+) ms', lowered)
    # status codes as whole numbers only: debug lines carry 'gstrtspsrc.c(6401)', ports, IPs
    if re.search(r'\b401\b|unauthorized', lowered):
        hint = ('Сервер відхилив доступ (RTSP 401 Unauthorized): перевірте логін, пароль '
                'або токен у URL.')
    elif re.search(r'\b461\b|unsupported transport|allow more transport protocols', lowered):
        hint = ('Камера не підтримує {0}: використайте {1} '
                '(відповідь RTSP 461 Unsupported Transport).').format(transport.upper(), other)
    elif re.search(r'\b404\b', lowered):
        hint = ('Камера не знає такого шляху (RTSP 404 Not Found): перевірте шлях після адреси в URL '
                '(наприклад, /Streaming/Channels/102 для другого потоку).')
    elif 'udp packets' in lowered or ('firewall' in lowered and transport == 'udp'):
        hint = ('UDP-пакети не надходять після PLAY (брандмауер або NAT). Спробуйте TCP або дозвольте '
                'вхідний UDP для {} у брандмауері Windows.').format(sys.executable)
    elif FFPROBE_OPENED_TEXT in text:
        hint = ('З’єднання з сервером нестабільне: дві спроби не вклалися в таймаут відкриття, а '
                'одразу після них потік відкрився. Запустіть ще раз; якщо повторюється, перевірте '
                'мережу або збільште «Таймаут відкриття RTSP».')
    elif timeout is not None:
        hint = ('Кадр не надійшов за {} мс. Таймаут відкриття має покривати з’єднання і один GOP '
                'камери (інтервал ключових кадрів): збільште «Таймаут відкриття RTSP» або зменште '
                'GOP у налаштуваннях камери.').format(timeout.group(1))
    elif _NOT_RESPONDING.search(lowered):
        hint = ("Не вдалося підключитися по {0}: камера не відповідає на RTSP ({0}) — перевірте зв'язок / "
                'тунель / адресу.').format(transport.upper())
    else:
        hint = "Не вдалося підключитися по {}: перевірте зв'язок / тунель / адресу.".format(transport.upper())
    if text:
        hint += ' Текст помилки: {}'.format(mask_camera_text(text.strip(), source, name)[:300])
    if source or name:
        hint += ' Камера: {}'.format(camera_label(source, name))
    return hint


FFPROBE_OPENED_TEXT = 'ffprobe opened the stream right after: the connection is unstable'


def _is_definite_rtsp_refusal(error_text):
    """The server answered with a final status (wrong login, transport, path): retrying cannot help."""
    return re.search(r'\b(401|403|404|461)\b|unauthorized|forbidden|not found|unsupported transport'
                     r'|allow more transport protocols', str(error_text).lower()) is not None


def _ffprobe_path():
    """ffprobe of the same environment (the FFmpeg that OpenCV uses), else from PATH."""
    bundled = Path(sys.executable).resolve().parent / 'Library' / 'bin' / 'ffprobe.exe'
    if bundled.is_file():
        return str(bundled)
    found = shutil.which('ffprobe')
    return found


def ffmpeg_rtsp_failure_text(url, transport, timeout_s):
    """Why FFmpeg could not open ``url``: ffprobe's error lines (masked), or '' if unknown.

    OpenCV hides the RTSP status (401, 461 ...); one ffprobe run with the same
    transport shows it. Used only for an open the user started.
    """
    probe = _ffprobe_path()
    if probe is None:
        return ''
    command = [probe, '-hide_banner', '-v', 'error', '-rtsp_transport', normalize_rtsp_transport(transport),
               '-timeout', str(int(timeout_s * 1_000_000)), '-show_entries', 'stream=codec_name', '-of', 'csv=p=0',
               url]
    try:
        completed = subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace',
                                   timeout=timeout_s + 5,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as error:
        _log_rate_limited('ffprobe', 'ffprobe diagnosis failed: %s', error)
        return ''
    lines = [line.strip() for line in (completed.stderr or '').splitlines() if line.strip()]
    if completed.returncode == 0 and not lines:
        return FFPROBE_OPENED_TEXT
    return mask_rtsp_text(' '.join(lines[-3:]))


def video_overlay_text(age_s, stall_s, capture_state_text=''):
    """S7 V2: the text over the last good frame: the capture's own state (PyAV: «втрата пакетів · чекаю
    ключовий кадр», «немає сигналу N с»), else «немає сигналу N с» once no new frame came for the stall
    timeout; '' while frames flow."""
    if capture_state_text:
        return capture_state_text
    return stale_signal_text(age_s, stall_s)


MTU_HINT_EMPTY_SESSIONS = 2    # S7 V4: TCP sessions in a row that opened but brought no frame
MTU_HINT = ('підключалось, але відео не надходило ({} сесії поспіль): схоже на «чорну діру» MTU — '
            'виміряйте: pixi run path_mtu_check <робот>, див. docs/weak_link_setup.md, розділ 2')
NO_CLEAN_FRAME_FACTOR = 5      # PyAV: reopen after 5 x the stall timeout with packets but no clean frame
READER_EXCEPTIONS_REOPEN = 3   # S12 B1: capture exceptions in a row that reopen at once (one is skipped)
PYAV_MISSING = ('PyAV (av) не встановлено в цьому Python: бекенд PyAV недоступний. Встановіть: pixi run '
                'robot_deps, або виберіть інший бекенд захоплення у формі.')


def pyav_available():
    import importlib.util
    return PyAvRtspCapture is not None and importlib.util.find_spec('av') is not None


def _capture_state(capture):
    """(state, text) of a capture that reports its own state (PyAV), else None."""
    state = getattr(capture, 'state', None)
    if state is None:
        return None
    try:
        return state()
    except (RuntimeError, ValueError) as error:
        _log_rate_limited('capture-state', 'Capture state unavailable: %s', error)
        return None


class FfmpegOptionsBusy(OSError):
    """The FFmpeg options were held by another open until this one was stopped."""


class _FfmpegOptionsEnv:
    """S12 R1: OPENCV_FFMPEG_CAPTURE_OPTIONS is process-wide and read during the open. Opens with the same options
    share it; an open with other options waits until those are done; the previous value comes back after the last.
    Review 2026-12-24: first come, first served (an open with the holder's options does not get in ahead of one
    already waiting with other options), and a wait gives up when `cancel` (the worker's Stop) is set."""

    NAME = 'OPENCV_FFMPEG_CAPTURE_OPTIONS'
    WAIT_SLICE_S = 0.1

    def __init__(self):
        self._condition = threading.Condition()
        self._value = None
        self._holders = 0
        self._previous = None
        self._queue = []                 # [(ticket, value)] of the opens waiting, in order
        self._tickets = itertools.count()

    def _may_enter(self, ticket, value):
        ahead = [v for t, v in self._queue if t < ticket]
        if self._holders == 0:
            return not ahead
        return value == self._value and all(v == value for v in ahead)

    @contextlib.contextmanager
    def __call__(self, value, cancel=None):
        with self._condition:
            ticket = next(self._tickets)
            self._queue.append((ticket, value))
            try:
                while not self._may_enter(ticket, value):
                    if cancel is not None and cancel.is_set():
                        raise FfmpegOptionsBusy('FFmpeg options held by another open; stopped while waiting')
                    self._condition.wait(self.WAIT_SLICE_S)
            finally:
                self._queue.remove((ticket, value))
                self._condition.notify_all()
            if self._holders == 0:
                self._previous = os.environ.get(self.NAME)
                self._value = value
                os.environ[self.NAME] = value
            self._holders += 1
        try:
            yield
        finally:
            with self._condition:
                self._holders -= 1
                if self._holders == 0:
                    if self._previous is None:
                        os.environ.pop(self.NAME, None)
                    else:
                        os.environ[self.NAME] = self._previous
                    self._value = None
                self._condition.notify_all()


_ffmpeg_capture_options = _FfmpegOptionsEnv()


SWITCH_PENDING = object()      # S12 R1: a reconnect ended for an HD/SD or transport switch with no old session


def _stall_reason(capture):
    """'dead' / 'catchup' when the capture itself says its session is over (PyAV), else None."""
    reason = getattr(capture, 'stall_reason', None)
    if reason is None:
        error = getattr(capture, 'error', None)            # GStreamer: rtspsrc posted an error or EOS
        return 'dead' if isinstance(error, str) and error else None
    return reason()


def _rtsp_stalled(capture, frame_age_s, stall_s):
    """S7 V2/V3: when to reopen. A capture that sees its packets (PyAV) reopens only when its session died or
    no packet came for the stall timeout: waiting for a clean key frame after a loss is not a stall. Others
    (OpenCV, GStreamer) reopen when no frame came for the stall timeout."""
    reason = getattr(capture, 'stall_reason', None)
    packet_age = getattr(capture, 'packet_age_s', None)
    if reason is None or packet_age is None:
        return frame_age_s >= stall_s
    if reason() in ('dead', 'catchup') or packet_age() >= stall_s:
        return True
    # packets come but no clean frame for this long: a fresh session (a new key frame) is the last resort
    return frame_age_s >= NO_CLEAN_FRAME_FACTOR * stall_s


WEAK_LINK_MAX_DIMENSION = 640       # S7 V6 / S10 U3: an SD stream is processed at no more than 640 px
SMALL_FRAME_WARNING = ('кадр менший за розмір обробки: параметри в пікселях діють інакше — перемкніть обробку на '
                       'менший розмір')
def stale_signal_text(age_s, stall_s):
    """Overlay text once no new frame arrived for the stall timeout ('' before that)."""
    if age_s < stall_s:
        return ''
    return 'немає сигналу {} с'.format(int(age_s))


def reconnect_delay_s(attempt, cap_s):
    """Pause before reopen attempt ``attempt`` (0-based): 0, then 0.5, 1, 2, 4 ... capped."""
    if attempt <= 0:
        return 0.0
    return min(float(cap_s), 0.5 * 2 ** (attempt - 1))


def _rtsp_open_timeout_ms(settings):
    return int(round(rtsp_open_seconds(settings) * 1000.0))


GST_TCP_FIRST_OPEN_WAIT_S = 2.0   # [ПРИПУЩЕННЯ] S12: GStreamer over TCP often gets its old session back


def first_open_wait_s(backend, transport):
    """S12: how long a reconnect waits for the old session before its first new open (after the stall timeout).
    GStreamer's rtspsrc keeps reading over TCP and its old session often came back after a new open had started
    (R1 bench: 12 of 36 opens wasted)."""
    return GST_TCP_FIRST_OPEN_WAIT_S if (backend, transport) == ('gstreamer', 'tcp') else 0.0


VIDEO_PAIRS_MIGRATION = 'video_pairs_migrated'      # S12 P1: the old common values were moved once


def migrate_video_pairs(settings):
    """S12 P1: (settings, moved keys) for the pair selected in old settings (video_pairs.migrate)."""
    transport = normalize_rtsp_transport(settings.get('rtsp_transport', 'tcp'))
    return video_pairs.migrate(settings, settings.get('capture_backend', 'ffmpeg'),
                               'udp' if transport == 'udp' else 'tcp')


def pairs_migration_text(settings, moved):
    transport = normalize_rtsp_transport(settings.get('rtsp_transport', 'tcp'))
    pair = video_pairs.pair_title(settings.get('capture_backend', 'ffmpeg'), 'udp' if transport == 'udp' else 'tcp')
    return ('Значення відео тепер свої для кожної пари бекенд · транспорт. Ваші змінені значення ({}) збережено для '
            'пари {}; інші пари отримали рекомендовані (Налаштування → Відео → «Набір значень відео»).'.format(
                ', '.join(PARAM_SPECS[k].label for k in moved), pair))


def _old_session_keep_ms(settings):
    """S12 R1: how long a silent session may live (never shorter than the stall timeout)."""
    keep_s = float(settings.get('rtsp_old_session_keep_s', PARAM_SPECS['rtsp_old_session_keep_s'].default))
    return int(max(keep_s * 1000.0, float(settings.get('rtsp_stall_timeout_ms', 2000))))


SETTINGS_ORGANIZATION = 'CVVideoChangeDetection'
SETTINGS_APPLICATION = 'Frameguard'
SETTINGS_FILE_ENV = 'FRAMEGUARD_SETTINGS_FILE'


def open_settings_store():
    """The settings store: the native one (the registry on Windows), or the INI file named by
    FRAMEGUARD_SETTINGS_FILE (the test suite sets it so tests never touch the user's settings)."""
    path = os.environ.get(SETTINGS_FILE_ENV, '').strip()
    if path:
        return QSettings(path, QSettings.Format.IniFormat)
    return QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)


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
    """Saves one set of JPEG files per new track (event_snapshots.TrackEvent), off the processing thread.

    Bounded queue: when full, the oldest job is dropped and counted (``dropped``), so a
    burst of new objects never blocks or grows the processing loop. Copies (annotated
    frame), crops and JPEG encoding happen only here.
    """

    saved = Signal(int, int)            # event number, files written
    errorOccurred = Signal(str)
    droppedChanged = Signal(int)        # total jobs dropped because the queue was full

    def __init__(self, session_dir, max_jobs=32):
        super().__init__()
        self.session_dir = Path(session_dir)
        self._jobs = deque()
        self._max_jobs = self.max_jobs = max(1, int(max_jobs))
        self._condition = threading.Condition()
        self._stopping = False
        self._next_event_number = 1
        self.dropped = 0

    def enqueue_track_event(self, event):
        with self._condition:
            if self._stopping:
                raise RuntimeError('Screenshot writer is already shutting down.')
            dropped = None
            if len(self._jobs) >= self._max_jobs:
                dropped = self._jobs.popleft()
                self.dropped += 1
            self._jobs.append(event)
            self._condition.notify()
            total = self.dropped
        if dropped is not None:
            _log_rate_limited('screenshot-queue-full',
                              'Event screenshot queue full (%d jobs): dropped the oldest (track %s), %d in total',
                              self._max_jobs, dropped.track_id, total)
            self.droppedChanged.emit(total)

    def pending_jobs(self):
        with self._condition:
            return list(self._jobs)

    def stop_saving(self, timeout=5000):
        """Write what is queued, then end; waits at most ``timeout`` ms."""
        with self._condition:
            self._stopping = True
            self._condition.notify()
        if not self.isRunning():
            return True
        return self.wait(timeout)

    def run(self):
        while True:
            with self._condition:
                while not self._jobs and not self._stopping:
                    self._condition.wait()
                if not self._jobs:
                    return
                event = self._jobs.popleft()
            self._write_event(event)

    def _write_event(self, event):
        names = event_file_names(event.stamp, event.track_id)
        quality = [cv2.IMWRITE_JPEG_QUALITY, int(event.jpeg_quality)]
        height, width = event.best_frame.shape[:2]
        x1, y1, x2, y2 = crop_rect(event.best_box, width, height, event.crop_margin, event.crop_min_px)
        images = [('full', event.best_frame),
                  ('annotated', None),
                  ('crop', event.best_frame[y1:y2, x1:x2])]
        if event.first_frame is not None:
            images.append(('first', event.first_frame))
        event_number = self._next_event_number
        self._next_event_number += 1
        written = 0
        for kind, image in images:
            path = self.session_dir / names[kind]
            try:
                if image is None:
                    image = annotate(event.best_frame, event.best_box, event.track_id, event.stamp)
                ok = cv2.imwrite(str(path), image, quality)
            except (cv2.error, OSError, ValueError) as error:
                _log_rate_limited('screenshot-write', 'Could not save event screenshot %s: %s', path, error)
                self.errorOccurred.emit('Не вдалося зберегти знімок події {}: {}'.format(path, error))
                continue
            if not ok:
                _log_rate_limited('screenshot-write', 'OpenCV could not save event screenshot %s', path)
                self.errorOccurred.emit('OpenCV не зміг зберегти знімок події: {}'.format(path))
                continue
            written += 1
        if written:
            self.saved.emit(event_number, written)


def _pixel_aspect(capture):
    """Sample aspect ratio for this open only. Unspecified pixels are square."""
    get = getattr(capture, 'get', None)
    if get is not None:
        try:
            num, den = int(get(cv2.CAP_PROP_SAR_NUM)), int(get(cv2.CAP_PROP_SAR_DEN))
            if 0 < num <= 65535 and 0 < den <= 65535:
                return num, den
        except (cv2.error, TypeError, ValueError, OverflowError) as error:
            _log_rate_limited('video-sar', 'Cannot read sample aspect ratio: %s', error)
    return 1, 1


class LatestFrameReader:
    """Non-blocking frame grabber using grab()/retrieve() to minimize latency.
    Optionally drops frames to always process the latest one."""
    def __init__(self, capture, drop_stale=True):
        self.capture = capture
        self._pixel_aspect = _pixel_aspect(capture)
        self._condition = threading.Condition()
        self._stop_event = threading.Event()
        self._latest_frame = None
        self._latest_damaged = False
        self._frame_sequence = 0
        self._clean_sequence = 0          # frames not known damaged: only these decide a reconnect race (S12 R1)
        self._generation = 0
        self._failure_count = 0
        self._exception_streak = 0     # S12 B1: capture exceptions in a row
        self._error = None
        self._stopped = False
        self.last_read_ms = 0.0
        self._drop_stale = drop_stale
        self._latest_captured_at = 0.0
        self._last_processed_sequence = 0
        self._last_display_sequence = 0
        self._dropped_frames = 0
        self._dropped_display_frames = 0
        self._lag_baseline_ms = None
        self._lag_last = None              # (arrival ms, pts ms) of the previous frame
        self._stream_lag_ms = None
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
                        damaged = self._damaged_flag()
                    else:
                        ret, frame = False, None
                        error = None
                        damaged = False
                    if ret:
                        self._exception_streak = 0
                except Exception as exc:        # S12 B1: any capture error is a failed frame, never the end
                    ret, frame = False, None
                    damaged = False
                    error = exc
                    self._exception_streak += 1
                    if not isinstance(exc, cv2.error):
                        _log_rate_limited('reader-exception', 'Video reader: %s: %s', type(exc).__name__,
                                          mask_camera_text(str(exc), ''))
                captured_at = time.perf_counter() if ret else 0.0
                self.last_read_ms = (time.perf_counter() - _t0) * 1000.0
                stream_lag_ms = self._measure_stream_lag(captured_at) if ret else None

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
                        if not damaged:
                            self._clean_sequence += 1
                        self._latest_frame = frame
                        self._latest_damaged = damaged
                        self._latest_captured_at = captured_at
                        self._stream_lag_ms = stream_lag_ms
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

    def _damaged_flag(self):
        """S12 U1: PyAV says which frames it knows are damaged (UDP: shown, never analysed); others: False."""
        known = getattr(self.capture, 'frame_damaged', None)
        return bool(known()) if callable(known) else False

    def _measure_stream_lag(self, captured_at):
        """How far arrival has run ahead of the stream's own clock since the open, in ms.

        offset = arrival - PTS; its minimum since the open is the network + decode
        floor; anything above it is queued delay. None when the backend has no PTS.
        """
        get = getattr(self.capture, 'get', None)      # optional in the backend contract
        if get is None:
            return None
        try:
            pts_ms = float(get(cv2.CAP_PROP_POS_MSEC))
        except (cv2.error, TypeError, ValueError) as error:
            _log_rate_limited('pts', 'Capture position unavailable: %s', error)
            return None
        if not pts_ms > 0.0:
            return None
        arrival_ms = captured_at * 1000.0
        offset = arrival_ms - pts_ms
        previous, self._lag_last = self._lag_last, (arrival_ms, pts_ms)
        if previous is not None and pts_ms < previous[1]:
            self._lag_baseline_ms = None          # PTS went back (rebase / camera restart): start over
        if self._lag_baseline_ms is None or offset < self._lag_baseline_ms:
            self._lag_baseline_ms = offset
        elif previous is not None:
            # follow slow clock drift without hiding a real backlog
            creep = LAG_BASELINE_DRIFT_MS_PER_S * max(0.0, arrival_ms - previous[0]) / 1000.0
            self._lag_baseline_ms = min(offset, self._lag_baseline_ms + creep)
        return offset - self._lag_baseline_ms

    def read_latest(self, last_sequence, last_generation, timeout):
        item = self.read_latest_detailed(last_sequence, last_generation, timeout)
        return (item['ret'], item['frame'], item['sequence'], item['generation'],
                item['failure_count'], item['error'])

    def read_latest_detailed(self, last_sequence, last_generation, timeout):
        """Snapshot the frame and its metadata before a newer arrival can overwrite either."""
        with self._condition:
            if self._generation <= last_generation and not self._stopped:
                self._condition.wait_for(
                    lambda: self._generation > last_generation or self._stopped,
                    timeout,
                )
            ret = self._frame_sequence > last_sequence
            if ret:
                self._last_processed_sequence = self._frame_sequence
            return {
                'ret': ret,
                'frame': self._latest_frame if ret else None,
                'sequence': self._frame_sequence if ret else last_sequence,
                'generation': self._generation,
                'failure_count': self._failure_count,
                'error': self._error,
                'broken': self._broken_locked(),
                'captured_at': self._latest_captured_at if ret else 0.0,
                'stream_lag_ms': self._stream_lag_ms if ret else None,
                'damaged': self._latest_damaged if ret else False,
                'dropped_frames': self._dropped_frames,
                'dropped_display_frames': self._dropped_display_frames,
            }

    def has_frame(self):
        """S12 R1: a clean frame came on this reader (for a reconnect attempt: its session won). A frame PyAV knows
        is damaged (UDP, before the next key frame) does not count."""
        with self._condition:
            return self._clean_sequence > 0

    def clean_frame_sequence(self):
        with self._condition:
            return self._clean_sequence

    def frame_sequence(self):
        with self._condition:
            return self._frame_sequence

    def broken(self):
        with self._condition:
            return self._broken_locked()

    def _broken_locked(self):
        """S12 B1: the reader cannot go on: its thread ended without a stop, or the capture raised
        READER_EXCEPTIONS_REOPEN times in a row. One bad frame is not enough."""
        ended = self._stopped and not self._stop_event.is_set()
        return ended or self._exception_streak >= READER_EXCEPTIONS_REOPEN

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
                    'pixel_aspect': self._pixel_aspect,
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


class _NoDetector:
    """S10 U3: the processor of a display-only worker (an extra camera): the loop's calls do nothing."""

    detection_enabled = False

    def __init__(self):
        self.settings = {}

    def update_settings(self, _settings):
        pass

    def reset_alerts(self):
        pass

    def video_resumed(self):
        pass

    def cancel_warmup(self):
        pass

    def set_roi_zones(self, _zones):
        pass

    def start_detection(self):
        pass


class CaptureWorker(QThread):
    statusChanged = Signal(str)
    errorOccurred = Signal(str)
    alertRaised = Signal(str)
    boxGapEnded = Signal(str)           # S13 T7: why an object had no box, for the journal
    cameraTurned = Signal(str)          # S15 D4: the line for the journal
    sampleDone = Signal(str, int, str)  # S15 R: folder, frames, what went wrong
    shadowsDropped = Signal(str)        # S14 S: blobs that were only sun or shadow, for the journal
    objectHeld = Signal(str)            # S21: an object the second look keeps back, for the journal

    def __init__(
        self,
        source_type,
        source,
        output_path,
        settings,
        output_fps=None,
        screenshot_writer=None,
        algorithm=DEFAULT_ALGORITHM,
        rtsp_transport='tcp',
        roi_zones=None,
    ):
        super().__init__()
        self.source_type = source_type
        self.algorithm = algorithm
        self.source = source
        self.output_path = output_path
        self.output_fps = output_fps
        self.screenshot_writer = screenshot_writer
        self.rtsp_transport = normalize_rtsp_transport(rtsp_transport)
        self._requested_transport = None
        self._box_gap_line_at, self._box_gaps_unsaid = -math.inf, 0       # S13 T7
        self._shadow_line_at, self._shadows_unsaid = -math.inf, 0         # S14 S
        self._held_line_at, self._held_unsaid = -math.inf, 0              # S21
        self._active_rtsp_transport = None
        self.camera_name = None          # S7 V3: a robot profile's camera name; errors show it instead of the URL
        self.native_processing = False   # S7 V6 / S10 U3: an SD stream: processed at no more than 640 px
        self.stream = 'hd'               # S10 U3: the stream of the camera this worker shows: 'hd' | 'sd'
        self.display_only = False        # S10 U3: an extra camera: frames for the screen, no detector
        self._pending_switch = None      # S10 U3: (url, stream) asked by switch_stream
        self._detection_wanted = False   # S13 U7: a new model starts detecting only if the old one did
        self._stage_ms = {}              # S13 U8: the stages before the model, for the stage table
        self._switching_to = None        # S10 U3: the HUD says «перемикаю на SD» meanwhile
        self._locked_size = None         # S10 U3: (w, h) kept across an HD/SD switch, so the model stays
        self._last_processing_size = None
        self._small_frame_warned = False
        self._processors_created = 0
        self._reconnect_attempt = None   # S7 V6: the HUD says «перепідключення · спроба K» meanwhile
        self.roi_zones = normalize_rects(roi_zones)
        self.stabilizer = FrameStabilizer(settings)
        self.corruption_filter = CorruptionFilter(settings)
        # one set of event files per new track, live sources and video files alike
        self._snapshots = EventSnapshots(screenshot_writer) if screenshot_writer is not None else None
        self._settings_lock = threading.Lock()
        self._settings = dict(settings)
        self._settings_version = 0
        self._frame_lock = threading.Lock()
        self._latest_frame = None
        self._reader = None
        self._last_processor_fps = None
        self._last_display_sequence = 0
        self._display_cursor_lock = threading.Lock()
        self._display_cursor_reader = None
        self._metrics_lock = threading.Lock()
        self._metrics = {
            'processing_fps': 0.0,
            'dropped_frames': 0,
            'corrupted_frames': 0,
            'alert_latency_ms': 0.0,
            'stage_timings': {},
            'capture_sequence': 0,
            'captured_at': 0.0,
            'reconnects': 0,
            'last_recover_s': 0.0,
            'stream_lag_ms': 0.0,
            'video_state': '',          # S7 V2: the capture's own state text (PyAV), '' when fine
        }
        self._processing_buffer = None
        self._overlay_lock = threading.Lock()
        self._overlay = {
            'boxes': [],
            'sequence': 0,
            'captured_at': 0.0,
            'corrupted': False,
        }
        self._commands = queue.Queue()
        self.samples = SampleRecorder(on_done=self.sampleDone.emit)       # S15 R: «Записати приклад»
        self._stop_event = threading.Event()
        self._capture = None
        self._capture_timestamps = deque(maxlen=30)
        self._timestamp_fps = REFERENCE_FPS
        self._writer = None
        self._paused = False

    def update_settings(self, settings):
        with self._settings_lock:
            updated = dict(settings)
            if updated == self._settings:
                return
            if updated.get('processing_max_dimension') != self._settings.get('processing_max_dimension'):
                self._locked_size = None             # the user chose a size: it replaces the switch's lock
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

    def set_roi_zones(self, zones):
        self._commands.put(('roi_zones', normalize_rects(zones)))

    def take_latest_frame(self):
        with self._frame_lock:
            return self._latest_frame

    def take_display_frame(self):
        """Newest unseen frame for display (called from the display scaler thread).

        The cursor belongs to one reader: after a reconnect the new reader's
        sequence starts again at 1, so a cursor from the old reader is ignored.
        """
        reader = self._reader
        if reader is None:
            return None
        with self._display_cursor_lock:
            last = self._last_display_sequence if self._display_cursor_reader is reader else 0
            display = reader.read_display(last)
            if display is not None:
                self._display_cursor_reader = reader
                self._last_display_sequence = display['sequence']
        return display

    def take_overlay(self):
        with self._overlay_lock:
            return dict(self._overlay)

    def take_metrics(self):
        with self._metrics_lock:
            return dict(self._metrics)

    def hud_state(self):
        """S7 V6: ('reconnect', K) while reopening, else (state, text) of the capture; OpenCV/GStreamer: 'ok'.
        S10 U3: ('switch', 'SD') while switching to the other stream."""
        if self._switching_to is not None:
            return 'switch', STREAM_LABELS.get(self._switching_to, self._switching_to)
        if self._reconnect_attempt is not None:
            return 'reconnect', self._reconnect_attempt
        state = _capture_state(getattr(self, '_capture', None))
        return state if state is not None else ('ok', '')

    def decoder_delay(self):
        """S13 A7: (decoder, ms, frames held) of the GStreamer capture; None for the others or not known yet."""
        measure = getattr(getattr(self, '_capture', None), 'decoder_delay', None)
        return measure() if callable(measure) else None

    def link_numbers(self):
        """S15 V4: loss, bitrate and transport of the last 10 s as the capture counts them (PyAV, GStreamer); None when
        it does not count them (OpenCV) or nothing arrives."""
        numbers = getattr(getattr(self, '_capture', None), 'link_numbers', None)
        return numbers() if callable(numbers) else None

    def _processing_dimension(self, settings):
        """The largest side the detector gets (0 = the frame's own size). After an HD/SD switch the size of the
        last processed frame is kept, so the model stays; an SD stream never above 640 px (SuBSENSE budget)."""
        dimension = settings['processing_max_dimension']
        if self.native_processing:
            return min(dimension, WEAK_LINK_MAX_DIMENSION) if dimension else WEAK_LINK_MAX_DIMENSION
        return dimension

    def _lock_processing_size(self):
        """Before a switch: the model's (w, h) is kept (once locked it stays: a second switch keeps the first
        stream's size, not a capped SD size)."""
        if self._locked_size is None and self._last_processing_size:
            self._locked_size = self._last_processing_size

    def _locked_frame(self, frame, processing_frame):
        """The processing frame at the locked size: the new stream resized to the model's (w, h) (its aspect may
        differ by a few per cent). Never upscaled: a stream smaller than the lock drops it and the model restarts
        at this stream's own size (logged and shown once)."""
        size = self._locked_size
        if size is None or (processing_frame.shape[1], processing_frame.shape[0]) == size:
            return processing_frame
        if frame.shape[1] < size[0] or frame.shape[0] < size[1]:
            self._locked_size = None
            message = ('модель перезапущено: кадр {}x{} менший за розмір обробки {}x{}'
                       .format(frame.shape[1], frame.shape[0], size[0], size[1]))
            LOG.warning('%s', message)
            self.statusChanged.emit(message)
            return processing_frame
        return cv2.resize(frame, size, interpolation=cv2.INTER_AREA)

    def switch_stream(self, url, stream):
        """S10 U3: show (and detect on) the camera's other stream: one reopen, the same detector model."""
        self.request(('switch_source', url, stream))

    def switch_transport(self, transport):
        """The worker reads the latest choice even inside a failed reopen loop."""
        if transport in ('tcp', 'udp'):
            self._requested_transport = transport

    def video_state_text(self):
        """S7 V2: the capture's own state text for the overlay ('' when it has none or all is well)."""
        state = _capture_state(getattr(self, '_capture', None))
        return state[1] if state is not None else ''

    def publish_processing_result(
        self,
        result,
        capture_info,
        processing_fps,
        alert_latency_ms=None,
        overlay_boxes=None,
    ):
        if overlay_boxes is None:
            overlay_boxes = _with_ids(result.get('confirmed_boxes', []), result.get('confirmed_ids'))
        with self._overlay_lock:
            self._overlay = {
                'boxes': [tuple(box) for box in overlay_boxes],
                'sequence': int(capture_info.get('sequence', 0)),
                'captured_at': float(capture_info.get('captured_at', 0.0)),
                'corrupted': False,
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

    def _add_stage_times(self, result, processor):
        """S13 U8: the stages before the model in the stage table; a stage that is switched off shows 0."""
        if result.get('timings') is not None:
            result['timings'] = {**self._stage_ms, 'light': getattr(processor, 'light_ms', 0.0), **result['timings']}

    def _note_box_gaps(self, result):
        """S13 T7: totals of the lost boxes in the metrics, one journal line at most every BOX_GAP_LINE_S."""
        lost = list(result.get('box_lost') or ())
        gaps = lost + list(result.get('box_gaps') or ())
        if not gaps:
            return
        with self._metrics_lock:
            totals = {reason: tuple(value) for reason, value in (self._metrics.get('box_gaps') or {}).items()}
            for _number, seconds, reason in gaps:
                count, total = totals.get(reason, (0, 0.0))
                totals[reason] = (count + 1, total + float(seconds))
            self._metrics['box_gaps'] = totals
        now = time.monotonic()
        if now - self._box_gap_line_at < BOX_GAP_LINE_S:
            self._box_gaps_unsaid += len(gaps)
            return
        unsaid, self._box_gaps_unsaid, self._box_gap_line_at = self._box_gaps_unsaid + len(gaps) - 1, 0, now
        self.boxGapEnded.emit(box_gap_text(*gaps[-1], back=len(gaps) > len(lost)) + (' (і ще {})'.format(unsaid) if unsaid else ''))

    def _note_shadows(self, result):
        """S14 S: how many blobs were only light, and how many could not be told; one journal line per SHADOW_LINE_S."""
        counts = result.get('light') or {}
        dropped, doubt = int(counts.get('dropped', 0)), int(counts.get('doubt', 0))
        removed = {step: count for step, count in (result.get('cleaned') or {}).items() if count}
        if removed:
            with self._metrics_lock:
                before = self._metrics.get('cleaned') or {}
                self._metrics['cleaned'] = {step: before.get(step, 0) + removed.get(step, 0) for step in CLEANED_NAMES}
        if not dropped and not doubt:
            return
        with self._metrics_lock:
            before = self._metrics.get('shadows') or (0, 0)
            self._metrics['shadows'] = (before[0] + dropped, before[1] + doubt)
        if not dropped:
            return
        self._shadows_unsaid += dropped
        now = time.monotonic()
        if now - self._shadow_line_at >= SHADOW_LINE_S:
            self.shadowsDropped.emit(shadow_line_text(self._shadows_unsaid))
            self._shadow_line_at, self._shadows_unsaid = now, 0

    def _note_held(self, result):
        """S21: the objects the second look keeps back; one journal line per HELD_LINE_S."""
        held = result.get('held') or ()
        if not held:
            return
        with self._metrics_lock:
            self._metrics['held'] = self._metrics.get('held', 0) + len(held)
        now = time.monotonic()
        self._held_unsaid += len(held)
        if now - self._held_line_at >= HELD_LINE_S:
            self.objectHeld.emit(held_line_text(*held[-1], more=self._held_unsaid - 1))
            self._held_line_at, self._held_unsaid = now, 0

    def _note_camera_turned(self, result):
        if result.get('camera_turned'):
            self.cameraTurned.emit(CAMERA_TURNED_LINE)

    def _settings_snapshot(self):
        """The settings with the video values of this camera's backend + transport pair (S12 P1, video_pairs)."""
        with self._settings_lock:
            settings = dict(self._settings)
        transport = normalize_rtsp_transport(self._active_rtsp_transport or self.rtsp_transport)
        return video_pairs.apply(settings, settings.get('capture_backend', 'ffmpeg'), transport)

    @staticmethod
    def _valid_source_fps(value):
        try:
            fps = float(value)
        except (TypeError, ValueError):
            return None
        return fps if 1.0 <= fps <= 240.0 else None

    def _record_capture_timestamp(self, captured_at):
        """Estimate source FPS from capture times when metadata is missing."""
        timestamp = float(captured_at)
        if timestamp <= 0.0:
            return
        self._capture_timestamps.append(timestamp)
        if len(self._capture_timestamps) < 8:
            return
        ordered = sorted(self._capture_timestamps)
        intervals = [
            later - earlier
            for earlier, later in zip(ordered, ordered[1:])
            if later > earlier
        ]
        if not intervals:
            return
        median = intervals[len(intervals) // 2]
        estimated = self._valid_source_fps(1.0 / median)
        if estimated is not None:
            self._timestamp_fps = round(estimated, 3)

    def _capture_property(self, property_id, default=None):
        """Read an OpenCV capture property, tolerating lightweight test fakes."""
        getter = getattr(self._capture, 'get', None)
        if getter is None:
            return default
        try:
            value = getter(property_id)
        except (cv2.error, TypeError, ValueError, AttributeError):
            return default
        return default if value is None else value

    def _capture_fps(self):
        """Return the capture/video FPS used to scale motion confirmation."""
        metadata = self._capture_property(cv2.CAP_PROP_FPS)
        valid = self._valid_source_fps(metadata)
        return round(valid, 3) if valid is not None else self._timestamp_fps

    def _processor_settings(self, settings):
        worker_settings = dict(settings)
        worker_settings['_capture_fps'] = self._capture_fps()
        return worker_settings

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

    def _sync_model_restart_settings(self, processor):
        """Give the processor the latest 'restarts_model' values right away.

        Commands are drained before settings are applied, so without this
        start_detection would build the model from the old values and the
        next settings update would rebuild it (a second warm-up).
        """
        latest = self._settings_snapshot()
        keys = [key for key in model_restart_keys(self.algorithm) if key in latest]
        if any(processor.settings.get(key) != latest[key] for key in keys):
            processor.update_settings(
                dict(processor.settings, **{key: latest[key] for key in keys})
            )

    def set_algorithm(self, algorithm, settings=None):
        """Another detector on the same open video (S13 U7), with these settings: one new model, not two."""
        self._commands.put(('algorithm', algorithm, settings))

    def _other_algorithm(self, processor, algorithm, settings=None):
        if settings is not None:
            self.update_settings(settings)
        if algorithm == self.algorithm or self.display_only:
            return processor
        self.algorithm = algorithm
        numbers = processor._object_memory()._next_id
        processor = self._create_processor(self._settings_snapshot())
        processor._object_memory()._next_id = numbers            # event pictures and the journal name objects by id
        if self._detection_wanted:
            processor.start_detection()
        with self._overlay_lock:
            self._overlay['boxes'] = []
        return processor

    def _drain_commands(self, processor):
        """Do what the window asked; returns the processor (another one after a change of the algorithm)."""
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                break

            if isinstance(command, tuple) and command[0] == 'switch_source':
                self._pending_switch = (command[1], command[2])
            elif isinstance(command, tuple) and command[0] == 'algorithm':
                processor = self._other_algorithm(processor, *command[1:])
            elif isinstance(command, tuple) and command[0] == 'roi_zones':
                processor.set_roi_zones(command[1])
            elif command == 'start_detection':
                self._detection_wanted = True
                self._sync_model_restart_settings(processor)
                processor.start_detection()
                self.statusChanged.emit('Детекція активна')
            elif command == 'disable_detection':
                self._detection_wanted = False
                processor.cancel_warmup()
                processor.detection_enabled = False
                processor.reset_alerts()
                self.statusChanged.emit('Детекцію вимкнено')
            elif command == 'pause':
                self._paused = not self._paused
                self.statusChanged.emit('Пауза' if self._paused else 'Обробка')
        return processor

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
            if self._snapshots is not None:
                self._snapshots.flush()          # events still collecting their best frame
            if self._capture is not None:
                self._capture.release()
            if self._writer is not None:
                self._writer.release()
            if self._stop_event.is_set():
                if self.source_type == 'video':
                    self.statusChanged.emit('Зупинено · частину відео збережено')
                else:
                    self.statusChanged.emit('Зупинено')

    @staticmethod
    def _rtsp_capture_options(transport, stall_timeout_ms=2000, open_timeout_ms=5000, max_delay_ms=200,
                              reorder_queue=0, udp_buffer_kb=2048):
        """FFmpeg options for an RTSP open, in OpenCV's ``key;value|key;value`` format.

        Chosen for the lowest latency on an unstable link (no measured search):
        - rtsp_transport: exactly the GUI choice (no fallback);
        - fflags nobuffer: no demuxer buffering; discardcorrupt: drop packets
          the demuxer flags corrupt (RTP rarely flags them);
        - flags low_delay: the decoder outputs each frame as soon as it can;
        - reorder_queue_size 0 / max_delay 0.2 s: no RTP reordering wait (a late
          packet costs a broken frame, never added delay); S12 P1: the pair's
          values (video_pairs) on UDP;
        - buffer_size 2 MB: UDP receive buffer big enough for a 4K keyframe
          burst; it never adds delay because the reader drains it continuously;
          S12 P1: rtsp_udp_buffer_kb of the pair;
        - probesize 1 MB / analyzeduration 1 s: start-up probing ends after at
          most 1 s instead of FFmpeg's 5 s (the camera SDP carries the codec
          parameters; the app measures FPS itself);
        - timeout = open timeout: the RTSP socket I/O timeout is also the TCP
          connect timeout, and one lost SYN costs ~3 s on Windows (measured on a
          relay: 1 of 5 opens failed with 2 s, 0 of 5 with 10 s). Stalls are
          still caught after the stall timeout by CAP_PROP_READ_TIMEOUT_MSEC;
        - rw_timeout: kept with the same value, but RTSP opens its sockets
          without the options dict, so only 'timeout' takes effect.
        Removed: skip_initial_bytes (drops the start of the stream), stimeout
        (gone since FFmpeg 5), fastseek / flush_packets (file seek and muxer
        flags), rtsp_flags filter_src (can only drop packets), threads (codec
        threads are set with CAP_PROP_N_THREADS).
        """
        transport = normalize_rtsp_transport(transport)
        timeout_us = str(int(max(open_timeout_ms, stall_timeout_ms)) * 1000)
        options = supported_ffmpeg_options({
            'rtsp_transport': transport,
            'fflags': 'nobuffer+discardcorrupt',
            'flags': 'low_delay',
            'max_delay': str(int(max(0, max_delay_ms)) * 1000),
            'reorder_queue_size': str(int(max(0, reorder_queue))),
            'buffer_size': str(int(max(64, udp_buffer_kb)) * 1024),
            'probesize': '1000000',
            'analyzeduration': '1000000',
            'timeout': timeout_us,
            'rw_timeout': timeout_us,
        })
        return '|'.join('{};{}'.format(name, value) for name, value in options.items())

    @staticmethod
    def _rtsp_gstreamer_options(transport):
        """GStreamer pipelines use the same user-selected transport only."""
        return 'protocols={}'.format(normalize_rtsp_transport(transport))

    def _open_rtsp_once(self, transport, timeout_ms):
        settings = self._settings_snapshot()
        stall_ms = int(settings.get('rtsp_stall_timeout_ms', 2000))
        udp = {}
        if normalize_rtsp_transport(transport) == 'udp':       # S12 P1: the FFmpeg · UDP pair's values
            udp = dict(max_delay_ms=int(settings.get('rtsp_udp_max_delay_ms', 200)),
                       reorder_queue=int(settings.get('rtsp_udp_reorder_queue', 0)),
                       udp_buffer_kb=int(settings.get('rtsp_udp_buffer_kb', 2048)))
        parameters = []
        if hasattr(cv2, 'CAP_PROP_OPEN_TIMEOUT_MSEC'):
            parameters.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, timeout_ms))
        if hasattr(cv2, 'CAP_PROP_READ_TIMEOUT_MSEC'):
            parameters.extend((cv2.CAP_PROP_READ_TIMEOUT_MSEC, stall_ms))
        if hasattr(cv2, 'CAP_PROP_N_THREADS'):
            # one decoder thread: frame threading holds N-1 frames back
            # (7 frames = 0.47 s at 15 FPS with 8 threads); one thread decodes
            # 1080p H.264 well within a 66 ms frame period
            parameters.extend((cv2.CAP_PROP_N_THREADS, 1))
        # The options apply to this open only; other FFmpeg captures (video
        # files) must not inherit them. S12 R1: opens run in parallel; OpenCV reads the variable somewhere inside
        # the open, so opens with other options wait until no open with these is running
        with _ffmpeg_capture_options(self._rtsp_capture_options(transport, stall_ms, timeout_ms, **udp),
                                     cancel=self._stop_event):
            capture = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG, parameters)
        if capture is not None and capture.isOpened():
            if hasattr(cv2, 'CAP_PROP_BUFFERSIZE'):
                capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            return capture
        if capture is not None:
            capture.release()
        return None

    def _open_rtsp_capture(self, report=True):
        """Open the stream; ``report=False`` (background reopen) emits no status."""
        transport = normalize_rtsp_transport(self.rtsp_transport)
        self._rtsp_transport = transport
        self._active_rtsp_transport = transport
        settings = self._settings_snapshot()
        timeout_ms = _rtsp_open_timeout_ms(settings)
        error_text = ''
        # settings without the key (callers and tools from before S7) keep FFmpeg; the form's defaults and every
        # saved form carry the key (PyAV for new settings)
        backend = settings.get('capture_backend', 'ffmpeg')
        if is_srt_url(self.source):
            return self._open_srt_capture(backend, settings, timeout_ms, report)
        LOG.info('RTSP open, %s', video_pairs.describe(settings, backend, transport))   # S12 P1: the pair in use
        # A user-started open gets one more attempt on a new connection, same backend and
        # transport (no fallback): a relay ignored ~1 in 10 TCP connects for >10 s while the
        # next connect worked in ~2 s. A definite refusal (401, 461 ...) is not retried.
        # Background reopens have their own retry loop.
        attempts = 2 if report else 1
        capture = None
        for attempt in range(attempts):
            if attempt and self._stop_event.is_set():
                break
            if report:
                self.statusChanged.emit(rtsp_status(transport, 'підключаюсь… спроба {}'.format(attempt + 1)))
            error_text = ''
            try:
                if backend == 'pyav':
                    # strictly the chosen backend and transport: no fallback to OpenCV or the other transport
                    if not pyav_available():
                        raise PyAvOpenError(PYAV_MISSING)      # the usual failure path: status, log, hint
                    capture = PyAvRtspCapture(
                        self.source,
                        transport=transport,
                        open_timeout_ms=timeout_ms,
                        # S12 R1: a silent session is kept (a reconnect opens a new one next to it); it ends itself
                        # only after this much silence
                        silence_timeout_ms=_old_session_keep_ms(settings),
                        udp_buffer_kb=int(settings.get('rtsp_udp_buffer_kb', 4096)),
                        reorder_queue=int(settings.get('rtsp_udp_reorder_queue', 64)),
                        max_delay_ms=int(settings.get('rtsp_udp_max_delay_ms', 100)),
                        latency_guard_ms=int(settings.get('rtsp_latency_guard_ms', 600)),
                        catchup_timeout_ms=int(1000 * float(settings.get('rtsp_catchup_timeout_s', 5.0))),
                        gap_hold=bool(settings.get('rtsp_gap_hold', True)),
                    )
                elif backend == 'gstreamer':
                    # strictly the chosen backend and transport: no fallback to FFmpeg or the other transport
                    capture = GstRtspCapture(
                        self.source,
                        transport=transport,
                        latency_ms=int(settings.get('gst_latency_ms', 0)),
                        decoder=settings.get('gst_decoder', 'auto'),
                        drop_on_latency=bool(settings.get('gst_drop_on_latency', True)),
                        retransmission=bool(settings.get('gst_retransmission', False)),
                        open_timeout_ms=timeout_ms,
                        stall_timeout_ms=int(settings.get('rtsp_stall_timeout_ms', 2000)),
                        udp_timeout_ms=_old_session_keep_ms(settings),
                        # S12 T1: on TCP frame times from RTP, so a backlog shows as stream lag (latency guard)
                        rtp_timestamps=transport == 'tcp',
                    )
                else:
                    capture = self._open_rtsp_once(transport, timeout_ms)
            except (cv2.error, OSError, GstreamerOpenError, PyAvOpenError) as error:
                error_text = str(error)
                capture = None
            if capture is not None or _is_definite_rtsp_refusal(error_text):
                break
            if attempt + 1 < attempts:
                _log_rate_limited('rtsp-open-retry', 'RTSP open failed (%s, %s), retrying once: %s',
                                  backend, transport,
                                  mask_camera_text(error_text, self.source, self.camera_name) or 'no reason given')
        if capture is None and backend == 'ffmpeg' and report and not error_text:
            # OpenCV hides the RTSP status: ask ffprobe once, for an open the user started
            error_text = ffmpeg_rtsp_failure_text(self.source, transport, timeout_ms / 1000.0)
        if capture is None and error_text:
            _log_rate_limited('rtsp-open-failed', 'RTSP open failed (%s, %s): %s', backend, transport,
                              mask_camera_text(error_text, self.source, self.camera_name))
        if capture is not None:
            status = rtsp_status(transport, 'підключено')
            if backend == 'gstreamer':
                status += ' · GStreamer · {}'.format(getattr(capture, 'decoder_name', '') or '?')
            elif backend == 'pyav':
                status += ' · PyAV'
            if report:
                self.statusChanged.emit(status)
            return capture
        if report:
            self.statusChanged.emit(rtsp_status(transport, 'не вдалося підключитися'))
        raise RuntimeError(
            rtsp_connection_error(transport, error_text, self.source, name=self.camera_name)
        )

    def _create_processor(self, settings):
        self._processors_created += 1
        settings = self._processor_settings(settings)
        if self.algorithm == 'mog2':
            processor = MOG2FrameProcessor(settings)
        elif self.algorithm == 'gsoc':
            processor = GSOCFrameProcessor(settings)
        elif self.algorithm == 'subsense':
            processor = SubsenseFrameProcessor(settings)
        else:
            raise ValueError('Unknown detection algorithm: {!r}'.format(self.algorithm))
        processor.set_roi_zones(self.roi_zones)
        return processor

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

    def _corruption_reason(self, processing_frame, settings):
        """Run the corrupted-frame filter; None when the frame is accepted.

        Status is emitted only when the filter state changes, never per frame.
        """
        self.corruption_filter.update_settings(settings)
        if not settings.get('corruption_filter_enabled', True):
            self._stage_ms['corrupt'] = 0.0                      # S13 U8: off = no work at all
            return None
        started = time.perf_counter()
        check = self.corruption_filter.process(processing_frame)
        self._stage_ms['corrupt'] = (time.perf_counter() - started) * 1000.0
        if check.event == CORRUPTED:
            self.statusChanged.emit('Биті кадри · пропускаю ({})'.format(check.reason))
        elif check.event == RECOVERED:
            self.statusChanged.emit('Сигнал відновлено')
        elif check.event == DEGRADED:
            self.statusChanged.emit('Сигнал погіршено · прийнято як нову норму')
        if check.accepted:
            return None
        with self._metrics_lock:
            self._metrics['corrupted_frames'] += 1
        with self._overlay_lock:
            # Keep the last boxes (and their sequence/age); the display is
            # never held, it only shows a corrupted-frame marker.
            self._overlay['corrupted'] = True
        return check.reason

    def _stabilized_detection_frame(self, processing_frame, settings, processor):
        """Corrupted-frame check first, then stabilization.

        Returns a ``DetectionFrame``.  A corrupted frame never reaches the
        stabilizer, so it cannot move or update the reference.  When the
        stabilizer re-takes its reference (camera bumped or re-aimed) the
        processor relearns its background and warms up again.

        ROI zones are applied by the processor to the stabilized frame, i.e.
        in reference (scene) coordinates, so a zone stays on the scene region
        it was drawn over while the camera shakes.
        """
        reason = self._corruption_reason(processing_frame, settings)
        if reason is not None:
            return DetectionFrame(None, (0.0, 0.0), reason, False)
        self.stabilizer.update_settings(settings)
        started = time.perf_counter()
        result = self.stabilizer.process(processing_frame, processor.roi_zones)
        self._stage_ms['stabilize'] = ((time.perf_counter() - started) * 1000.0 if settings.get('wind_stabilization')
                                       else 0.0)
        if result.rereferenced and processor.reset_for_scene_change():
            self.statusChanged.emit(
                'Камеру зміщено · новий еталон стабілізації, прогрівання'
            )
        return DetectionFrame(result.frame, result.shift, None, result.rereferenced)

    def _corrupted_frame_info(self, processor, frame_index, total_frames, fps):
        return {
            'frame_index': frame_index,
            'total_frames': total_frames,
            'fps': fps,
            'nblobs': 0,
            'state': 'Битий кадр · пропущено',
            'alert_confirmed': bool(processor.active_ids),
            'artifact_suspicious': False,
            'corrupted': True,
            'active_ids': sorted(int(track_id) for track_id in processor.active_ids),
            'metrics': self.take_metrics(),
        }

    def _overlay_boxes_for(self, boxes, source_frame, processing_frame, shift, ids=None):
        """Map processing-frame boxes onto the raw source frame.

        Detection runs on the stabilized (reference-aligned) frame while the
        raw frame is displayed, so each box is moved back by the applied
        ``shift`` before scaling to source pixels. ``ids`` (track id per box)
        ride along as a fifth value for the canvas labels.
        """
        return _with_ids(self._mapped_boxes(boxes, source_frame, processing_frame, shift), ids)

    def _record_event_frame(self, result, frame, processing_frame, shift, sequence, t, settings=None):
        """Hand an analysed frame (by reference) and its track boxes to the event screenshots.

        ``t`` is stream time in seconds (capture time live, frame time for files).
        """
        if self._snapshots is None:
            return
        if settings is not None:
            options = tuple(settings.get(key, default) for key, default in (
                ('event_ring_frames', 15), ('event_best_window_ms', 300), ('event_jpeg_quality', 90),
                ('event_crop_margin', 0.15), ('event_crop_min_px', 160)))
            if options != getattr(self, '_snapshot_options', None):
                self._snapshot_options = options
                self._snapshots.configure(*options)
        tracks = dict(result.get('track_boxes') or {})
        # a new track always has its confirmed box in the buffer (a miss is worse than a duplicate)
        for track_id, box in zip(result.get('confirmed_ids') or [], result.get('confirmed_boxes') or []):
            if track_id is not None and track_id not in tracks:
                tracks[track_id] = box
        ids = list(tracks)
        mapped = self._mapped_boxes([tracks[i] for i in ids], frame, processing_frame, shift) if ids else []
        self._snapshots.push(frame, sequence, t, dict(zip(ids, mapped)), result.get('alert_generation'))
        if result.get('new_tracks'):
            self._snapshots.new_tracks(result['new_tracks'])

    def _mapped_boxes(self, boxes, source_frame, processing_frame, shift):
        dx, dy = shift
        proc_h, proc_w = processing_frame.shape[:2]
        orig_h, orig_w = source_frame.shape[:2]
        if dx or dy:
            # Shift and scale in floating point, round once in source pixels.
            scale_x = orig_w / proc_w
            scale_y = orig_h / proc_h
            return [
                (
                    int(round((box[0] + dx) * scale_x)),
                    int(round((box[1] + dy) * scale_y)),
                    int(round((box[2] + dx) * scale_x)),
                    int(round((box[3] + dy) * scale_y)),
                )
                for box in boxes
            ]
        scaled_blobs = self._scale_blobs(
            self._boxes_as_blobs(boxes), orig_w, orig_h, proc_w, proc_h
        )
        return [
            (blob.minX, blob.minY, blob.maxX, blob.maxY) for blob in scaled_blobs
        ]

    @staticmethod
    def _processing_settings(settings, source_frame, processing_frame):
        """A copy of ``settings`` for the processor.

        Every size setting is already in processing pixels (``min_area_px``
        included), so nothing is rescaled for the source size.
        """
        return dict(settings)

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

    def _run_live_source(self):
        is_rtsp = self.source_type == 'rtsp'
        if not is_rtsp:
            self.statusChanged.emit('Підключення до камери')
        self._capture = (
            self._open_rtsp_capture()
            if is_rtsp
            else cv2.VideoCapture(self.source)
        )
        if not self._capture.isOpened():
            if is_rtsp:
                raise RuntimeError(
                    'Не вдалося відкрити RTSP-потік. Перевірте URL, логін і пароль камери, '
                    'мережу та підтримку FFmpeg в OpenCV.'
                )
            raise RuntimeError('Не вдалося відкрити веб-камеру {}.'.format(self.source))

        # an extra camera (display only) has no detector: nothing to build, nothing to warm up
        processor = _NoDetector() if self.display_only else self._create_processor(self._settings_snapshot())
        self.statusChanged.emit(
            rtsp_status(self._active_rtsp_transport, 'підключено')
            if is_rtsp and self._active_rtsp_transport
            else 'Перегляд наживо'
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
        recover_from = None
        lag_over_since = None
        session_frames = 0           # S7 V4: frames of the current session; TCP sessions with none: MTU hint
        self._empty_tcp_sessions = 0
        last_settings_version = -1
        stride = AnalysisStride(self._settings_snapshot().get(
            'analysis_max_stride', PARAM_SPECS['analysis_max_stride'].default))
        last_analysed_sequence = 0
        try:
            while not self._stop_event.is_set():
                processor = self._drain_commands(processor)
                settings_version, settings = self.settings_revision()
                changing_transport = self._requested_transport not in (None, self.rtsp_transport)
                if is_rtsp and (self._pending_switch is not None or changing_transport):
                    # S10 U3: the other stream of the same camera; the old one is closed first (never two at once)
                    url, stream = self._pending_switch or (self.source, self.stream)
                    self._pending_switch = None
                    self._lock_processing_size()
                    self.source = url
                    self.stream = stream
                    self.native_processing = stream == 'sd'
                    self._small_frame_warned = False
                    self._switching_to = self._requested_transport.upper() if changing_transport else stream
                    try:
                        reader = self._reopen_rtsp(reader, 'switch',
                                                   self._active_rtsp_transport or self.rtsp_transport,
                                                   count=False)
                    finally:
                        self._switching_to = None
                        self._reconnect_attempt = None        # a switch is not a reconnect: the HUD clears
                    if reader is None:
                        break
                    # as after a reconnect: raw tracks start over, the objects are looked for
                    processor.video_resumed()
                    lag_over_since = None
                    recover_from = None
                    signal_lost = False
                    self.statusChanged.emit(rtsp_status(self._active_rtsp_transport or self.rtsp_transport,
                                                        'показую {}'.format(STREAM_LABELS.get(stream, stream))))
                    last_sequence = 0
                    last_generation = 0
                    last_good_frame_time = time.perf_counter()
                    frames_since_good = 0
                    session_frames = 0
                    continue

                frame_details = reader.read_latest_detailed(
                    last_sequence, last_generation, 0.1
                )
                ret = frame_details['ret']
                frame = frame_details['frame']
                last_sequence = frame_details['sequence']
                last_generation = frame_details['generation']
                failure_count = frame_details['failure_count']
                read_error = frame_details['error']
                self._record_capture_timestamp(frame_details['captured_at'])
                now = time.perf_counter()
                capture_state = _capture_state(self._capture)
                if capture_state is not None:
                    with self._metrics_lock:
                        self._metrics['video_state'] = capture_state[1]
                if not ret:
                    frames_since_good += 1
                    stall_s = max(0.1, float(settings.get('rtsp_stall_timeout_ms', 2000)) / 1000.0)
                    stalled = is_rtsp and (frame_details['broken']
                                           or _rtsp_stalled(self._capture, now - last_good_frame_time, stall_s))
                    if failure_count == 0 and not stalled:
                        continue
                    if self._snapshots is not None:
                        self._snapshots.flush()      # no more frames for now: write what was collected
                    if not signal_lost:
                        self.statusChanged.emit(
                            rtsp_status(
                                self._active_rtsp_transport or self.rtsp_transport,
                                'потік втрачено',
                            )
                            if is_rtsp
                            else 'Сигнал камери втрачено · повторна спроба'
                        )
                        signal_lost = True
                    # Keep the previous tracker state (and banner ids) while the
                    # signal is down. The objects survive the reconnect too.
                    if read_error is not None and not is_rtsp:
                        raise RuntimeError(
                            'Не вдалося прочитати кадр із веб-камери {}: {}'.format(
                                self.source,
                                read_error,
                            )
                        ) from read_error
                    if is_rtsp:
                        if stalled:
                            # watchdog: reopen in the background; the tracker state
                            # stays while the signal is down; objects are looked for
                            # again once the new connection is open
                            recover_from = last_good_frame_time
                            on_tcp = (self._active_rtsp_transport or self.rtsp_transport) == 'tcp'
                            self._empty_tcp_sessions = (self._empty_tcp_sessions + 1
                                                        if on_tcp and session_frames == 0 else 0)
                            if self._empty_tcp_sessions >= MTU_HINT_EMPTY_SESSIONS:
                                _log_rate_limited('mtu-hint', 'RTSP over TCP: %d sessions opened but brought no '
                                                  'video; a path MTU black hole is likely',
                                                  self._empty_tcp_sessions)
                            session_frames = 0
                            keep_old = not frame_details['broken'] and _stall_reason(self._capture) is None
                            previous = reader
                            reader = self._race_rtsp(reader, 'stall', keep_old)
                            if reader is None:
                                break
                            if reader is SWITCH_PENDING:
                                reader = None             # the loop's top opens the asked stream / transport
                                continue
                            if reader is previous:
                                # S12 R1: the old session came back first: nothing visible changes
                                last_good_frame_time = time.perf_counter()
                                frames_since_good = 0
                                signal_lost = False
                                recover_from = None
                                continue
                            processor.video_resumed()
                            last_sequence = 0
                            last_generation = 0
                            last_good_frame_time = time.perf_counter()
                            frames_since_good = 0
                            signal_lost = False
                        continue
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
                            raise RuntimeError('Не вдалося знову відкрити джерело відео.')
                        reader = LatestFrameReader(self._capture)
                        self._reader = reader
                        self._last_display_sequence = 0
                        last_sequence = 0
                        last_generation = 0
                        last_good_frame_time = time.perf_counter()
                        frames_since_good = 0
                        signal_lost = False
                        processor.video_resumed()
                    continue

                frames_since_good = 0
                last_good_frame_time = now
                session_frames += 1
                self._empty_tcp_sessions = 0
                if recover_from is not None:
                    with self._metrics_lock:
                        self._metrics['last_recover_s'] = now - recover_from
                    recover_from = None
                stream_lag_ms = frame_details.get('stream_lag_ms')
                if stream_lag_ms is not None:
                    with self._metrics_lock:
                        self._metrics['stream_lag_ms'] = float(stream_lag_ms)
                    # S7 V3: never on UDP. A UDP stream has no queue to drain (late packets are dropped, not
                    # held), and a reopen there costs seconds of picture for nothing; on TCP the guard stays
                    # SRT drops late packets like UDP (its own latency window): no queue to drain either
                    on_udp = (self._active_rtsp_transport or self.rtsp_transport) in ('udp', 'srt')
                    if not (is_rtsp and not on_udp
                            and stream_lag_ms > float(settings.get('rtsp_latency_guard_ms', 600))):
                        lag_over_since = None
                    elif lag_over_since is None:
                        lag_over_since = now
                    elif now - lag_over_since >= self._latency_guard_hold_s(settings):
                        # a backlog built up and stayed: reopen at the newest frame
                        LOG.warning('RTSP stream %.0f ms behind; reopening', stream_lag_ms)
                        lag_over_since = None
                        recover_from = now      # the last good frame, as for a stall
                        session_frames = 0
                        reader = self._reconnect_rtsp(reader, 'latency')
                        if reader is None:
                            break
                        processor.video_resumed()
                        last_sequence = 0
                        last_generation = 0
                        last_good_frame_time = time.perf_counter()
                        continue

                if (
                    not isinstance(frame, np.ndarray)
                    or frame.dtype != np.uint8
                    or frame.ndim != 3
                    or frame.shape[2] != 3
                    or frame.size == 0
                ):
                    # Skip the invalid frame without aging or clearing tracks.
                    continue

                if signal_lost:
                    self.statusChanged.emit(
                        rtsp_status(self._active_rtsp_transport, 'потік відновлено')
                        if is_rtsp and self._active_rtsp_transport
                        else 'RTSP-потік відновлено'
                        if is_rtsp
                        else 'Сигнал камери відновлено'
                    )
                    signal_lost = False

                if self.display_only:
                    continue                 # S10 U3: the reader keeps the newest frame for the screen
                if frame_details['damaged']:
                    continue                 # S12 U1: PyAV knows this frame is damaged: shown, never analysed
                stride.set_max_stride(settings.get(
                    'analysis_max_stride', PARAM_SPECS['analysis_max_stride'].default))
                # over budget: analyse every Nth frame (display is not affected);
                # a reader restarted by a reconnect counts from 1 again
                if 0 < frame_details['sequence'] - last_analysed_sequence < stride.stride:
                    continue
                pipeline_started = time.perf_counter()

                # Process a reusable buffer; the reader frame stays untouched
                # for immediate display in the UI thread.
                dimension = self._processing_dimension(settings)
                processing_frame = self._locked_frame(frame, self._processing_frame_for(frame, dimension))
                self._last_processing_size = (processing_frame.shape[1], processing_frame.shape[0])
                if dimension and max(frame.shape[:2]) < dimension and not self._small_frame_warned:
                    # never upscaled: pixel-sized parameters act differently on a smaller frame (S10 U3)
                    self._small_frame_warned = True
                    LOG.warning('Frame %dx%d is smaller than the processing size %d: not upscaled',
                                frame.shape[1], frame.shape[0], dimension)
                    self.statusChanged.emit(SMALL_FRAME_WARNING)

                # Update on user edits and once the source FPS is known from
                # capture metadata or measured frame timestamps.
                capture_fps = self._capture_fps()
                # the tracker and motion confirmation see the analysed rate
                stride.set_capture_fps(capture_fps)
                capture_fps = round(stride.analysis_fps, 3)
                fps_changed = capture_fps != processor.settings.get(
                    '_capture_fps', REFERENCE_FPS
                )
                if settings_version != last_settings_version or fps_changed:
                    processor_settings = self._processing_settings(
                        settings, frame, processing_frame
                    )
                    processor_settings['_capture_fps'] = capture_fps
                    processor.update_settings(processor_settings)
                    self._last_processor_fps = capture_fps
                    last_settings_version = settings_version
                max_age = int(settings.get('tracker_max_age', settings.get('ocsort_max_age', 15)))
                with self._metrics_lock:
                    self._metrics['analysis_stride'] = stride.stride
                    self._metrics['analysis_fps'] = float(capture_fps)
                    self._metrics['max_age_s'] = max_age / max(float(capture_fps), 1e-6)

                # Corruption check on processing resolution (after resize),
                # then stabilization: a corrupted frame never reaches the
                # stabilizer or its reference.
                detection = self._stabilized_detection_frame(
                    processing_frame, settings, processor
                )
                stabilized_frame = detection.frame
                stabilization_shift = detection.shift
                if detection.corruption_reason is None:
                    # a rejected frame does not use up the analysis slot
                    last_analysed_sequence = int(frame_details.get('sequence', 0))
                if detection.corruption_reason is not None:
                    # Screenshot capture is left as is: a skipped frame must
                    # not end an event's screenshot series.
                    with self._overlay_lock:
                        self._overlay['corrupted_sequence'] = int(
                            frame_details.get('sequence', 0)
                        )
                    self._publish_frame(
                        frame,
                        self._corrupted_frame_info(
                            processor, frame_index, None, smoothed_fps
                        ),
                    )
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
                frame_time = _frame_time(frame_details)
                seen = stabilized_frame.copy() if is_rtsp else None        # S15 R: as the detector gets it
                result = processor.process_frame(
                    stabilized_frame,
                    use_artifact_filter=True,
                    frame_idx=frame_index,
                    timestamp=frame_time,
                )
                if is_rtsp:
                    self.samples.add(seen, frame_time, result, processor.settings, self.algorithm, processor.roi_zones)
                self._add_stage_times(result, processor)
                self._note_box_gaps(result)
                self._note_shadows(result)
                self._note_held(result)
                self._note_camera_turned(result)
                model_notice = result.get('model_error')     # once per burst of model errors
                if model_notice:
                    self.statusChanged.emit(model_notice)
                result['stabilization_shift'] = stabilization_shift
                _t1 = time.perf_counter()
                if frame_index % 5 == 0 and 'timings' in result:
                    self._log_perf(
                        frame_index,
                        reader.last_read_ms,
                        result['timings'],
                        (_t1 - _t0) * 1000.0,
                    )
                # The reader frame itself (retrieve() allocates a new array per
                # frame, so it is never overwritten): no full-res copy per frame.
                # Confirmed boxes are QPainter overlays, never painted into it.
                display_frame = frame
                # Boxes come from the stabilized frame; map them back onto the
                # raw display frame (undo the shift, then scale).
                overlay_boxes = self._overlay_boxes_for(
                    result.get('confirmed_boxes', []),
                    frame,
                    stabilized_frame,
                    stabilization_shift,
                    ids=result.get('confirmed_ids'),
                )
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
                    result,
                    frame_index,
                    None,
                    smoothed_fps,
                    self.take_metrics(),
                    (processing_frame.shape[1], processing_frame.shape[0]),
                    source_fps=self._capture_fps(),
                )
                self._publish_frame(display_frame, info)
                self._record_event_frame(
                    result, frame, stabilized_frame, stabilization_shift,
                    frame_details.get('sequence', frame_index), frame_details.get('captured_at', 0.0), settings,
                )
                for track_id in result.get('new_tracks', []):
                    self.alertRaised.emit(new_object_alert_text(track_id))
                # whole pipeline: model, morphology, blobs, tracker, publishing, alerts
                stride.record((time.perf_counter() - pipeline_started) * 1000.0)
        finally:
            self.samples.close()
            # reader is None when stop came during a reopen (the old one is stopped)
            if reader is not None and not reader.stop():
                raise RuntimeError('Could not stop the live video reader thread.')
            self._reader = None

    def _open_srt_capture(self, backend, settings, timeout_ms, report):
        """S7 V7: srt:// strictly through PyAV (its FFmpeg needs libsrt); no fallback to another backend."""
        def fail(text):
            if report:
                self.statusChanged.emit('SRT · не вдалося підключитися')
            _log_rate_limited('srt-open-failed', 'SRT open failed (%s): %s', backend,
                              mask_camera_text(text, self.source, self.camera_name))
            raise RuntimeError('{} Камера: {}'.format(text, camera_label(self.source, self.camera_name)))
        if backend != 'pyav':
            fail(SRT_NO_BACKEND.format(backend))
        if not pyav_available():
            fail(PYAV_MISSING)
        self._active_rtsp_transport = 'srt'
        if report:
            self.statusChanged.emit('SRT · підключення')
        latency_ms = int(settings.get('srt_latency_ms', PARAM_SPECS['srt_latency_ms'].default))
        try:
            capture = PyAvRtspCapture(
                srt_url(self.source, latency_ms),
                transport='srt',
                open_timeout_ms=timeout_ms,
                silence_timeout_ms=int(settings.get('rtsp_stall_timeout_ms', 2000)),
                gap_hold=bool(settings.get('rtsp_gap_hold', True)),
            )
        except (PyAvOpenError, OSError) as error:
            text = str(error)
            fail(SRT_NO_LIBSRT if 'protocol not found' in text.lower() else
                 'SRT: не вдалося відкрити потік ({}) — перевірте адресу, порт, streamid і зв’язок'.format(
                     mask_camera_text(text, self.source, self.camera_name)))
        if report:
            self.statusChanged.emit('SRT · підключено · PyAV')
        return capture

    def _latency_guard_hold_s(self, settings):
        """How long the stream may stay behind before a reopen: a capture that catches up itself (PyAV on TCP:
        it skips to the newest key frame) gets rtsp_catchup_timeout_s; others the short hold."""
        if getattr(self._capture, 'latency_guard_s', 0) > 0:
            return float(settings.get('rtsp_catchup_timeout_s', PARAM_SPECS['rtsp_catchup_timeout_s'].default))
        return LATENCY_GUARD_HOLD_S

    def _probe_link(self, url, timeout_s, cancel):
        """S12 R1: one RTSP OPTIONS probe (tests replace it)."""
        return video_reconnect.options_probe(url, timeout_s, cancel)

    def _race_rtsp(self, reader, reason, keep_old):
        """S12 R1: reopen make-before-break (video_reconnect.ReconnectRace). The old session stays while new ones
        are tried next to it; returns the reader that won (the old one when it came back first), or None on stop.
        A camera that allows one session (or an HD/SD or transport switch asked meanwhile) goes the old way: the old
        session is closed first."""
        if video_reconnect.single_session(self.source):
            return self._reconnect_rtsp(reader, reason)
        transport = self._active_rtsp_transport or self.rtsp_transport
        self.statusChanged.emit(rtsp_status(transport, 'перепідключення'))
        self._reconnect_attempt = 0
        old_reader, old_capture = (reader, self._capture) if keep_old else (None, None)
        if not keep_old:
            self._close_session(reader, self._capture)
            self._reader = None
            self._capture = None
        old_sequence = old_reader.clean_frame_sequence() if old_reader is not None else 0
        settings = self._settings_snapshot()
        race = video_reconnect.ReconnectRace(
            self.source,
            open_capture=lambda: self._open_rtsp_capture(report=False),
            make_reader=LatestFrameReader,
            release=lambda r, c: self._close_session(r, c),
            open_timeout_s=rtsp_open_seconds(settings),
            probe=self._probe_link,
            backoff=lambda failures: reconnect_delay_s(
                failures, float(settings.get('rtsp_reconnect_backoff_max_s', 4.0))),
            first_open_wait_s=first_open_wait_s(settings.get('capture_backend', 'ffmpeg'), transport) if keep_old
            else 0.0,
            empty_after_s=float(settings.get('rtsp_stall_timeout_ms', 2000)) / 1000.0,   # S7 V4 MTU hint
        )
        main = video_reconnect.MainReconnect() if not self.display_only else contextlib.nullcontext()
        waiting_since = time.perf_counter()
        try:
            with main:
                while not self._stop_event.is_set():
                    if self._pending_switch is not None or self._requested_transport not in (None, self.rtsp_transport):
                        break                    # the switch path closes the old session and opens the asked one
                    if old_reader is not None:
                        if old_reader.clean_frame_sequence() > old_sequence:
                            self._race_done(race, old_reader, reason, needless=True)
                            return old_reader
                        if old_reader.broken() or _stall_reason(old_capture) == 'dead':
                            self._close_session(old_reader, old_capture, background=True)
                            old_reader = old_capture = None
                            self._reader = None
                            self._capture = None
                    # extra cameras start after the main one (at most EXTRA_WAIT_MAX_S later)
                    allowed = not (self.display_only and video_reconnect.main_reconnecting()
                                   and time.perf_counter() - waiting_since < video_reconnect.EXTRA_WAIT_MAX_S)
                    empty_before = race.empty_sessions
                    started = race.step(allowed=allowed)
                    if transport == 'tcp' and race.empty_sessions > empty_before:
                        # S7 V4: TCP sessions that opened but brought no video, in a row: the MTU hint
                        self._empty_tcp_sessions += race.empty_sessions - empty_before
                        if self._empty_tcp_sessions >= MTU_HINT_EMPTY_SESSIONS:
                            _log_rate_limited('mtu-hint', 'RTSP over TCP: %d sessions opened but brought no '
                                              'video; a path MTU black hole is likely', self._empty_tcp_sessions)
                            if started is None:          # the status says it now, not only at the next try
                                self.statusChanged.emit(rtsp_status(transport, 'перепідключення · спроба {} · {}'.format(
                                    race.attempts_started, MTU_HINT.format(self._empty_tcp_sessions))))
                    if started is not None:
                        self._reconnect_attempt = started.number
                        status = rtsp_status(transport, 'перепідключення · спроба {}'.format(started.number))
                        if self._empty_tcp_sessions >= MTU_HINT_EMPTY_SESSIONS:
                            status += ' · ' + MTU_HINT.format(self._empty_tcp_sessions)
                        self.statusChanged.emit(status)
                    if race.refusal is not None:
                        # S12 R1: no room for a second session on this camera: one at a time until restart
                        video_reconnect.remember_single_session(self.source)
                        _log_rate_limited('rtsp-single', 'RTSP: the camera refused a second session (%s); one '
                                          'session at a time from now on',
                                          mask_camera_text(race.refusal, self.source, self.camera_name))
                        race.close_all()
                        if old_reader is None:
                            return self._reopen_rtsp(None, reason, transport)
                        self._reader = old_reader
                        self._capture = old_capture
                        return self._reopen_rtsp(old_reader, reason, transport)
                    winner = race.winner()
                    if winner is not None:
                        if old_reader is not None:
                            self._close_session(old_reader, old_capture, background=True)
                        self._race_done(race, None, reason)
                        self._capture = winner.capture
                        self._reader = winner.reader
                        self._last_display_sequence = 0
                        with self._metrics_lock:
                            self._metrics['reconnects'] += 1
                        LOG.info('RTSP reopened after %d attempt(s), %d probe(s) (%s)', race.attempts_started,
                                 race.probes_sent, reason)
                        return winner.reader
                    self._stop_event.wait(0.03)
                race.close_all()
                if self._stop_event.is_set():
                    if old_reader is not None:
                        self._close_session(old_reader, old_capture, background=True)
                        self._reader = self._capture = None
                    return None
                # a switch was asked: the switch path closes the old session (if any) and opens the asked one
                return old_reader if old_reader is not None else SWITCH_PENDING
        finally:
            self._reconnect_attempt = None
            if race.attempts_started or race.probes_sent:
                with self._metrics_lock:
                    self._metrics['reconnect_attempts'] = (self._metrics.get('reconnect_attempts', 0)
                                                           + race.attempts_started)
                    self._metrics['reconnect_probes'] = self._metrics.get('reconnect_probes', 0) + race.probes_sent

    def _race_done(self, race, old_reader, reason, needless=False):
        race.close_all()
        if needless and race.attempts_started:
            with self._metrics_lock:
                self._metrics['needless_attempts'] = self._metrics.get('needless_attempts', 0) + race.attempts_started
            LOG.info('RTSP: the old session came back (%s); %d new attempt(s) closed', reason, race.attempts_started)

    def _close_session(self, reader, capture, background=False):
        """Stop a reader and release its capture (TEARDOWN where the link allows it)."""
        def close():
            if reader is not None and not reader.stop():
                _log_rate_limited('reader-stop', 'Video reader did not stop in time; its capture is released')
            if capture is not None:
                capture.release()
        if background:
            video_reconnect.release_in_background(lambda _r, _c: close(), reader, capture)
        else:
            close()

    def _reconnect_rtsp(self, reader, reason):
        """Reopen the RTSP stream: first retry at once, then back off; never ends the worker.

        Returns the new reader, or None when stop was requested. The open runs on
        a helper thread so a stop request never waits for an open timeout.
        """
        transport = self._active_rtsp_transport or self.rtsp_transport
        self.statusChanged.emit(rtsp_status(transport, 'перепідключення'))
        self._reconnect_attempt = 0
        try:
            return self._reopen_rtsp(reader, reason, transport)
        finally:
            self._reconnect_attempt = None

    def _reopen_rtsp(self, reader, reason, transport, count=True):
        if reader is not None and not reader.stop():
            raise RuntimeError('Could not stop the reader thread.')
        self._reader = None
        if self._capture is not None:
            self._capture.release()
        self._capture = None
        attempt = 0
        while not self._stop_event.is_set():
            cap_s = float(self._settings_snapshot().get('rtsp_reconnect_backoff_max_s', 4.0))
            if self._stop_event.wait(reconnect_delay_s(attempt, cap_s)):
                return None
            attempt += 1
            if self._requested_transport not in (None, self.rtsp_transport):
                transport = self.rtsp_transport = self._requested_transport
                self._switching_to = transport.upper() if not count else None
            self._reconnect_attempt = attempt
            if not count:                     # an HD/SD switch: the HUD says «перемикаю на …», no status
                capture, error = self._open_rtsp_in_background()
                if self._stop_event.is_set():
                    return None
                if capture is None or not capture.isOpened():
                    _log_rate_limited('rtsp-switch', 'RTSP switch attempt %d failed: %s', attempt,
                                      mask_camera_text(error, self.source, self.camera_name) if error else 'not opened')
                    if capture is not None:
                        capture.release()
                    continue
                return self._new_reader(capture, attempt, reason, count)
            status = rtsp_status(transport, 'перепідключення · спроба {}'.format(attempt))
            if getattr(self, '_empty_tcp_sessions', 0) >= MTU_HINT_EMPTY_SESSIONS:
                status += ' · ' + MTU_HINT.format(self._empty_tcp_sessions)    # shown for every attempt
            self.statusChanged.emit(status)
            capture, error = self._open_rtsp_in_background()
            if self._stop_event.is_set():
                return None
            if capture is None or not capture.isOpened():
                _log_rate_limited('rtsp-reopen', 'RTSP reopen attempt %d (%s) failed: %s',
                                  attempt, reason,
                                  mask_camera_text(error, self.source, self.camera_name) if error else 'not opened')
                if capture is not None:
                    capture.release()
                continue
            return self._new_reader(capture, attempt, reason, count)
        return None

    def _new_reader(self, capture, attempt, reason, count):
        self._capture = capture
        new_reader = LatestFrameReader(capture)
        self._reader = new_reader
        self._last_display_sequence = 0
        if count:
            with self._metrics_lock:
                self._metrics['reconnects'] += 1
        LOG.info('RTSP reopened after %d attempt(s) (%s)', attempt, reason)
        return new_reader

    def _open_rtsp_in_background(self):
        """(capture, None) on success, (None, error) on failure, (None, None) on stop."""
        result = {'abandoned': False}
        lock = threading.Lock()

        def open_capture():
            try:
                capture = self._open_rtsp_capture(report=False)
            except Exception as error:   # any failure is one failed attempt, logged by the caller
                with lock:
                    result['error'] = error
                return
            with lock:
                if not result['abandoned']:
                    result['capture'] = capture
                    return
            capture.release()                                 # stop came first: nobody will use it

        opener = threading.Thread(target=open_capture, name='rtsp-reopen', daemon=True)
        opener.start()
        while opener.is_alive() and not self._stop_event.is_set():
            opener.join(0.05)
        with lock:
            if self._stop_event.is_set():
                result['abandoned'] = True
                capture = result.pop('capture', None)
                if capture is not None:
                    capture.release()
                return None, None
            return result.get('capture'), result.get('error')

    def _run_video(self):
        self.statusChanged.emit('Відкриття відео')
        self._reader = None
        self._capture = cv2.VideoCapture(str(self.source))
        if not self._capture.isOpened():
            raise RuntimeError('Не вдалося відкрити відеофайл: {}'.format(self.source))

        settings = self._settings_snapshot()
        processor = self._create_processor(settings)
        total_frames = int(self._capture.get(cv2.CAP_PROP_FRAME_COUNT))
        self._detection_wanted = True
        processor.start_detection()

        source_fps = self._capture.get(cv2.CAP_PROP_FPS)
        video_fps = self.output_fps or (source_fps if source_fps > 0 else 30.0)
        if video_fps <= 0:
            raise ValueError('Частота кадрів результату має бути більшою за нуль.')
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
            raise RuntimeError('Не вдалося створити відео результату: {}'.format(output_path))

        self.statusChanged.emit('Обробка відео')
        frame_index = 0
        last_frame_time = time.perf_counter()
        smoothed_fps = 0.0
        last_settings_version = -1
        while not self._stop_event.is_set():
            processor = self._drain_commands(processor)
            while self._paused and not self._stop_event.is_set():
                processor = self._drain_commands(processor)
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
            position_ms = self._capture_property(cv2.CAP_PROP_POS_MSEC, 0.0)
            self._record_capture_timestamp(
                position_ms / 1000.0 if position_ms > 0 else captured_at
            )
            settings_version, settings = self.settings_revision()

            # Process a reusable buffer and keep the source frame intact.
            processing_frame = self._processing_frame_for(
                frame, self._processing_dimension(settings)
            )

            # Keep the confirmation window scaled to the video FPS even when
            # the user changes unrelated settings mid-run.
            capture_fps = self._capture_fps()
            fps_changed = capture_fps != processor.settings.get(
                '_capture_fps', REFERENCE_FPS
            )
            if settings_version != last_settings_version or fps_changed:
                processor_settings = self._processing_settings(
                    settings, frame, processing_frame
                )
                processor_settings['_capture_fps'] = capture_fps
                processor.update_settings(processor_settings)
                last_settings_version = settings_version

            # Same order as live mode: corrupted-frame check, then
            # stabilization.
            detection = self._stabilized_detection_frame(
                processing_frame, settings, processor
            )
            stabilized_frame = detection.frame
            stabilization_shift = detection.shift
            if detection.corruption_reason is not None:
                # read() allocates a new array per frame: the canvas QImage can
                # wrap it without tearing and without a copy.
                display_frame = frame
                self._writer.write(display_frame)
                self._publish_frame(
                    display_frame,
                    self._corrupted_frame_info(
                        processor, frame_index, total_frames, smoothed_fps
                    ),
                )
                frame_index += 1
                now = time.perf_counter()
                instantaneous_fps = 1.0 / max(now - last_frame_time, 1e-6)
                smoothed_fps = (
                    instantaneous_fps
                    if smoothed_fps == 0
                    else 0.9 * smoothed_fps + 0.1 * instantaneous_fps
                )
                last_frame_time = now
                continue

            _t0 = time.perf_counter()
            result = processor.process_frame(
                stabilized_frame, frame_idx=frame_index, timestamp=frame_index / max(self._capture_fps(), 1e-6))
            self._add_stage_times(result, processor)
            self._note_box_gaps(result)
            self._note_shadows(result)
            self._note_held(result)
            self._note_camera_turned(result)
            model_notice = result.get('model_error')     # once per burst of model errors
            if model_notice:
                self.statusChanged.emit(model_notice)
            result['stabilization_shift'] = stabilization_shift
            _t1 = time.perf_counter()
            if frame_index % 5 == 0 and 'timings' in result:
                self._log_perf(
                    frame_index,
                    read_ms,
                    result['timings'],
                    (_t1 - _t0) * 1000.0,
                )
            # Keep the display frame clean: confirmed boxes are QPainter
            # overlays on VideoCanvas, never painted into the frame buffer.
            # The decoded frame itself (a new array per read()): no tearing.
            display_frame = frame
            # Boxes come from the stabilized frame; map them back onto the
            # raw display frame (undo the shift, then scale).
            overlay_boxes = self._overlay_boxes_for(
                result.get('confirmed_boxes', []),
                frame,
                stabilized_frame,
                stabilization_shift,
                ids=result.get('confirmed_ids'),
            )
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
            info = self._frame_info(
                result,
                frame_index,
                total_frames,
                smoothed_fps,
                self.take_metrics(),
                (processing_frame.shape[1], processing_frame.shape[0]),
                source_fps=self._capture_fps(),
            )
            # the boxes travel with their own frame: the UI never pairs a frame with another's boxes
            info['overlay_boxes'] = overlay_boxes
            self._publish_frame(display_frame, info)
            self._record_event_frame(result, frame, stabilized_frame, stabilization_shift, frame_index,
                                     frame_index / max(self._capture_fps(), 1e-6), settings)
            for track_id in result.get('new_tracks', []):
                self.alertRaised.emit(new_object_alert_text(track_id))

        if frame_index == 0 and not self._stop_event.is_set():
            raise RuntimeError('У вибраному відео немає жодного кадру, який можна прочитати.')
        if not self._stop_event.is_set():
            self.statusChanged.emit('Завершено · збережено {}'.format(output_path))

    @staticmethod
    def _validate_frame(frame):
        if (
            not isinstance(frame, np.ndarray)
            or frame.dtype != np.uint8
            or frame.ndim != 3
            or frame.shape[2] != 3
            or frame.size == 0
        ):
            raise ValueError('Джерело повернуло кадр неправильного формату.')

    @staticmethod
    def _frame_info(
        result,
        frame_index,
        total_frames,
        fps,
        metrics=None,
        processing_size=None,
        source_fps=None,
    ):
        if (
            result['calibrating']
            and result.get('warmup_reason') == WARMUP_REASON_EXPOSURE
        ):
            state = STATE_EXPOSURE + ' {}/{}'.format(
                result['calibration_count'],
                result['calibration_target'],
            )
        elif result['calibrating']:
            state = STATE_WARMING_UP + ' {}/{}'.format(
                result['calibration_count'],
                result['calibration_target'],
            )
        elif result['detection_enabled'] and result.get('exposure_guard_suspended'):
            state = STATE_DETECTING + ' · Мерехтіння освітлення · захист призупинено'
        elif result['detection_enabled']:
            state = STATE_DETECTING
        else:
            state = STATE_PREVIEW
        info = {
            'frame_index': frame_index,
            'total_frames': total_frames,
            'fps': fps,
            'source_fps': (
                REFERENCE_FPS if source_fps is None else float(source_fps)
            ),
            'nblobs': result['nblobs'],
            'state': state,
            'alert_confirmed': result['alert_confirmed'],
            'artifact_suspicious': result['artifact_suspicious'],
            'active_ids': sorted(int(track_id) for track_id in result.get('active_ids', [])),
        }
        if metrics is not None:
            info['metrics'] = dict(metrics)
        if processing_size is not None:
            info['processing_size'] = tuple(int(value) for value in processing_size)
        return info


def _compact_count(count):
    """At most 4 characters: 0-9999, then 10k-999k, then 1M+."""
    if count < 10000:
        return str(count)
    if count < 1000000:
        return '{}k'.format(count // 1000)
    return '{}M'.format(min(count // 1000000, 999))


def _display_size(width, height, pixel_aspect):
    # Display aspect only. Overlay coordinates stay in the original camera pixels.
    num, den = pixel_aspect
    return QSize(width * num, height * den)


class DisplayScaler:
    """Reduce the newest live frame to the canvas size on its own thread (INTER_AREA).

    ``source()`` returns the newest display frame dict or None (the worker's
    take_display_frame). The UI thread only wraps the result in a QImage and
    draws it 1:1. Frames that already fit are passed through (never upscaled).
    """

    POLL_S = 0.004

    def __init__(self, source):
        self._source = source
        self._lock = threading.Lock()
        self._target = (0, 0, False)
        self._latest = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name='display-scaler', daemon=True)
        self._thread.start()

    def set_target(self, width, height, stretched=False):
        """Canvas size in physical pixels; stretched: the picture takes exactly this shape (S14 C1)."""
        with self._lock:
            self._target = (max(0, int(width)), max(0, int(height)), bool(stretched))

    def take(self):
        """The newest scaled frame dict (with 'source_size'), or None if nothing new."""
        with self._lock:
            latest, self._latest = self._latest, None
        return latest

    def is_alive(self):
        return self._thread.is_alive()

    def stop(self, timeout=2.0):
        self._stop.set()
        self._thread.join(timeout)

    @staticmethod
    def fit(frame, target, pixel_aspect=(1, 1), stretched=False):
        height, width = frame.shape[:2]
        if target[0] <= 0 or target[1] <= 0:
            return frame
        if stretched:                                     # each side on its own, never enlarged here
            size = min(width, target[0]), min(height, target[1])
            return frame if size == (width, height) else cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
        fitted = _display_size(width, height, pixel_aspect).scaled(QSize(*target), Qt.AspectRatioMode.KeepAspectRatio)
        if fitted.isEmpty():
            return frame
        if fitted.width() >= width or fitted.height() >= height:
            return frame                                  # never upscale (no blur)
        return cv2.resize(frame, (fitted.width(), fitted.height()), interpolation=cv2.INTER_AREA)

    def _run(self):
        while not self._stop.wait(self.POLL_S):
            try:
                display = self._source()
                if display is None:
                    continue
                frame = display['frame']
                with self._lock:
                    *target, stretched = self._target
                scaled = dict(display)
                scaled['frame'] = self.fit(frame, target, display.get('pixel_aspect', (1, 1)), stretched)
                scaled['source_size'] = (frame.shape[1], frame.shape[0])
            except (cv2.error, KeyError, AttributeError, ValueError) as error:
                _log_rate_limited('display-scaler', 'Display scaling failed: %s', error)
                continue
            with self._lock:
                self._latest = scaled


class VideoCanvas(QWidget):
    def __init__(self, empty_text=S.EMPTY_CANVAS):
        super().__init__()
        self.setMinimumSize(520, 360)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self._frame_reference = None
        self._image = QImage()
        self._overlay_boxes = []
        self._overlay_age = 0
        self.last_overlay_labels = []          # what the last paint wrote on the boxes (for tests)
        self.last_overlay_label_rects = []     # and where (canvas QRect per label)
        self.stale_text = ''
        self.hud_text = ''                  # S15 V4: ui.video_plate: ms, loss, kbit/s, or what is wrong
        self._source_size = None            # (w, h) of the camera frame the overlays refer to
        self._pixel_aspect = (1, 1)
        self.last_paint_scaled = False
        self.stretched = False              # S14 C1: the custom layout fills the widget, whatever the video's shape
        self.resized = None                 # callback: the display target size changed
        self.corrupted_indicator = False
        self.draw_mode = False
        self.roi_allowed = True            # S10 U3: False on an extra camera: ROI is the detector camera's
        self.roi_state = RoiState()
        self.show_regions = True
        self.roi_changed = None
        self._drawing = False
        self._draw_start = None
        self._draw_current = None
        self._hover_position = (2.0, 2.0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        self._empty_label = QLabel(
            empty_text,
            self,
        )
        self._empty_label.setObjectName('mutedLabel')
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        layout.addWidget(self._empty_label)

    def set_draw_mode(self, enabled):
        self.draw_mode = bool(enabled)
        self.setCursor(
            Qt.CursorShape.CrossCursor
            if self.draw_mode
            else Qt.CursorShape.ArrowCursor
        )
        self.update()

    def clear_ignore_regions(self):
        self.roi_state.clear()
        self._notify_roi_changed()
        self.update()

    def source_frame_size(self):
        """(w, h) of the source frame shown (the displayed image may be reduced)."""
        if self._source_size is not None:
            return self._source_size
        return (self._image.width(), self._image.height())

    def picture_shape(self):
        """Width / height of the picture as it is shown, None before the first frame (S13 U2)."""
        if self._image.isNull():
            return None
        size = _display_size(*self.source_frame_size(), self._pixel_aspect)
        return size.width() / size.height() if size.height() > 0 else None

    def set_stretched(self, on):
        """Fill the whole widget; x and y then have scales of their own, for the boxes, zones and clicks too."""
        if bool(on) == self.stretched:
            return
        self.stretched = bool(on)
        if self.resized is not None:
            self.resized()
        self.update()

    def _image_geometry(self):
        if self._image.isNull():
            return None
        if self.stretched:
            return self.rect() if self.width() > 0 and self.height() > 0 else None
        image_size = _display_size(*self.source_frame_size(), self._pixel_aspect).scaled(
            self.size(), Qt.AspectRatioMode.KeepAspectRatio
        )
        if image_size.width() <= 0 or image_size.height() <= 0:
            return None
        return QRect(
            (self.width() - image_size.width()) // 2,
            (self.height() - image_size.height()) // 2,
            image_size.width(),
            image_size.height(),
        )

    def _canvas_to_source(self, canvas_x, canvas_y):
        target = self._image_geometry()
        if target is None:
            return 0.0, 0.0
        x = _clamp((canvas_x - target.left()) / target.width(), 0.0, 1.0)
        y = _clamp((canvas_y - target.top()) / target.height(), 0.0, 1.0)
        return x, y

    def _norm_to_canvas(self, nx, ny):
        """Convert normalized (0..1) image coordinates to canvas pixels."""
        target = self._image_geometry()
        if target is None:
            return int(nx), int(ny)
        return (
            target.left() + int(round(float(nx) * target.width())),
            target.top() + int(round(float(ny) * target.height())),
        )

    def _pixel_to_canvas(self, px, py):
        """Convert source-pixel coordinates to canvas pixels.

        Overlay boxes arrive in current frame pixels; dividing by the current
        QImage size is what makes them land on the displayed image for every
        source resolution and letterbox layout.
        """
        target = self._image_geometry()
        image_width, image_height = self.source_frame_size()
        if target is None or image_width <= 0 or image_height <= 0:
            return int(px), int(py)
        return (
            target.left()
            + int(round(float(px) * target.width() / image_width)),
            target.top()
            + int(round(float(py) * target.height() / image_height)),
        )

    def _is_in_image(self, position):
        target = self._image_geometry()
        return target is not None and target.contains(position)

    def set_frame(self, frame, overlay_boxes=None, overlay_age=0, corrupted=False, source_size=None,
                  pixel_aspect=(1, 1)):
        """Show ``frame``; ``source_size`` is the camera frame size when ``frame`` was reduced for display."""
        if not frame.flags['C_CONTIGUOUS']:
            frame = np.ascontiguousarray(frame)   # S11 C1: PyAV pads rows (non-C-contiguous): QImage rejects that buffer
        self._frame_reference = frame             # keep the buffer alive while the QImage uses it
        self._source_size = tuple(source_size) if source_size is not None else None
        self._pixel_aspect = pixel_aspect
        self._overlay_boxes = [tuple(box) for box in (overlay_boxes or [])]
        self._overlay_age = int(overlay_age)
        self.corrupted_indicator = bool(corrupted)
        self._empty_label.hide()
        height, width = frame.shape[:2]
        self._image = QImage(
            frame.data,
            width,
            height,
            int(frame.strides[0]),
            QImage.Format.Format_BGR888,
        )
        self.update()

    def paintEvent(self, event):
        event.accept()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#080d16'))
        if self._image.isNull():
            return

        target = self._image_geometry()
        if target is None:
            return
        ratio = self.devicePixelRatioF()
        fitted = (abs(self._image.width() - target.width() * ratio) <= 1
                  and abs(self._image.height() - target.height() * ratio) <= 1)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        if fitted:
            # already reduced off the UI thread (DisplayScaler): draw 1:1, no scaling here
            self._image.setDevicePixelRatio(ratio)
            painter.drawImage(target.topLeft(), self._image)
        else:
            # video files, or a source smaller than the canvas: nearest-neighbour, never blurred
            self._image.setDevicePixelRatio(1.0)
            painter.drawImage(target, self._image)
        self.last_paint_scaled = not fitted

        self._paint_overlay_boxes(painter, target)
        self._paint_roi_overlay(painter)
        if self.corrupted_indicator:
            self._paint_corrupted_marker(painter, target)
        if self.stale_text:
            self._paint_stale_banner(painter, target)
        if self.hud_text:
            self._paint_hud(painter, target)

    def _paint_hud(self, painter, target):
        """S15 V4: the numbers of the live video in the bottom-left corner of the picture."""
        font = QFont(painter.font())
        font.setPixelSize(max(12, self._label_font_px() - 2))
        metrics = QFontMetrics(font)
        pad = max(3, font.pixelSize() // 4)
        height = metrics.height() + pad          # bottom-left: the top-left is the БИТИЙ КАДР badge's
        plate = QRect(target.left() + pad, target.bottom() - pad - height,
                      max(metrics.horizontalAdvance(self.hud_text), metrics.horizontalAdvance(widest(self.hud_text)))
                      + 2 * pad, height)
        warn = self.hud_text.startswith('відео: ')          # a state in words: something is wrong
        painter.fillRect(plate, QColor(120, 20, 20, 200) if warn else QColor(8, 13, 22, HUD_PLATE_ALPHA))
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(plate, Qt.AlignmentFlag.AlignCenter, self.hud_text)

    def set_hud_text(self, text):
        if text != self.hud_text:
            self.hud_text = text
            self.update()

    def _label_font_px(self):
        """Label font follows the shown image height (~3 %), readable from 13 to 28 px."""
        target = self._image_geometry()
        height = target.height() if target is not None else self.height()
        return int(min(28, max(13, round(height * 0.03))))

    def _paint_overlay_boxes(self, painter, target):
        """Confirmed boxes with 'НОВИЙ ОБ’ЄКТ #<id>' on a dark plate, in the box colour."""
        labels = []
        plates = []
        if self._overlay_boxes:
            colour = QColor(100, 255, 100)
            font = QFont(painter.font())
            font.setPixelSize(self._label_font_px())
            font.setBold(True)
            age_font = QFont(font)
            age_font.setBold(False)
            age_font.setPixelSize(max(10, int(font.pixelSize() * 0.7)))
            metrics = QFontMetrics(font)
            age_metrics = QFontMetrics(age_font)
            pad = max(2, font.pixelSize() // 5)
            for box_px in self._overlay_boxes:
                if len(box_px) < 4:
                    continue
                x1_px, y1_px, x2_px, y2_px = box_px[:4]
                cx1, cy1 = self._pixel_to_canvas(x1_px, y1_px)
                cx2, cy2 = self._pixel_to_canvas(x2_px, y2_px)
                rect = QRect(min(cx1, cx2), min(cy1, cy2), abs(cx2 - cx1), abs(cy2 - cy1))
                painter.setPen(QPen(colour, 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(rect)

                text = track_label_text(box_px[4] if len(box_px) > 4 else None)
                # the age marker: only when the box comes from an older processed frame
                age = '{}к'.format(self._overlay_age) if self._overlay_age > 0 else ''   # кадрів тому
                text_w = metrics.horizontalAdvance(text)
                age_w = age_metrics.horizontalAdvance(' ' + age) if age else 0
                plate = track_label_rect(rect, text_w + age_w + 2 * pad, metrics.height() + pad, target)
                painter.fillRect(plate, QColor(8, 13, 22, 220))
                painter.setPen(colour)
                painter.setFont(font)
                baseline = plate.top() + pad // 2 + metrics.ascent()
                painter.drawText(plate.left() + pad, baseline, text)
                if age:
                    painter.setFont(age_font)
                    painter.drawText(plate.left() + pad + text_w, baseline, ' ' + age)
                labels.append(text + (' ' + age if age else ''))
                plates.append(plate)
        self.last_overlay_labels = labels
        self.last_overlay_label_rects = plates

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.resized is not None:
            self.resized()

    def set_stale_text(self, text):
        """Show 'немає сигналу N с' over the last frame ('' hides it)."""
        if text != self.stale_text:
            self.stale_text = text
            self.update()

    def _paint_stale_banner(self, painter, target):
        """S10 U3: the last good frame stays as it is (no darkening); the state is small, top right."""
        font = QFont(painter.font())
        font.setPixelSize(max(11, self._label_font_px() - 3))
        metrics = QFontMetrics(font)
        pad = max(3, font.pixelSize() // 4)
        width = min(target.width(), metrics.horizontalAdvance(self.stale_text) + 2 * pad)
        plate = QRect(target.right() - width + 1, target.top(), width, metrics.height() + pad)
        painter.fillRect(plate, QColor(8, 13, 22, 210))
        painter.setFont(font)
        painter.setPen(QColor(255, 200, 60))
        painter.drawText(plate, Qt.AlignmentFlag.AlignCenter, self.stale_text)

    @staticmethod
    def _paint_corrupted_marker(painter, target):
        """Small marker in the image corner: the processor skipped this frame."""
        badge = QRect(target.left() + 8, target.top() + 8, 132, 22)
        painter.fillRect(badge, QColor(200, 30, 30))
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, 'БИТИЙ КАДР')

    def _rect_to_canvas(self, rect_norm):
        x1, y1, x2, y2 = rect_norm
        cx1, cy1 = self._norm_to_canvas(x1, y1)
        cx2, cy2 = self._norm_to_canvas(x2, y2)
        return QRect(
            min(cx1, cx2),
            min(cy1, cy2),
            max(1, abs(cx2 - cx1)),
            max(1, abs(cy2 - cy1)),
        )

    def _paint_roi_overlay(self, painter):
        if not self.show_regions:
            return
        for index, rect in enumerate(self.roi_state.working):
            target = self._rect_to_canvas(rect)
            applied = rect in self.roi_state.committed
            painter.fillRect(
                target,
                QColor(255, 70, 70, 80)
                if applied
                else QColor(255, 220, 70, 80),
            )
            if applied:
                pen = QPen(QColor(255, 80, 80, 230), 2)
            else:
                pen = QPen(QColor(255, 210, 60, 240), 2, Qt.PenStyle.DashLine)
            if (
                self.draw_mode
                and index == self.roi_state.index_at(self._hover_position)
            ):
                pen.setColor(QColor(255, 255, 255, 255))
                pen.setWidth(3)
            painter.setPen(pen)
            painter.drawRect(target)

        if self._drawing and self._draw_start and self._draw_current:
            start_x, start_y = self._draw_start
            current_x, current_y = self._draw_current
            preview = self._rect_to_canvas(
                (
                    min(start_x, current_x),
                    min(start_y, current_y),
                    max(start_x, current_x),
                    max(start_y, current_y),
                )
            )
            painter.fillRect(preview, QColor(255, 220, 70, 70))
            painter.setPen(QPen(QColor(255, 220, 70, 240), 2, Qt.PenStyle.DashLine))
            painter.drawRect(preview)

    def _notify_roi_changed(self):
        if self.roi_changed is not None:
            self.roi_changed()

    def mousePressEvent(self, event):
        if not self.draw_mode:
            event.ignore()
            return
        position = event.position().toPoint()
        if not self._is_in_image(position):
            event.ignore()
            return
        if event.button() == Qt.MouseButton.RightButton:
            point = self._canvas_to_source(position.x(), position.y())
            if self.roi_state.remove_at(point) is not None:
                self._notify_roi_changed()
                self.update()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drawing = True
            self._draw_start = self._canvas_to_source(position.x(), position.y())
            self._draw_current = self._draw_start
            self.update()
            event.accept()
            return
        event.ignore()

    def mouseMoveEvent(self, event):
        position = event.position().toPoint()
        self._hover_position = self._canvas_to_source(position.x(), position.y())
        if self.draw_mode:
            self.update()
        if self._drawing:
            self._draw_current = self._canvas_to_source(position.x(), position.y())
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if not self._drawing or event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self._drawing = False
        if self._draw_start and self._draw_current:
            start_x, start_y = self._draw_start
            current_x, current_y = self._draw_current
            target = self._image_geometry()
            if target is not None and target.width() > 0 and target.height() > 0:
                width = abs(current_x - start_x) * target.width()
                height = abs(current_y - start_y) * target.height()
                if width >= 6.0 and height >= 6.0:
                    self.roi_state.add(
                        (
                            min(start_x, current_x),
                            min(start_y, current_y),
                            max(start_x, current_x),
                            max(current_y, start_y),
                        )
                    )
                    self._notify_roi_changed()
        self._draw_start = None
        self._draw_current = None
        self.update()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.roi_allowed:
            if self._draw_start is not None or self._drawing:
                self._drawing = False
                self._draw_start = None
                self._draw_current = None
            else:
                self.set_draw_mode(not self.draw_mode)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        if self.draw_mode:
            event.accept()
            return
        super().contextMenuEvent(event)

    def toggle_show_regions(self):
        self.show_regions = not self.show_regions
        self.update()

    def clear_frame(self):
        self._frame_reference = None
        self._image = QImage()
        self._overlay_boxes = []
        self._overlay_age = 0
        self.stale_text = ''
        self.hud_text = ''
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
    gstreamerProbed = Signal(object)

    def __init__(self, initial_args=None, session_dir=None):
        super().__init__()
        keep_wheel_for_scrolling(QApplication.instance())
        self._gstreamer_status = None
        self.gstreamerProbed.connect(self._apply_gstreamer_status)
        self.setWindowTitle(S.APP_TITLE)
        self.setMinimumSize(QSize(1100, 720))
        self.resize(1500, 920)
        self.selected_source_type = None
        self.selected_algorithm = DEFAULT_ALGORITHM
        if initial_args and initial_args.webcam is not None:
            self.selected_source_type = 'camera'
        elif initial_args and initial_args.input:
            self.selected_source_type = 'video'
        elif initial_args and getattr(initial_args, 'rtsp', None):
            self.selected_source_type = 'rtsp'
        self.session_dir = Path(session_dir) if session_dir is not None else None
        self.screenshot_writer = (
            ScreenshotWriter(self.session_dir)
            if self.session_dir is not None
            else None
        )
        self.settings_store = open_settings_store()
        self._video_plates = {}                  # camera name -> VideoPlate (S15 V4)
        self.settings_values = self._load_settings()
        # --transport of a --rtsp session: shown instead of the saved choice until the user
        # picks a transport in the form (Reset / Load keep it); never saved
        self._session_rtsp_transport = None
        self.worker = None
        self.worker_source_type = None
        self.last_frame_sequence = 0
        self._file_overlay_boxes = []          # last boxes of a video file frame
        self.current_source = None
        self.output_path_custom = False
        self._last_error = None
        self._alarm_active = False             # an alert is sounding until acknowledged
        self._alarm_testing = False            # the 'Тест звуку' button is playing
        self._alert_events = 0                 # new-object alerts this session
        self._alarm = alarm.AlarmPlayer.default(beep=QApplication.beep)
        self._alarm_test_timer = QTimer(self)
        self._alarm_test_timer.setSingleShot(True)
        self._alarm_test_timer.setInterval(2000)
        self._alarm_test_timer.timeout.connect(self._end_alarm_test)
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
        # S10 U2: the window's journal, STOP and its global key (Pause)
        self.journal = UiJournal()
        if getattr(self, '_pairs_migrated', None):
            self.journal.add(JOURNAL_INFO, 'відео', pairs_migration_text(self.settings_values, self._pairs_migrated))
        self.actions = Actions(self.journal, self)
        self.global_hotkey = GlobalHotkey(lambda: self.actions.stop(*STOP_PAUSE))
        # FRAMEGUARD_GLOBAL_HOTKEY=0 (the tests): never take the system-wide Pause key
        self._global_hotkey_enabled = os.environ.get('FRAMEGUARD_GLOBAL_HOTKEY', '1') != '0'
        self.ip_profile = ''
        self._video_defaults = {key: self.settings_values.get(key, '') for key in VIDEO_OPTIONS}
        self._applied_video = {}
        # S10 U3: the cameras of the IP window (profile / «без робота»), extra cameras display only
        self.cameras = CameraSession(self.journal, self._make_extra_camera,
                                     srt_latency_ms=lambda: self._capture_settings()['srt_latency_ms'])
        # Shown stream of a CLI session, kept in the old weak_link_mode key.
        self._form_stream = 'sd' if self.settings_values.get('weak_link_mode') else 'hd'
        self._retired_workers = set()          # captures the detector left (S13 A3), until they have ended
        self._detector_goes_to = None          # the detector's next camera, while its tile's session ends
        self.waiting = WaitingChanges(self._value_in_force)      # S16 B5: the Детектор tab of the IP window
        self._controls_running = False
        self._camera_zones = {}                # (profile, camera) -> its ignore zones, while the detector is elsewhere
        self._build_ui()
        self._start_gstreamer_probe()
        self._refresh_roi_controls()
        self._install_copy_selection_filters()
        self._enable_label_text_selection()
        self._restore_controls()
        self._show_camera_transport()
        self._apply_styles()
        if self.screenshot_writer is not None:
            self.screenshot_writer.saved.connect(self._screenshots_saved)
            self.screenshot_writer.errorOccurred.connect(self._show_screenshot_error)
            self.screenshot_writer.droppedChanged.connect(self._screenshots_dropped)
            self.screenshot_writer.start()
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self._refresh_frame)
        self.refresh_timer.start(16)
        self.top_bar_timer = QTimer(self)
        self.top_bar_timer.timeout.connect(self._update_top_bar)
        self.top_bar_timer.start(500)
        # Debounced 'restarts_model' changes: key -> latest value not yet sent.
        self._pending_model_settings = {}
        self._worker_settings = {}
        self._status_before_pending = ''
        self._model_apply_timer = QTimer(self)
        self._model_apply_timer.setSingleShot(True)
        self._model_apply_timer.setInterval(MODEL_APPLY_DELAY_MS)
        self._model_apply_timer.timeout.connect(self._apply_pending_model_settings)
        QTimer.singleShot(0, self._alarm.prepare)       # S13 A1: the sound is loaded before the first alert
        note = self._restore_algorithm_choice()
        if note:
            self._set_status(note)
        if initial_args and initial_args.webcam is not None:
            QTimer.singleShot(0, lambda: self._start_camera(initial_args.webcam))
        elif initial_args and initial_args.input:
            QTimer.singleShot(0, lambda: self._start_video(
                initial_args.input,
                initial_args.output,
                initial_args.fps,
            ))
        elif initial_args and getattr(initial_args, 'rtsp', None):
            QTimer.singleShot(0, lambda: self._start_rtsp_from_arguments(
                initial_args.rtsp, getattr(initial_args, 'transport', None),
                weak_link=bool(getattr(initial_args, 'weak_link', False)),
                sub_url=getattr(initial_args, 'sub_url', None)))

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
        if not row.objectName().startswith(
            ('legacyRow:', 'sourceWidget:', 'paramRow:')
        ):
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
        stored = {
            key: self.settings_store.value(key, default)
            for key, default in DEFAULT_SETTINGS.items()
            if self.settings_store.contains(key)
        }
        if (
            self.settings_store.contains('ocsort_max_age')
            and not self.settings_store.contains('tracker_max_age')
        ):
            stored['tracker_max_age'] = self.settings_store.value(
                'ocsort_max_age', DEFAULT_SETTINGS['tracker_max_age']
            )
        if self.settings_store.contains(LEGACY_MIN_AREA_KEY):
            stored[LEGACY_MIN_AREA_KEY] = self.settings_store.value(LEGACY_MIN_AREA_KEY)
        old_morph_keys = [key for key in LEGACY_SUBSENSE_MORPH_KEYS.values()
                          if self.settings_store.contains(key)]
        for key in old_morph_keys:
            stored[key] = self.settings_store.value(key)
        if stored and 'capture_backend' not in stored:
            stored['capture_backend'] = 'ffmpeg'      # saved before the choice existed: they read with FFmpeg
        if not self.settings_store.contains(RTSP_TIMEOUT_MIGRATION):
            migrate_rtsp_timeout(stored)
            if 'rtsp_open_timeout_s' in stored:
                self.settings_store.setValue('rtsp_open_timeout_s', stored['rtsp_open_timeout_s'])
            self.settings_store.setValue(RTSP_TIMEOUT_MIGRATION, True)
        stored = migrate_warmup_settings(stored)
        stored = migrate_morphology_settings(stored)
        stored = migrate_min_area_settings(stored)
        for key, value in migrate_night_settings(stored).items():
            if key not in stored:                            # once: from now on the value is saved
                stored[key] = value
                self.settings_store.setValue(key, value)
        if self.settings_store.contains(LEGACY_MIN_AREA_KEY):
            # Converted once: store the new key and drop the old one.
            self.settings_store.setValue('min_area_px', stored.get(
                'min_area_px', DEFAULT_SETTINGS['min_area_px']))
            self.settings_store.remove(LEGACY_MIN_AREA_KEY)
        settings = dict(DEFAULT_SETTINGS)
        settings.update(stored)
        settings = self._sanitize_settings(settings)
        # S12 P1: each backend + transport pair's own video values (JSON, video_pairs); not a PARAM_SPECS key
        settings['video_pairs'] = str(self.settings_store.value('video_pairs', '') or '')
        self._pairs_migrated = []
        if stored and not self.settings_store.contains(VIDEO_PAIRS_MIGRATION):
            # once: a common value the user had changed goes to the pair selected in these settings
            settings, self._pairs_migrated = migrate_video_pairs(settings)
            self.settings_store.setValue('video_pairs', settings['video_pairs'])
        if not self.settings_store.contains(VIDEO_PAIRS_MIGRATION):
            self.settings_store.setValue(VIDEO_PAIRS_MIGRATION, True)
        if old_morph_keys:
            # P2.2, converted once: the shared keys hold the values, the SuBSENSE copies go.
            for key in LEGACY_SUBSENSE_MORPH_KEYS:
                self.settings_store.setValue(key, settings[key])
            for key in old_morph_keys:
                self.settings_store.remove(key)
        if 'warmup_frames' in stored and any(
            key in stored for key in ('gsoc_warmup_frames', 'background_frames')
        ):
            self.settings_store.setValue('warmup_frames', settings['warmup_frames'])
        return settings

    def _sanitize_settings(self, settings):
        return sanitize_settings(settings)

    def _build_selection_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 32, 40, 32)
        layout.addStretch(1)

        title = QLabel(S.BRAND)
        title.setObjectName('brandTitle')
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle = QLabel(S.BRAND_SUBTITLE_START)
        subtitle.setObjectName('brandSubtitle')
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addSpacing(24)

        card, card_layout = self._make_card(S.CARD_NEW_SESSION)
        source_row_widget = QWidget()
        source_row = QHBoxLayout(source_row_widget)
        source_label = QLabel(S.INPUT_SOURCE)
        source_row.addWidget(source_label)
        self.source_type_combo = QComboBox()
        self.source_type_combo.addItem(S.SOURCE_WEBCAM, 'camera')
        self.source_type_combo.addItem(S.SOURCE_VIDEO, 'video')
        self.source_type_combo.addItem(S.SOURCE_IP, 'rtsp')
        self.source_type_combo.setCurrentIndex(2)
        self.source_type_combo.setToolTip(
            'Джерело для цього сеансу. Веб-камера і відеофайл відкривають звичне вікно; «{}» — вікно '
            'з вкладками для IP-камер і робота.'.format(S.SOURCE_IP)
        )
        source_row.addWidget(self.source_type_combo, 1)
        card_layout.addWidget(source_row_widget)
        self._register_copyable_row(
            source_row_widget,
            source_label,
            lambda field=self.source_type_combo: field.currentText(),
        )
        self.last_choice_label = QLabel('')
        self.last_choice_label.setObjectName('hintLabel')
        card_layout.addWidget(self.last_choice_label)
        self._fill_start_choices()

        # S13 U7: the start window asks only for the source; these two live in the Детектор tab / the classic sidebar
        self._detector_setup = QWidget()
        self._detector_setup.setObjectName('detectorSetup')
        setup_layout = QVBoxLayout(self._detector_setup)
        setup_layout.setContentsMargins(0, 0, 0, 0)
        algorithm_row_widget = QWidget()
        algorithm_row = QHBoxLayout(algorithm_row_widget)
        algorithm_label = self._algorithm_label = QLabel(S.DETECTION_ALGORITHM)
        algorithm_row.addWidget(algorithm_label)
        self.algorithm_combo = QComboBox()
        self.algorithm_combo.addItem('MOG2', 'mog2')
        self.algorithm_combo.addItem('GSOC', 'gsoc')
        self.algorithm_combo.addItem('SuBSENSE', 'subsense')
        # P2.1: SuBSENSE is the default (CLAUDE.md priority); before, GSOC was preselected
        self.algorithm_combo.setCurrentIndex(self.algorithm_combo.findData(DEFAULT_ALGORITHM))
        self.algorithm_combo.setToolTip(
            'Алгоритм віднімання фону: MOG2, GSOC або SuBSENSE.'
        )
        algorithm_row.addWidget(self.algorithm_combo, 1)
        self.algorithm_combo.currentIndexChanged.connect(self._algorithm_chosen)
        setup_layout.addWidget(algorithm_row_widget)
        self._register_copyable_row(
            algorithm_row_widget,
            algorithm_label,
            lambda field=self.algorithm_combo: field.currentText(),
        )

        self.processing_mode_combo = self._add_combo(
            setup_layout,
            S.PROCESSING_DETAIL,
            'processing_max_dimension',
            (
                (S.PROCESSING_FAST, 320),
                (S.PROCESSING_BALANCED, 640),
                (S.PROCESSING_FULL, 0),
            ),
            'Обмежує найбільшу сторону кадру, який обробляє детектор: менше — швидше. Показ і вихідне '
            'відео лишаються в розмірі джерела; на меншому розмірі дрібні деталі можуть губитися.',
        )

        algorithm_hint = QLabel(
            S.MORE_ALGORITHMS
        )
        algorithm_hint.setObjectName('hintLabel')
        algorithm_hint.setWordWrap(True)
        setup_layout.addWidget(algorithm_hint)
        layout.addWidget(card, alignment=Qt.AlignmentFlag.AlignHCenter)

        self.choose_setup_button = QPushButton(S.CHOOSE)
        self.choose_setup_button.setObjectName('primaryButton')
        self.choose_setup_button.clicked.connect(self._start_clicked)
        layout.addWidget(
            self.choose_setup_button,
            alignment=Qt.AlignmentFlag.AlignHCenter,
        )
        self.start_error_label = QLabel('')
        self.start_error_label.setObjectName('startError')
        self.start_error_label.setStyleSheet('color: #ff8a8a;')
        self.start_error_label.setWordWrap(True)
        self.start_error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.start_error_label.hide()
        layout.addWidget(self.start_error_label)
        layout.addStretch(1)
        return page

    def _algorithm_chosen(self, _index=None):
        """S13 U7: another algorithm is a new model and warm-up, the video stays open. In the IP window it waits."""
        algorithm = self.algorithm_combo.currentData()
        if not algorithm:
            return
        if self._changes_wait():
            self._detector_tab_changed(ALGORITHM, algorithm)
        elif algorithm != self.selected_algorithm:
            self._apply_values({ALGORITHM: algorithm})

    def _select_algorithm(self, algorithm):
        index = self.algorithm_combo.findData(algorithm)
        if index >= 0:
            self._set_control_value(self.algorithm_combo, algorithm)
            self.selected_algorithm = algorithm

    # -- S16 B5: changes of the Детектор tab wait for «Застосувати зміни» --------------------------------------
    def _changes_wait(self):
        """Only the tab of the IP window has the button; the webcam and file window works at once, as before."""
        return hasattr(self, 'ip_page') and self.page_stack.currentWidget() is self.ip_page

    def _value_in_force(self, name):
        if name == ALGORITHM:
            return self.selected_algorithm
        if name == CAMERA:
            detector = self.cameras.setup.detector()
            return self._detector_goes_to or (detector.name if detector is not None else '')
        return self.settings_values.get(name)

    def _in_detector_tab(self, key):
        return key in self._param_controls or key in (ALGORITHM, CAMERA, 'processing_max_dimension')

    def _detector_tab_changed(self, name, value):
        """A field of the tab was changed by hand."""
        if not self._changes_wait():
            if name == CAMERA:
                self._detector_camera_chosen(value)
            else:
                self._setting_changed(name, value)
            return
        self.waiting.put(name, value)
        if name in (ALGORITHM, 'tracker_type'):
            self._apply_param_level()                # the rows of what is chosen, also before it works
            self._enable_model_fields()
        self._show_waiting()

    def _let_wait(self, values):
        """Several values at once (a preset, a file, defaults): the tab shows them, nothing works with them yet."""
        for name, value in values.items():
            self.waiting.put(name, value)
        self._restore_detector_tab()

    def _restore_detector_tab(self):
        """Every field of the tab shows its waiting value, else the one in force."""
        self._set_control_value(self.algorithm_combo, self.waiting.shown(ALGORITHM))
        self._set_control_value(self.processing_mode_combo, self.waiting.shown('processing_max_dimension'))
        for key, field in self._param_controls.items():
            self._set_control_value(field, self.waiting.shown(key))
        self._fill_detector_cameras()
        self._apply_param_level()
        self._enable_model_fields()
        self._show_waiting()

    def _waiting_label(self, name):
        if name == CAMERA:
            return self.detector_camera_choice.label
        if name == ALGORITHM:
            return self._algorithm_label
        if name == 'processing_max_dimension':
            return self.findChild(QLabel, 'legacyLabel:processing_max_dimension')
        return self._param_labels.get(name)

    def _show_waiting(self):
        if not hasattr(self, 'detector_apply'):      # the first cameras load before the tab is built
            return
        for name in (CAMERA, ALGORITHM, 'processing_max_dimension', *self._param_labels):
            mark(self._waiting_label(name), name in self.waiting)
        titles = {CAMERA: 'Камера для детекції', ALGORITHM: S.DETECTION_ALGORITHM,
                  'processing_max_dimension': S.PROCESSING_DETAIL}
        names = [titles.get(name) or PARAM_SPECS[name].label if name in titles or name in PARAM_SPECS else name
                 for name in self.waiting.values]
        self.detector_apply.show_waiting(names, self.detection_state.shown != detection_state.OFF)

    def _apply_waiting(self, running=True):
        """«Застосувати зміни»: everything together. running=False: the video ends anyway, only save."""
        values = self.waiting.take()
        if not values:
            return
        camera = values.pop(CAMERA, None)
        worker, other = self.worker, self._keep_values(values)
        if camera and not running:
            self.cameras.set_detector(camera, connect=False)
        elif camera:
            self._detector_camera_chosen(camera)     # its own capture and model, with the new values
        if running and self.worker is worker and self._detector_goes_to is None:
            self._bring_worker_up_to_date(other)
        self._restore_detector_tab()
        self.journal.operator(SOURCE_SCREEN, 'детектор: зміни застосовано')
        self._set_status('Зміни детектора застосовано')

    def _cancel_waiting(self):
        self.waiting.take()
        self._restore_detector_tab()

    def _waiting_resolved(self, running=True, cancel=True):
        """Before the program closes or another profile opens. False: the user stays here."""
        if not self.waiting:
            return True
        answer = waiting_changes.ask(self, self.detector_apply.names, cancel=cancel)
        if answer == waiting_changes.APPLY:
            self._apply_waiting(running)
        elif answer == waiting_changes.DROP:
            self._cancel_waiting()
        return answer != waiting_changes.CANCEL

    def _keep_values(self, values):
        """These values are in force from now on and saved. True: the algorithm is another one."""
        values = dict(values)
        algorithm = values.pop(ALGORITHM, None) or self.selected_algorithm
        other = algorithm != self.selected_algorithm
        self.settings_values.update(values)
        for key, value in values.items():
            self.settings_store.setValue(key, value)
        if other:
            self.selected_algorithm = algorithm
            self.settings_store.setValue(ALGORITHM, algorithm)
        self.waiting.settle()
        self._restore_controls()
        if any(key in VIDEO_OPTIONS or key == 'rtsp_transport' for key in values):
            self._show_camera_transport()
        self._restore_detector_tab()
        self.algorithm_summary.setText(S.ALGORITHM_SUMMARY.format(self._algorithm_title()))
        for key in ('alarm_muted', 'alarm_volume_pct'):
            if key in values:
                self._alarm_setting_changed(key)
        return other

    def _algorithm_title(self):
        return self.algorithm_combo.itemText(self.algorithm_combo.findData(self.selected_algorithm))

    def _bring_worker_up_to_date(self, other_algorithm=True):
        """The running detector gets the values in force; its model is built anew at most once."""
        self._end_pending_model_settings()
        if self.worker is None or not self.worker.isRunning():
            return
        if not other_algorithm:
            self._push_worker_settings()
            return
        self._worker_settings = self._capture_settings()
        self.worker.set_algorithm(self.selected_algorithm, dict(self._worker_settings))
        self._set_running_controls(True)
        self._set_status('Алгоритм {}: нова модель, прогрівання'.format(self._algorithm_title()))

    def _apply_values(self, values):
        self._bring_worker_up_to_date(self._keep_values(values))

    def _restore_algorithm_choice(self):
        """Select a saved algorithm; the removed CVVideoChange becomes SuBSENSE once (P2.1).

        Returns the one-time status message, or None.
        """
        if not self.settings_store.contains('algorithm'):
            return None
        algorithm, note = migrate_algorithm(str(self.settings_store.value('algorithm') or ''))
        if note:
            LOG.info('%s', note)
            self.settings_store.setValue('algorithm', algorithm)
        self._select_algorithm(algorithm)
        return note

    def _start_clicked(self):
        """«Почати»: an error on the way is shown here and in the journal, never a button that does nothing."""
        self.start_error_label.hide()
        try:
            self._confirm_selection()
        except Exception as error:
            self._start_path_failed('Не вдалося відкрити вікно', error)

    def _back_clicked(self):
        """«⟵ Старт», with the same rule for an error."""
        try:
            self._show_selection_page()
        except Exception as error:
            self._start_path_failed('Помилка при поверненні на стартовий екран', error)

    def _start_path_failed(self, what, error):
        from robot.privacy import mask
        LOG.error('start page: %s', mask(traceback.format_exc()))          # the log never shows an address
        text = mask('{}: {}. Спробуйте ще раз; подробиці — у журналі.'.format(what, error))
        self.start_error_label.setText(text)
        self.start_error_label.show()
        self.journal.add(JOURNAL_WARNING, 'програма', text)
        self.page_stack.setCurrentWidget(self.selection_page)

    def _confirm_selection(self):
        self.selected_source_type = self.source_type_combo.currentData()
        self.selected_algorithm = self.algorithm_combo.currentData()
        self._update_source_controls()
        self.current_source = None
        self._last_error = None
        self.source_label.setText(S.NO_SOURCE)
        self.live_status.setText(S.WAITING_FOR_INPUT)
        self.region_count.setText(regions_text(0))
        self.frame_label.setText(S.FRAME_NONE)
        self._set_metric_text(self.fps_chip, S.FPS_NONE)
        self._set_metric_text(self.display_fps_chip, S.FPS_NONE)
        self._set_metric_text(self.processing_fps_label, S.FPS_NONE)
        self._set_metric_text(self.latency_label, S.MS_NONE)
        self._set_metric_text(self.dropped_frames_label, '--')
        self._set_metric_text(self.corrupted_frames_label, '--')
        self._set_metric_text(self.display_latency_label, S.MS_NONE)
        self._set_metric_text(self.stage_timing_label, '—')
        self._display_fps = 0.0
        self._last_display_refresh = None
        self._last_display_sequence = 0
        self._last_info_sequence = 0
        self.event_label.setText(S.READY)
        self.status_chip.setText(S.CHIP_READY)
        self.detection_state.reset()
        self.start_detection_button.setText(S.ENABLE_DETECTION)
        self.alert_banner.setText(S.NO_ACTIVE_ALERTS)
        self.alert_banner.setProperty('alert', False)
        self.alert_banner.style().unpolish(self.alert_banner)
        self.alert_banner.style().polish(self.alert_banner)
        self.canvas.clear_frame()
        if self.selected_source_type == 'rtsp':
            profile = self._last_profile
            self._remember_start_choice('rtsp', profile)
            self._enter_ip_mode(profile)
        else:
            self._remember_start_choice(self.selected_source_type, '')
            self._enter_classic_mode()

    # -- S10 U2: start choices and the two windows ------------------------------------------------------------
    def _fill_start_choices(self):
        """Remember only a profile still present in the store."""
        store = ProfileStore()
        names = store.names()
        if store.warning:
            LOG.warning('%s', store.warning)
        self._profile_names = names
        source = str(self.settings_store.value(LAST_SOURCE_KEY, '') or '')
        profile = str(self.settings_store.value(LAST_PROFILE_KEY, '') or '')
        if source and self.selected_source_type is None:
            index = self.source_type_combo.findData(source)
            if index >= 0:
                self.source_type_combo.setCurrentIndex(index)
        self._last_profile = profile if profile in names else ''
        self.last_choice_label.setText(last_choice_text(source, profile, names) if source else '')

    def _remember_start_choice(self, source, profile):
        self.settings_store.setValue(LAST_SOURCE_KEY, source)
        self.settings_store.setValue(LAST_PROFILE_KEY, profile)

    def _enter_ip_mode(self, profile, cli_only=False):
        """The tabbed IP-camera / robot window; the shared panels move into its tabs."""
        page = self.ip_page
        panels = self._panels
        panels.move('status', page.detector_header)
        panels.move('metrics', page.detector_header, 1)
        for name in ('setup', 'detection', 'parameter_buttons', 'screenshots'):
            panels.move(name, page.detector_left)
        panels.move('parameters', page.detector_right)
        page.detector_left.addWidget(self.stage_table)         # S10 U8: after the moved panels
        page.detector_left.addWidget(self.events_gallery)
        panels.release('video')                # S13 A2: its only place here is the detector camera's tile
        self.connect_rtsp_button.hide()        # Керування's «Підключити відео» does it
        self.rtsp_controls.show()
        self.ip_profile = profile
        self._show_session_profile(profile)
        self.robot_pages.set_profile(profile)
        self.canvas.setMinimumSize(1, 1)       # S13 U2: the tile gives the size; the classic window keeps 520x360
        self.stop_source_button.hide()         # S13 U8: «Відключити відео» does it here
        self.canvas._empty_label.setText(S.IP_EMPTY_CANVAS)
        self._load_cameras(profile, cli_only=cli_only)
        self.page_stack.setCurrentWidget(page)
        self._apply_param_level()
        self._register_global_hotkey()
        self.roi_hint.setText(ROI_HINT_IP)
        self.robot_ui.update_buttons()

    # -- S10 U3: cameras --------------------------------------------------------------------------------------
    def _build_settings_pages(self):
        """S10 U8: Налаштування → Вивід, Перевірка відео, Конфіденційність, Файли, Сервіс."""
        page = self.ip_page
        output = QWidget()
        output_layout = QVBoxLayout(output)
        output_layout.setContentsMargins(0, 0, 0, 0)
        output_layout.setSpacing(14)
        output_layout.addWidget(self.video_record.settings_widget)
        snapshots_title = QLabel('Знімки подій')
        snapshots_title.setObjectName('sectionTitle')
        output_layout.addWidget(snapshots_title)
        snapshots_dir = str(self.session_dir) if self.session_dir is not None else str(ROOT_DIR / 'screenshots')
        snapshots_hint = QLabel('Знімки кожної тривоги (кадр, кадр з позначками, маска) — у теці сеансу: {}. '
                                'Відео з позначками для відеофайлів — у вікні «Відеофайл», як і раніше.'
                                .format(snapshots_dir))
        snapshots_hint.setObjectName('hintLabel')
        snapshots_hint.setWordWrap(True)
        output_layout.addWidget(snapshots_hint)
        open_snapshots = QPushButton('Відкрити теку знімків')
        open_snapshots.setObjectName('output:openSnapshots')
        open_snapshots.setToolTip('Відкрити теку знімків цього сеансу у Провіднику.')
        open_snapshots.clicked.connect(lambda: self._open_folder(snapshots_dir))
        output_layout.addWidget(open_snapshots, 0, Qt.AlignmentFlag.AlignLeft)
        page.add_settings_tab('Вивід', output)
        self.video_check_page = VideoCheckPage(self._video_check_source)
        page.add_settings_tab('Перевірка відео', self.video_check_page)
        self.privacy_page = PrivacyPage(self.settings_store)
        self.privacy_page.changed.connect(self._show_addresses)
        page.add_settings_tab('Конфіденційність', self.privacy_page)
        from robot.settings import default_robot_settings_dir
        self.files_page = FilesPage([
            ('Журнали, поїздки, відео', str(ROOT_DIR / 'logs')),
            ('Знімки подій', snapshots_dir),
            ('Налаштування робота (профілі, пульт, прив’язки)', default_robot_settings_dir()),
            ('Тека програми (параметри JSON)', str(ROOT_DIR), False),
        ], open_url=self._open_folder)
        page.add_settings_tab('Файли', self.files_page)
        self.service_page = ServicePage()
        self.service_page.profile_added.connect(lambda _name: self._service_profile_added())
        page.add_settings_tab('Сервіс', self.service_page)
        self._show_addresses(self.privacy_page.show_addresses.isChecked())

    def _build_detector_panels(self):
        """S10 U8: Детектор → camera for detection, stage table with the budget, events gallery, advanced toggle."""
        page = self.ip_page
        self.detector_camera_choice = DetectorCameraChoice()
        self.detector_camera_choice.chosen.connect(lambda name: self._detector_tab_changed(CAMERA, name))
        self.detector_apply = page.detector_apply
        self.detector_apply.apply.clicked.connect(lambda: self._apply_waiting())
        self.detector_apply.cancel.clicked.connect(self._cancel_waiting)
        page.detector_left.addWidget(self.detector_camera_choice)
        self.sample_box = SampleBox()
        self.sample_box.button.clicked.connect(lambda: self.action_bindings.catalog.run('record.sample', SOURCE_SCREEN))
        self.sample_box.open_folder.clicked.connect(self._open_samples)
        page.detector_left.addWidget(self.sample_box)
        self.stage_table = StageTable()            # placed after the moved panels (_enter_ip_mode)
        snapshots = self.session_dir if self.session_dir is not None else ROOT_DIR / 'screenshots'
        self.events_gallery = EventsGallery(snapshots, open_url=self._open_folder)
        self.show_advanced_params = QCheckBox('Показати розширені параметри')
        self.show_advanced_params.setObjectName('showAdvancedParams')
        self.show_advanced_params.setToolTip('[NEW] Розширені параметри (ті, що рідко треба міняти) у вкладці '
                                             'Детектор. Вимкнено — лише основні. Вікно веб-камери / файлу показує '
                                             'всі, як і раніше. Вимкнено (за замовчуванням).')
        self.show_advanced_params.toggled.connect(self._apply_param_level)
        page.detector_right.addWidget(self.show_advanced_params)

    def _save_sample(self):
        """S15 R: (began, what to say). The worker keeps the last seconds; the pictures stay in logs/samples."""
        worker = self.worker
        samples = getattr(worker, 'samples', None)
        if samples is None or not worker.isRunning() or self.worker_source_type != 'rtsp':
            return False, 'відео камери не працює, записувати нічого'
        if samples.busy:
            return False, 'приклад уже записується'
        if not samples.save():
            return False, 'детектор ще не отримав жодного кадру'
        self.sample_box.recording()
        return True, 'записую приклад: останні {:.0f} с і наступні {:.0f} с'.format(BEFORE_S, AFTER_S)

    def _sample_done(self, folder, frames, error):
        text = ('приклад не записано: {}'.format(error) if error
                else 'приклад записано: {}, кадрів: {}'.format(Path(folder).name, frames))
        self.sample_box.done(text)
        self.journal.add(JOURNAL_WARNING if error else JOURNAL_INFO, 'детектор', text)

    def _open_samples(self):
        folder = samples_folder()
        folder.mkdir(parents=True, exist_ok=True)
        self._open_folder(str(folder))

    def _param_applies(self, spec):
        """S13 U8: a parameter that does nothing for the chosen algorithm or tracker is not shown at all."""
        if spec.key == 'preprocessing_blur_size':
            return self.waiting.shown(ALGORITHM) != 'subsense'
        return True                          # a model's or a tracker's own rows hide with their subsection

    def _apply_param_level(self, *_):
        """Advanced rows hidden in the IP window unless «Показати розширені»; the classic window shows all."""
        show_all = self.show_advanced_params.isChecked() or self.page_stack.currentWidget() is not self.ip_page
        shown_sections, shown_subsections = set(), set()
        for key, label in self._param_labels.items():
            row = label.parentWidget()
            spec = PARAM_SPECS.get(key)
            if row is not None and spec is not None:
                shown = (show_all or spec.group != 'Advanced') and self._param_applies(spec)
                row.setVisible(shown)
                if shown:
                    shown_sections.add(spec.section)
                    shown_subsections.add((spec.section, spec.subsection))
        for section, widgets in self._param_section_widgets.items():     # no empty headings
            for widget in widgets:
                widget.setVisible(section in shown_sections)
        algorithm_wrappers = {id(w) for sections in self._param_algorithm_sections.values() for w in sections.values()}
        for key, title in self._param_subsection_titles.items():
            wrapper = title.parentWidget()
            wrapper.setProperty('levelEmpty', key not in shown_subsections)
            if id(wrapper) not in algorithm_wrappers:
                wrapper.setVisible(key in shown_subsections)
        self._update_algorithm_controls()                       # the algorithm's subsections, now with the level

    def _detector_camera_chosen(self, name):
        if not name or self.cameras.setup.get(name) is None:
            return
        previous = self._detector_camera().name
        waiting, self._detector_goes_to = self._detector_goes_to, None
        if waiting not in (None, name, previous) and self.cameras.connected:
            self._show_camera_again(waiting)           # another choice came first: that camera is shown again
        if name == previous:
            if waiting is not None:                    # it stays: now with what was applied together with the move
                self._bring_worker_up_to_date()
            self._show_waiting()
            return
        # «Відключити відео» only asks the thread to end: a choice right after it must not connect again
        running = self.cameras.connected and self.worker is not None and self.worker.isRunning()
        camera = self.cameras.setup.get(name)
        if running:
            url, transport = self.cameras.source(camera) if camera.url else (None, None)
            if not url or not self._capture_backend_ready(self._applied_video['capture_backend']):
                self.journal.add(JOURNAL_WARNING, 'камери', 'детектор лишився на камері {}: у камери {} немає відео '
                                 '(перевірте її URL {})'.format(previous, name, camera.url_role.upper()))
                self._fill_detector_cameras()
                if waiting is not None:
                    self._bring_worker_up_to_date()
                return
            ending = self.cameras.extras[name].retire() if name in self.cameras.extras else None
            if ending is not None:
                # the window never waits for a capture thread, and a camera may allow only one session: the
                # detector goes there when the tile's own session has ended
                self._detector_goes_to = name
                self._keep_until_ended(ending)
                self._when_ended(ending, lambda: self._detector_camera_free(name))
                return
        self.cameras.set_detector(name, connect=not running)
        profile = self.cameras.profile                 # ignore zones belong to one camera's picture
        self._camera_zones[(profile, previous)] = self.canvas.roi_state.committed
        self.canvas.roi_state.replace(self._camera_zones.get((profile, name), ()))
        self._refresh_roi_controls()
        if running:
            self._move_detector(camera, url, transport, previous)
        self._show_camera_tiles()

    def _detector_camera_free(self, name):
        if self._detector_goes_to == name:
            self._detector_camera_chosen(name)

    def _keep_until_ended(self, worker):
        self._retired_workers.add(worker)              # a QThread is kept until it has ended
        worker.finished.connect(lambda: self._retired_workers.discard(worker))

    def _when_ended(self, worker, call):
        worker.finished.connect(call, Qt.ConnectionType.QueuedConnection)
        if not worker.isRunning():                     # it ended just before the connection
            QTimer.singleShot(0, call)

    def _show_camera_again(self, name):
        """A tile's own session, once the last one of that camera has ended."""
        extra = self.cameras.extras.get(name) if self.cameras.connected else None
        if extra is None or extra.worker is not None or self._detector_goes_to == name:
            return
        ending = extra.retire()
        if ending is not None:
            self._keep_until_ended(ending)
            self._when_ended(ending, lambda: self._show_camera_again(name))
            return
        self.cameras.connect_extras({name})

    def _move_detector(self, camera, url, transport, previous):
        """S13 A3: a running detector goes on at another camera at once (its own capture, a new warm-up)."""
        detecting = self.detection_state.shown != detection_state.OFF
        old = self.worker
        self._keep_until_ended(old)
        self._when_ended(old, lambda: self._show_camera_again(previous))
        self._discard_pending_model_settings()
        self.canvas.clear_frame()                      # the other camera's picture must not stay under this name
        self._start_worker('rtsp', url, '', None, transport, weak_link=camera.url_role == 'sd',
                           both_streams=camera.has_both(), keep_alarm=True)
        old.request('stop')
        self.detection_state.reset()
        self.start_detection_button.setText(S.ENABLE_DETECTION)
        if detecting:
            self._start_detection()

    def _fill_detector_cameras(self):
        if not hasattr(self, 'detector_camera_choice'):          # the first cameras load before the Детектор tab
            return
        names = [c.name for c in self.cameras.setup.cameras]
        if self.waiting.shown(CAMERA) not in names:
            self.waiting.drop(CAMERA)                            # that camera is gone
        self.waiting.settle()
        self.detector_camera_choice.set_cameras(names, self.waiting.shown(CAMERA))
        self._show_waiting()

    @staticmethod
    def _open_folder(path):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as error:
            LOG.warning('folder %s not created: %s', path, error)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _show_addresses(self, on):
        """Конфіденційність: the eye buttons start open (this screen only)."""
        self.ip_page.camera_editor.show_button.setChecked(bool(on))
        for form in self.video_check_page.forms.values():
            form.show_addresses = bool(on)
            if form.dialog is not None:
                form.dialog.runner.eye.setChecked(bool(on))
        self.service_page.eye.setChecked(bool(on))
        for page in self.robot_pages.pages.values():
            page.runner.eye.setChecked(bool(on))
        from ui.robot_view import STEP_PROFILE
        profile_page = self.robot_pages.pages.get(STEP_PROFILE)
        if profile_page is not None and hasattr(profile_page, 'eye'):
            profile_page.eye.setChecked(bool(on))

    def _refresh_video_check(self):
        if hasattr(self, 'video_check_page'):   # built after the first camera list
            self.video_check_page.refresh()

    def _apply_privacy(self):
        if hasattr(self, 'privacy_page'):       # built after the first camera list
            self._show_addresses(self.privacy_page.show_addresses.isChecked())

    def _service_profile_added(self):
        self.robot_pages.profiles_changed()

    def _make_extra_camera(self, camera, url, transport):
        return ExtraCamera(
            camera, url, transport,
            lambda source, rtsp_transport: CaptureWorker('rtsp', source, '', self._capture_settings(), None, None,
                                                         self.selected_algorithm, rtsp_transport),
            lambda: VideoCanvas(S.IP_EMPTY_CANVAS), DisplayScaler, self._extra_state_text,
            lambda text, name=camera.name: self.journal.add(JOURNAL_WARNING, 'камера {}'.format(name), text),
            self._plate_text)

    @staticmethod
    def _extra_state_text(worker):
        """An extra camera's state ('' when fine): the same words as the detector camera's HUD."""
        pair = worker_hud_state(worker, 'камера')
        if pair is None or pair[0] == 'ok':
            return ''
        state, detail = pair
        return state_words(state, detail)

    def _load_cameras(self, profile, cli_only=False):
        migrated = self.cameras.load(profile, weak_link_mode=bool(self.settings_values.get('weak_link_mode')),
                                     cli_only=cli_only)
        options = sanitize_settings({**self._video_defaults, **self.cameras.stream_options})
        if self.cameras.stream_options and 'video_pairs' not in self.cameras.stream_options:
            # S12 P1: a profile saved before the pairs: its changed common values go to its selected pair
            options, moved = migrate_video_pairs(dict(options, video_pairs=''))
            if moved:
                self.journal.add(JOURNAL_INFO, 'відео', pairs_migration_text(options, moved))
        self._applied_video = {key: options.get(key, '') for key in VIDEO_OPTIONS}
        self.settings_values.update(self._applied_video)
        self._refresh_video_check()
        self._restore_controls()
        self._show_camera_transport()
        self.video_result.clear()
        if migrated:
            self._form_stream = 'hd'
            self._setting_changed('weak_link_mode', False)       # moved into the cameras: once
        if not cli_only:
            self._old_kbps_switch()
        setup = self.cameras.setup
        page = self.ip_page
        owner = 'cli:' if cli_only else 'profile:' + self.cameras.profile
        another = page.camera_editor.owner != owner
        page.camera_editor.set_cameras(setup.cameras, 'Камери · {}'.format(self.cameras.where()), owner=owner)
        page.camera_editor.setEnabled(not cli_only)
        if cli_only:
            page.camera_editor.error_label.setText('Камера сеансу з командного рядка. Для редагування виберіть профіль.')
        if another:                             # S16 B3: only another profile closes the eyes (or Конфіденційність)
            self._apply_privacy()
        places = self._camera_window_places()
        if places != page.cameras_view.window_places:             # another profile: its own places
            page.cameras_view.close_windows()
            page.cameras_view.window_places = places
        self._show_camera_transport()
        blocked = page.layout_combo.blockSignals(True)
        page.layout_combo.setCurrentIndex(max(0, page.layout_combo.findData(setup.layout.preset)))
        page.layout_combo.blockSignals(blocked)
        blocked = page.pause_extras_box.blockSignals(True)
        page.pause_extras_box.setChecked(setup.extra_paused)
        page.pause_extras_box.blockSignals(blocked)
        self._show_camera_tiles()

    def _capture_settings(self):
        settings = self._settings_snapshot()
        if self.selected_source_type == 'rtsp' and self.cameras.setup.cameras:
            settings.update(self._applied_video)
        return settings

    def _apply_video_options(self):
        from robot.privacy import mask
        session = self.cameras
        if session.profile != self.ip_profile:
            self.video_result.setText('Відключіть відео попереднього профілю перед застосуванням.')
            return
        if not self._capture_backend_ready():
            return
        options = {key: self.settings_values.get(key, '') for key in VIDEO_OPTIONS}
        previous = self._applied_video
        transport = self.video_transport.currentData()
        before = {c.name: c for c in session.setup.cameras}
        try:
            session.save_stream_options(options)
            if not session.set_transports(transport):
                raise ValueError('камери профілю змінилися, виберіть профіль ще раз')
        except (OSError, ValueError) as error:
            self.video_result.setText(mask('Не збережено: {}'.format(error)))
            self.journal.add(JOURNAL_WARNING, 'відео', self.video_result.text())
            return
        self._applied_video = options
        for key in (*VIDEO_OPTIONS, 'rtsp_transport'):               # a file waited with other values: the last action wins
            if not self._in_detector_tab(key):
                self.waiting.drop(key)
        self._show_waiting()
        if not session.setup.cameras and transport != self._pair_in_use()[1]:       # the session's own camera
            self._camera_menu_transport(self._detector_camera().name, transport)
        self.settings_values['rtsp_transport'] = transport           # a new camera of the list starts with it
        self.settings_store.setValue('rtsp_transport', transport)
        self.ip_page.camera_editor.new_transport = transport
        for camera in session.setup.cameras:
            self.ip_page.camera_editor.set_transport(camera.name, camera.transport)
        settings = self._capture_settings()
        reopened = []
        failed = []
        for camera in session.setup.cameras:
            extra = session.extras.get(camera.name)
            if camera == session.setup.detector():
                worker = self.worker
            elif extra is not None:
                worker = extra.worker
            else:
                continue                      # paused: next start reads the same profile options
            if worker is None or not worker.isRunning():
                continue
            if extra is not None:
                worker.update_settings(settings)
            else:
                self._push_worker_settings()
            if camera.transport != before[camera.name].transport:        # one reopen, with the new values
                worker.switch_transport(camera.transport)
                reopened.append(camera.name)
                continue
            if camera_options(camera, previous) == camera_options(camera, options):
                continue
            if camera.transport == 'srt' and previous['srt_latency_ms'] != options['srt_latency_ms']:
                url, _transport = session.source(camera)
                if not url:
                    failed.append(camera.name)
                    continue
            self._camera_menu_reconnect(camera.name)
            reopened.append(camera.name)
        values = ', '.join('{} — {}'.format(PARAM_SPECS[k].label,
                          ('так' if v else 'ні') if isinstance(v, bool) else v) for k, v in options.items()
                           if k in PARAM_SPECS and k not in video_pairs.PAIR_KEYS)
        pair = self._pair_shown()
        self._show_pair(pair)
        values += '; ' + video_pairs.summary(options, pair[0], pair[1], lambda key: PARAM_SPECS[key].label)
        names = ', '.join(c.name for c in session.setup.cameras) or 'камер поки немає'
        text = 'Застосовано до HD і SD ({}) · {}. Перепідключення: {}.'.format(
            names, values, ', '.join(reopened) or 'не потрібне')
        if failed:
            text += ' Не вдалося запустити SRT-шлюз для камер: {}.'.format(', '.join(failed))
        self.video_result.setText(mask(text))
        self.journal.operator(SOURCE_SCREEN, text)

    def _form_camera(self):
        """A session-only command-line camera."""
        return Camera('камера', hd_url=self.rtsp_url.text().strip(), sd_url=self.rtsp_sub_url.text().strip(),
                      transport=self.rtsp_transport.currentData() or 'tcp',
                      shown=self._form_stream)

    def _detector_camera(self):
        return self.cameras.setup.detector() or self._form_camera()

    def _show_camera_tiles(self):
        setup = self.cameras.setup
        detector = self._detector_camera()
        tiles = [(detector.name, self.canvas)]          # S13 U1: only the picture; its panel is the classic window's
        tiles += [(name, extra.canvas) for name, extra in self.cameras.extras.items()]
        main = setup.main().name if setup.main() is not None else detector.name
        view = self.ip_page.cameras_view
        # S13 A5: the HUD is a child of the main camera's canvas; an extra camera's canvas goes with its tile and
        # took the HUD along: from then on every entry into this window failed («Почати» did nothing)
        self.robot_ui.hud.attach(None)
        view.set_cameras(tiles, main)
        view.set_layout(setup.layout)
        for name, tile in view.tiles.items():
            camera = setup.get(name) or detector
            tile.set_info(stream=camera.url_role, main=name == main, detector=name == detector.name)
        self.robot_ui.attach_hud()
        self._fill_detector_cameras()             # S10 U8: Детектор → «Камера для детекції»

    def _connect_cameras(self):
        """«Підключити відео»: the detector camera (and the extra cameras unless paused)."""
        if not self.ip_video_connected():
            editor = self.ip_page.camera_editor
            if self.cameras.profile != self.ip_profile or self.cameras.stale():
                if self.cameras.profile == self.ip_profile and editor.dirty():
                    self.journal.add(JOURNAL_WARNING, 'камери', 'незбережені зміни у списку камер відкинуто: камери '
                                                                'профілю тим часом змінилися')
                self._load_cameras(self.ip_profile)              # chosen or edited while the video ran
            elif editor.isEnabled() and editor.dirty() and not editor.save():
                # S13 A4: edits of the list that were not saved yet are saved now
                self.journal.add(JOURNAL_WARNING, 'камери', 'список камер {} Підключаю збережений список.'.format(
                    editor.error_label.text()[:1].lower() + editor.error_label.text()[1:] + '.'))
        setup = self.cameras.setup
        if not setup.cameras:
            self._start_rtsp(stream=self._form_stream)
            return
        camera = setup.detector()
        if not camera.url:
            QMessageBox.warning(self, 'Немає URL камери',
                                'У камери «{}» немає {} URL. Задайте його в Робот → Профіль.'
                                .format(camera.name, camera.url_role.upper()))
            return
        url, transport = self.cameras.source(camera)
        if url is None:
            return
        if not self._capture_backend_ready(self._applied_video['capture_backend']):
            return
        if self._ensure_stopped():
            self._start_worker('rtsp', url, '', None, transport, weak_link=camera.url_role == 'sd',
                               both_streams=camera.has_both())
            self.cameras.connect_extras()
            self._show_camera_tiles()

    def _disconnect_cameras(self):
        self.cameras.stop_all()                # extra cameras and every SRT gateway
        self._stop_source()
        if self.cameras.profile != self.ip_profile:
            self._load_cameras(self.ip_profile)                  # a profile chosen while the video ran

    def _camera_menu_stream(self, name):
        detector = self._detector_camera()
        if not self.cameras.setup.cameras:                       # the typed camera: this session only
            camera = self._form_camera()
            if not camera.has_both():
                self.journal.add(JOURNAL_WARNING, 'камери', 'у камери один потік: задайте і HD, і SD URL')
                return
            camera = camera.switched()
            self._form_stream = camera.url_role
            self._setting_changed('weak_link_mode', camera.url_role == 'sd')    # kept for the next session
            url = camera.url
        else:
            camera = self.cameras.toggle(name)
            if camera is None:
                self.journal.add(JOURNAL_WARNING, 'камери', 'у камери {} один потік: задайте і HD, і SD URL'
                                 .format(name))
                return
            url, _transport = self.cameras.source(camera) if name == detector.name else (None, None)
        if name == detector.name and self.worker is not None and self.worker.isRunning() and url:
            self._show_stream_label = True
            self.worker.switch_stream(url, camera.url_role)
        self._show_camera_tiles()

    def _camera_transport(self, name):
        camera = self.cameras.setup.get(name) or self._form_camera()
        return None if is_srt_url(camera.url) else camera.transport

    def _camera_menu_transport(self, name, transport):
        if self.cameras.setup.cameras:
            if not self.cameras.set_transport(name, transport):
                return
            self.ip_page.camera_editor.set_transport(name, transport)
            self._show_pair(self._pair_shown())              # names the cameras with another transport
        else:
            self.rtsp_transport.setCurrentIndex(self.rtsp_transport.findData(transport))
        if name == self._detector_camera().name and self.worker is not None and self.worker.isRunning():
            self.worker.switch_transport(transport)

    def _camera_menu_main(self, name, *, from_catalog=False):
        if self.cameras.setup.get(name) is not None:           # the detector stays on its camera
            self.cameras.make_main(name)
            self._show_camera_tiles()
            if not from_catalog:
                self.journal.operator(SOURCE_SCREEN, 'основна камера: {}'.format(name))

    def _camera_menu_reconnect(self, name):
        if name == self._detector_camera().name:
            if self.worker is not None and self.worker.isRunning():
                self.worker.switch_stream(self.worker.source, getattr(self.worker, 'stream', 'hd'))
        elif name in self.cameras.extras:
            self.cameras.extras[name].reconnect()
        self.journal.operator(SOURCE_SCREEN, 'перепідключити камеру {}'.format(name))

    def _check_options(self):
        """The applied values of Налаштування → Відео: the checks use them, not what is only typed there."""
        return {**self.settings_values, **self._applied_video}

    def _video_check_source(self):
        """S14 C3: what «Перевірка відео» works on: the open profile's cameras and the applied video settings."""
        cameras = self.cameras.setup.cameras or tuple(c for c in (self._form_camera(),) if c.url)
        return VideoCheckSource(cameras=tuple(cameras), options=self._check_options(), transport=self._pair_in_use()[1],
                                shown=self.ip_video_connected(), full_url=self.cameras.secrets.full_url)

    def _camera_menu_check(self, name):
        """«Перевірити потік…»: tools.video_link_check on this camera, its lines into the journal."""
        camera = self.cameras.setup.get(name) or self._form_camera()
        video = self._check_options()                       # S14 C3: as in Налаштування → Відео
        backend = video.get('capture_backend') or 'pyav'
        options = ['--backend', backend] + setting_words(video, backend, camera.transport)
        if camera.transport == 'srt' and self.cameras.profile and self.cameras.setup.get(name):
            target = '{}/{}'.format(self.cameras.profile, name)
        else:
            target = self.cameras.secrets.full_url(camera.url)
            if camera.transport in ('tcp', 'udp'):
                options += ['--transport', camera.transport]
        if not target:
            return
        process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.setWorkingDirectory(str(Path(__file__).resolve().parent))
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert('PYTHONIOENCODING', 'utf-8')      # the child's Ukrainian lines, not the ANSI page
        target, secret = by_env(target, CHECK_URL_VARIABLE)     # the password never on the command line
        for key, value in secret.items():
            environment.insert(key, value)
        process.setProcessEnvironment(environment)
        pending = bytearray()
        source = 'перевірка {}'.format(name)

        def lines(final=False):
            pending.extend(bytes(process.readAll()))
            *complete, rest = bytes(pending).split(b'\n')
            if final:
                complete.append(rest)
                rest = b''
            pending[:] = rest
            for line in complete:
                text = line.decode('utf-8', 'replace').strip()
                if text:
                    self.journal.add(JOURNAL_INFO, source, text)

        def failed(error):
            self.journal.add(JOURNAL_WARNING, source, 'перевірку не запущено: {}'.format(process.errorString()))
            process.deleteLater()

        process.readyRead.connect(lines)
        process.errorOccurred.connect(failed)
        process.finished.connect(lambda *_a: (lines(True), process.deleteLater()))
        self.journal.operator(SOURCE_SCREEN, 'перевірити потік камери {}'.format(name))
        process.start(sys.executable, ['-m', 'tools.video_link_check', target, *options])

    def _camera_layout_chosen(self, _index=None):
        preset, area = self.ip_page.layout_combo.currentData(), self.ip_page.cameras_view
        # S13 U3: «власна» starts from what is on the screen now
        layout = area.on_screen() if preset == 'custom' else Layout(preset, self.cameras.setup.layout.rects)
        self.cameras.set_layout(layout, save=False)
        area.set_layout(layout)

    def _camera_layout_save(self):
        """The button or C: what is on the screen becomes «власна», the layout of this profile. Cameras in windows of
        their own stay that layout: their places are saved as they are moved."""
        area = self.ip_page.cameras_view
        if not area.tiles:
            return
        layout = area.arrangement()
        saved = self.cameras.set_layout(layout)
        if not self.driving.active:
            area.set_layout(layout)
        combo = self.ip_page.layout_combo
        blocked = combo.blockSignals(True)
        combo.setCurrentIndex(combo.findData(layout.preset))
        combo.blockSignals(blocked)
        area.show_message('Розкладку збережено · {}'.format(self.cameras.where()) if saved
                          else 'Розкладку НЕ збережено: причина у «Журналі»')
        if saved:
            self.journal.operator(SOURCE_SCREEN, 'розкладку камер збережено ({})'.format(self.cameras.where()))

    def _camera_window_places(self):
        try:
            places = json.loads(self.settings_store.value(CAMERA_WINDOWS_KEY + (self.cameras.profile or '-'), '') or '{}')
            return {str(name): tuple(int(v) for v in rect) for name, rect in places.items() if len(rect) == 4}
        except (AttributeError, TypeError, ValueError) as error:
            LOG.warning('places of the camera windows not read: %s', error)
            return {}

    def _camera_window_placed(self, _name, _rect):
        self.settings_store.setValue(CAMERA_WINDOWS_KEY + (self.cameras.profile or '-'),
                                     json.dumps(self.ip_page.cameras_view.window_places))

    def _camera_layout_reset(self):
        self.cameras.set_layout(Layout())
        self.ip_page.layout_combo.setCurrentIndex(self.ip_page.layout_combo.findData(Layout().preset))
        self.ip_page.cameras_view.set_layout(Layout())

    def _camera_pause_extras(self, paused):
        self.cameras.set_paused(bool(paused))
        self._show_camera_tiles()

    def _camera_list_saved(self, cameras):
        try:
            saved = self.cameras.set_cameras(cameras)
        except ValueError as error:
            self.ip_page.camera_editor.error_label.setText('Не збережено: {}'.format(error))
            return
        if self.cameras.stale() and not self.ip_video_connected():
            # the stored list is newer: it is never overwritten, but shown, so that the edit can be repeated
            self._load_cameras(self.cameras.profile)
            self.ip_page.camera_editor.error_label.setText(
                'Не збережено: камери профілю тим часом змінилися. Показано збережений список, повторіть зміну.')
            return
        if not saved:                            # the video runs: the typed list stays on screen and stays unsaved
            self.ip_page.camera_editor.error_label.setText(
                'Не збережено: камери профілю тим часом змінилися. Відключіть відео: з’явиться збережений список, '
                'тоді повторіть зміну.')
            self._show_camera_tiles()
            return
        self.ip_page.camera_editor.set_cameras(self.cameras.setup.cameras, 'Камери · {}'.format(self.cameras.where()),
                                               owner=self.ip_page.camera_editor.owner)
        self._show_camera_tiles()
        self._show_pair(self._pair_shown())          # an srt:// camera more or less: its row (S13 U6)

    def _capture_backend_ready(self, backend=None):
        if (backend or self.capture_backend.currentData()) == 'gstreamer':
            status = getattr(self, '_gstreamer_status', None)
            if status is None or not status.available:
                QMessageBox.warning(
                    self, 'GStreamer недоступний',
                    status.message if status is not None else 'Перевірка GStreamer ще триває.',
                )
                return False
        return True

    def _enter_classic_mode(self):
        self.driving.leave()
        self.canvas.setMinimumSize(520, 360)
        self.canvas._empty_label.setText(S.EMPTY_CANVAS)
        self._panels.restore_all()
        for tile in self.ip_page.cameras_view.tiles.values():      # no tile listens to the canvas' mouse any more; the
            if tile.canvas is self.canvas:                         # others stay: the robot HUD may live on one of them
                tile.release_canvas()
        self.canvas.unsetCursor()
        if self.canvas.parentWidget() is not self._video_box:       # it was the picture of a camera tile (S13 U1)
            self._video_box.layout().insertWidget(2, self.canvas, 1)
            self.canvas.show()
        self.stop_source_button.show()
        self.connect_rtsp_button.show()
        self._unregister_global_hotkey()
        self.page_stack.setCurrentWidget(self.configuration_page)

    def _show_session_profile(self, profile):
        self.ip_page.top_bar.profile_label.setText(profile or 'без робота')
        self.robot_pages.profile_page.set_profiles(self._profile_names, profile)

    def ip_video_connected(self):
        return self.cameras.connected or (self.worker is not None and self.worker.isRunning())

    def _ip_profile_chosen(self, profile, renamed=False):
        if self.robot_ui.controller.client is not None:
            # never another robot under a running control session: «Відключити робота» first
            self._show_session_profile(self.ip_profile)
            if profile != self.ip_profile:
                self.journal.add(JOURNAL_WARNING, 'робот', 'інший профіль — після «Відключити робота»')
            elif not self.ip_video_connected() and self.cameras.stale():
                self._load_cameras(profile)              # the same robot, its cameras were edited
            return
        if profile != self.ip_profile and not renamed:
            gone = self.ip_profile not in self._profile_names and bool(self.ip_profile)
            if gone:
                self.waiting.drop(CAMERA)                # its profile was deleted, there is no way back to it
                self._show_waiting()
            if not self._waiting_resolved(cancel=not gone):
                self._show_session_profile(self.ip_profile)
                return
        self.ip_profile = profile
        self._remember_start_choice('rtsp', profile)
        self._show_session_profile(profile)
        self.robot_ui.update_buttons()
        self.robot_pages.set_profile(profile)
        if not self.ip_video_connected():
            self._load_cameras(profile)
        else:
            self.ip_page.camera_editor.setEnabled(profile == self.cameras.profile and not self.cameras.cli_only)
            self.journal.add(JOURNAL_WARNING, 'камери', 'камери іншого профілю — після «Відключити відео»')
        self.journal.operator(SOURCE_SCREEN, 'профіль: {}'.format(profile or S.NO_ROBOT))

    def _manage_profiles(self):
        self.ip_page.show_robot_step('profile')

    def _register_global_hotkey(self):
        if self.global_hotkey.registered or not self._global_hotkey_enabled:
            return
        if not self.global_hotkey.register(int(self.winId())):
            self.journal.add(JOURNAL_WARNING, 'програма', self.global_hotkey.error)

    def _unregister_global_hotkey(self):
        self.global_hotkey.unregister()

    def _update_top_bar(self):
        """Video, detection and alarm indicators (2 Hz); the robot ones come with the robot (U4)."""
        page = getattr(self, 'ip_page', None)
        if page is None or not page.isVisible():
            return
        bar = page.top_bar
        self.cameras.poll()                    # SRT gateways that stopped: into the journal
        worker = self.worker
        running = worker is not None and worker.isRunning() and self.worker_source_type == 'rtsp'
        if not running:
            set_chip(bar.video_chip, '● Відео: немає', CHIP_OFF)
        else:
            metrics = worker.take_metrics()
            stale = (time.perf_counter() - getattr(self, '_last_new_frame_at', 0.0)
                     > float(self.settings_values.get('rtsp_stall_timeout_ms', 2000)) / 1000.0)
            lag = float(metrics.get('stream_lag_ms', 0.0) or 0.0)
            set_chip(bar.video_chip, '● Відео: {}/1 · {:.0f} мс'.format(0 if stale else 1, lag),
                     CHIP_BAD if stale else CHIP_OK)
        self._show_decoder_delay(worker if running else None)
        # the detection button follows the detector's own state; the status chip also shows link states
        chip_text = {S.DETECTION_ACTIVE: S.CHIP_DETECTING, S.WARMING_UP: S.CHIP_WARMING_UP}.get(
            self.start_detection_button.text(), '') if running else ''
        if chip_text == S.CHIP_DETECTING:
            set_chip(bar.detection_chip, 'Детекція: увімк', CHIP_OK)
        elif chip_text == S.CHIP_WARMING_UP:
            set_chip(bar.detection_chip, 'Детекція: прогрів', CHIP_WARN)
        else:
            set_chip(bar.detection_chip, 'Детекція: вимк', CHIP_OFF)
        if self.alert_banner.property('alert'):
            ids = self.alert_banner.text().rpartition('·')[2].strip()
            set_chip(bar.alarm_chip, 'Тривога: {}'.format(ids), CHIP_BAD)
        elif self._alarm_active:
            set_chip(bar.alarm_chip, 'Тривога: не підтверджено', CHIP_WARN)
        else:
            set_chip(bar.alarm_chip, 'Тривога: немає', CHIP_OFF)

    def _show_decoder_delay(self, worker):
        """The measured delay of the GStreamer decoder next to its choice; a slow one is a warning there and one
        journal line, never a silent switch (S13 A7)."""
        delay = worker.decoder_delay() if worker is not None and worker.isRunning() else None
        if not isinstance(delay, tuple):
            self.gst_decoder_note.clear()
            self.gst_decoder_note.hide()
            return
        name, ms, frames = delay
        hardware = not name.startswith('avdec')
        slow = frames > DECODER_MAX_HELD_FRAMES or (hardware and ms > HARDWARE_DECODER_SLOW_MS)
        if slow:
            text = '⚠ {}: цей декодер додає ≈ {:.0f} мс (тримає ≈ {:.0f} кадр.)'.format(name, ms, frames)
            if hardware:
                text += '. Програмний декодер зазвичай швидший.'
            if name not in self._slow_decoders:
                self._slow_decoders.add(name)
                self.journal.add(JOURNAL_WARNING, 'відео', 'GStreamer, декодер ' + text[2:])
        else:
            text = 'Зараз працює {}: затримка декодера {:.0f} мс.'.format(name, ms)
        if self.gst_decoder_note.text() != text:
            self.gst_decoder_note.setText(text)
            self.gst_decoder_note.setStyleSheet('color: #ffb347;' if slow else '')
        self.gst_decoder_note.setVisible(self._pair_shown()[0] == 'gstreamer')

    def _update_source_controls(self):
        source_labels = S.CARD_SOURCE
        source_type = self.selected_source_type
        self.camera_controls.setVisible(source_type == 'camera')
        self.video_controls.setVisible(source_type == 'video')
        self.rtsp_controls.setVisible(source_type == 'rtsp')
        self.output_card.setVisible(source_type == 'video')
        self._update_algorithm_controls()
        self.source_card_heading.setText(source_labels.get(source_type, S.CARD_INPUT_SOURCE))
        self.algorithm_summary.setText(
            S.ALGORITHM_SUMMARY.format(self.algorithm_combo.currentText())
        )

    def _update_algorithm_controls(self):
        algorithm = self.waiting.shown(ALGORITHM)
        is_mog2 = algorithm == 'mog2'
        is_gsoc = algorithm == 'gsoc'
        is_subsense = algorithm == 'subsense'
        is_ocsort = (self.waiting.shown('tracker_type') or 'simple') == 'ocsort'
        is_simple = not is_ocsort

        # Registry subsections follow the selected algorithm.
        for sections in getattr(self, '_param_algorithm_sections', {}).values():
            for subsection, widget in sections.items():
                if subsection == 'MOG2':
                    visible = is_mog2
                elif subsection == 'GSOC':
                    visible = is_gsoc
                elif subsection == 'SuBSENSE':
                    visible = is_subsense
                elif subsection == 'Simple':
                    visible = is_simple
                elif subsection == 'OC-SORT':
                    visible = is_ocsort
                else:
                    visible = True
                widget.setVisible(visible and not widget.property('levelEmpty'))   # S10 U8: no basic rows
        self._update_presets()

    def _update_presets(self):
        """S13 U8: only the chosen algorithm's presets; none (MOG2): no row."""
        combo = getattr(self, 'preset_combo', None)
        if combo is None:
            return
        chosen = combo.currentData()
        blocked = combo.blockSignals(True)
        combo.clear()
        for name, title in OPTIMAL_PRESETS:
            if name.rsplit('_', 1)[0] == self.waiting.shown(ALGORITHM):
                combo.addItem(title, name)
        combo.setCurrentIndex(max(0, combo.findData(chosen)))
        combo.blockSignals(blocked)
        combo.parentWidget().setVisible(combo.count() > 0)
        self.reset_optimal_button.setVisible(combo.count() > 0)

    def _show_selection_page(self):
        if self._ensure_stopped() and self._waiting_resolved(running=False):
            self.driving.leave()               # S13 U4
            self.robot_ui.disconnect()         # S10 U4: neutral x3, no disarm (the robot's own timeout stops it)
            self.robot_pages.stop_tools()      # S10 U5: a stand test or a probe of the Робот tab: Ctrl+C
            self.cameras.stop_all()            # S10 U3: extra cameras, SRT gateways, camera windows
            self.ip_page.cameras_view.close_windows()
            self._unregister_global_hotkey()
            self.roi_shortcut.setEnabled(True)
            self.roi_hint.setText(ROI_HINT_CLASSIC)
            self._fill_start_choices()
            self.page_stack.setCurrentWidget(self.selection_page)
            self._apply_param_level()          # the classic window shows every parameter row

    def _metric_caption(self, text, tooltip, width):
        label = QLabel(text)
        label.setObjectName('mutedLabel')
        label.setToolTip(tooltip)
        label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        text_width = QFontMetrics(label.font()).horizontalAdvance(text) + 4
        label.setFixedWidth(max(width, text_width))
        self._metric_caption_labels.append(label)
        return label

    def _metric_value(self, text, object_name, tooltip, samples):
        label = QLabel(text)
        label.setObjectName(object_name)
        label.setToolTip(tooltip)
        font = QFont(QFontDatabase.systemFont(QFontDatabase.FixedFont).family())
        font.setPixelSize(11)
        label.setFont(font)
        # The global stylesheet sets Segoe UI on every QWidget. Pin both the
        # family and the size so the measured width matches what is rendered.
        label.setStyleSheet(
            'font-family: "{}"; font-size: 11px;'.format(font.family())
        )
        metrics = QFontMetrics(font)
        width = max(metrics.horizontalAdvance(sample) for sample in samples) + 12
        label.setFixedWidth(width)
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
        self._panels = PanelMover()          # S10 U2: panels shared by the classic and the IP-camera window
        self.page_stack = QStackedWidget()
        self.selection_page = self._build_selection_page()
        self.selection_page.setObjectName('page:selection')
        central = QWidget()
        central.setObjectName('page:configuration')
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(16)

        header = QHBoxLayout()
        brand = QVBoxLayout()
        title = QLabel(S.BRAND)
        title.setObjectName('brandTitle')
        subtitle = QLabel(S.BRAND_SUBTITLE)
        subtitle.setObjectName('brandSubtitle')
        brand.addWidget(title)
        brand.addWidget(subtitle)
        header.addLayout(brand)
        self.change_setup_button = QPushButton(S.CHANGE_SETUP)
        self.change_setup_button.clicked.connect(self._show_selection_page)
        header.addWidget(self.change_setup_button)
        header.addStretch(1)
        self.status_chip = QLabel(S.CHIP_READY)
        self.status_chip.setObjectName('statusChip')
        status_box = QWidget()
        status_layout = QHBoxLayout(status_box)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.addWidget(self.status_chip)
        self.processing_size_label = self._metric_value(
            S.PROCESSING_SIZE_NONE,
            'processingSizeLabel',
            'Розмір кадру, який зараз обробляє детектор (після обмеження «Розмір обробки»).',
            (
                S.PROCESSING_SIZE_NONE,
                S.PROCESSING_SIZE.format(320, 180),
                S.PROCESSING_SIZE.format(640, 360),
                S.PROCESSING_SIZE.format(1920, 1080),
            ),
        )
        status_layout.addWidget(self.processing_size_label)
        header.addWidget(self._panels.slot('status', status_box))

        self._metric_caption_labels = []
        metrics = QGridLayout()
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setHorizontalSpacing(8)
        metrics.setVerticalSpacing(2)

        self.fps_chip = self._metric_value(
            S.FPS_NONE,
            'fpsChip',
            'Кадрів за секунду, прочитаних із джерела.',
            (S.FPS_NONE, S.FPS.format(0), S.FPS.format(999.9)),
        )
        self.display_fps_chip = self._metric_value(
            S.FPS_NONE,
            'metricLabel',
            'Кадрів за секунду, показаних на екрані.',
            (S.FPS_NONE, S.FPS.format(0), S.FPS.format(999.9)),
        )
        self.processing_fps_label = self._metric_value(
            S.FPS_NONE,
            'metricLabel',
            'Кадрів за секунду, оброблених детектором.',
            (S.FPS_NONE, S.FPS.format(999.9), S.FPS_STRIDE.format(4, 29.9)),
        )
        self.display_latency_label = self._metric_value(
            S.MS_NONE,
            'mutedLabel',
            'Час від захоплення кадру камерою до його показу на екрані.',
            (S.MS_NONE, S.MS.format(99999)),
        )
        self.latency_label = self._metric_value(
            S.MS_NONE,
            'metricLabel',
            'Час від захоплення кадру камерою до сповіщення про тривогу.',
            (S.MS_NONE, S.MS.format(99999)),
        )
        self.dropped_frames_label = self._metric_value(
            '--',
            'metricLabel',
            'Кадри показу, пропущені, щоб екран не відставав.',
            ('--', '>9999'),
        )
        self.corrupted_frames_label = self._metric_value(
            '--',
            'metricLabel',
            'Кадри, пропущені фільтром битих кадрів (не дійшли до моделі фону).',
            ('--', '9999', '999k', '999M'),
        )
        self.stage_timing_label = self._metric_value(
            '—',
            'mutedLabel',
            'Середній час кожного етапу детектора, мс.',
            (
                '—',
                'track=999.99, blur=999.99, morph=999.99 +99',
            ),
        )
        self.box_gaps_label = self._metric_value(
            '0',
            'boxGapsLabel',
            box_gap_totals(None),
            ('0', S.BOX_GAPS.format(9999, 9999)),
        )
        self.shadows_label = self._metric_value(
            '0', 'shadowsLabel', shadow_totals_text(None), ('0', _compact_count(9_999_999)))
        self.min_move_label = self._metric_value(
            S.BODY_SPEED_NONE,
            'motionMinSpeedLabel',
            'Лише для перегляду: найповільніший рух центру, який ще підтверджує рухомий об’єкт, '
            'у довжинах тіла за секунду при частоті кадрів джерела.',
            (S.BODY_SPEED_NONE, S.BODY_SPEED.format(0.999)),
        )

        metric_pairs = (
            (S.METRIC_CAPTURE, self.fps_chip, 'Частота кадрів джерела.'),
            (S.METRIC_DISPLAY, self.display_fps_chip, 'Частота кадрів показу.'),
            (S.METRIC_THROUGHPUT, self.processing_fps_label, 'Частота кадрів обробки.'),
            (S.METRIC_DISPLAY_LAG, self.display_latency_label, 'Затримка від захоплення до показу.'),
            (S.METRIC_ALERT_LAG, self.latency_label, 'Затримка від захоплення до тривоги.'),
            (S.METRIC_DROPS, self.dropped_frames_label, 'Пропущені кадри показу.'),
            (S.METRIC_CORRUPTED, self.corrupted_frames_label, 'Пропущені биті кадри.'),
            (S.METRIC_STAGES, self.stage_timing_label, 'Час етапів детектора.'),
            (S.METRIC_BOX_GAPS, self.box_gaps_label, 'Скільки разів бокс об’єкта зникав і повертався. Причини — у '
                                                     'підказці над числом.'),
            (S.METRIC_SHADOWS, self.shadows_label, 'Скільки плям виявилися тінню чи сонцем. Подробиці — у підказці над '
                                                   'числом.'),
            (S.METRIC_MIN_MOVE, self.min_move_label, 'Найповільніший рух, який ще підтверджується.'),
        )
        for column, (caption, value, tooltip) in enumerate(metric_pairs):
            caption_label = self._metric_caption(
                caption, tooltip, value.maximumWidth()
            )
            value.setFixedWidth(caption_label.width())
            metrics.addWidget(caption_label, 0, column)
            metrics.addWidget(value, 1, column)
        root.addLayout(header)

        metrics_box = QWidget()
        metrics_row = QHBoxLayout(metrics_box)
        metrics_row.setContentsMargins(0, 0, 0, 0)
        metrics_row.addStretch(1)
        metrics_row.addLayout(metrics)
        metrics_row.addStretch(1)
        root.addWidget(self._panels.slot('metrics', metrics_box))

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

        source_card, source_layout = self._make_card(S.CARD_INPUT_SOURCE)
        self.source_card_heading = source_layout.itemAt(0).widget()
        sidebar_layout.addWidget(self._panels.slot('setup', self._detector_setup))

        self.camera_controls = QWidget()
        self.camera_controls.setObjectName('sourceControls:camera')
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
            'Номер пристрою веб-камери. Зазвичай 0 — перша підключена камера.\n'
            'Діапазон: 0-32'
        )
        camera_index_label = QLabel(S.CAMERA_INDEX)
        camera_index_label.setToolTip(self.camera_index.toolTip())
        camera_row.addWidget(camera_index_label)
        camera_row.addWidget(self.camera_index)
        camera_controls_layout.addWidget(camera_row_widget)
        self._register_copyable_row(
            camera_row_widget,
            camera_index_label,
            lambda field=self.camera_index: field.value(),
        )
        self.connect_camera_button = QPushButton(S.CONNECT_WEBCAM)
        self.connect_camera_button.setObjectName('primaryButton')
        self.connect_camera_button.setToolTip(
            'Відкрити вибрану веб-камеру. Детекція лишається вимкненою, доки ви її не ввімкнете.'
        )
        self.connect_camera_button.clicked.connect(
            lambda: self._start_camera(self.camera_index.value())
        )
        camera_controls_layout.addWidget(self.connect_camera_button)

        self.video_controls = QWidget()
        self.video_controls.setObjectName('sourceControls:video')
        video_controls_layout = QVBoxLayout(self.video_controls)
        video_controls_layout.setContentsMargins(0, 0, 0, 0)
        self.open_video_button = QPushButton(S.OPEN_VIDEO)
        self.open_video_button.setToolTip(
            'Виберіть відеофайл. Обробка починається, щойно файл відкрито.'
        )
        self.open_video_button.clicked.connect(self._choose_video)
        video_controls_layout.addWidget(self.open_video_button)

        self.rtsp_controls = QWidget()
        self.rtsp_controls.setObjectName('sourceControls:rtsp')
        rtsp_controls_layout = QVBoxLayout(self.rtsp_controls)
        rtsp_controls_layout.setContentsMargins(0, 0, 0, 0)
        # CLI session inputs remain available to the launch path, outside the settings form.
        session = QWidget(central)
        session.setObjectName('sessionCameraArguments')
        session.hide()
        self.rtsp_url = QLineEdit(session)
        self.rtsp_url.setObjectName('sourceRtspUrl')
        self.rtsp_url.setPlaceholderText(S.RTSP_URL_PLACEHOLDER)
        self.rtsp_url.setToolTip(
            'Введіть повну адресу RTSP/RTSPS у форматі '
            'rtsp://user:password@host:554/path. Поле визначає потік камери, '
            'до якого підключається програма. Облікові дані не зберігаються.'
        )
        rtsp_hint = QLabel('Спільні параметри HD і SD усіх камер поточного профілю. Адреси, паролі й транспорт '
                           'змінюйте в Налаштування → Відео або правою кнопкою на камері.')
        rtsp_hint.setObjectName('hintLabel')
        rtsp_hint.setWordWrap(True)
        rtsp_controls_layout.addWidget(rtsp_hint)
        # S10 U3: no «слабкий зв'язок» switch any more: HD / SD per camera (right-click on the camera), the
        # extra cameras' pause in Керування; kbit/s on the video below. An old saved switch moves into the cameras.
        self.rtsp_sub_url = QLineEdit(session)
        self.rtsp_sub_url.setObjectName('sourceRtspSubUrl')
        self.rtsp_sub_url.setPlaceholderText(S.RTSP_SUB_URL_PLACEHOLDER)
        self.rtsp_sub_url.setToolTip(
            'SD URL — другий (менший) потік тієї ж камери: менше трафіку, дрібніша картинка. Перемикання HD / SD — '
            'правою кнопкою на камері. Зберігайте адреси у вкладці Робот → Профіль.')
        self.rtsp_transport = QComboBox(session)
        self.rtsp_transport.setObjectName('sourceRtspTransport')
        self.rtsp_transport.addItem('TCP', 'tcp')
        self.rtsp_transport.addItem('UDP', 'udp')
        self.rtsp_transport.setCurrentIndex(
            self.rtsp_transport.findData(
                self.settings_values.get('rtsp_transport', 'tcp')
            )
        )
        self.rtsp_transport.setToolTip(PARAM_SPECS['rtsp_transport'].tooltip)
        self.rtsp_transport.currentIndexChanged.connect(
            lambda _index, field=self.rtsp_transport: self._rtsp_transport_picked(field.currentData())
        )
        backend_spec = PARAM_SPECS['capture_backend']
        self.capture_backend = QComboBox()
        self.capture_backend.setObjectName('sourceCaptureBackend')
        self.capture_backend.addItem('PyAV · NEW', 'pyav')
        self.capture_backend.addItem('FFmpeg', 'ffmpeg')
        self.capture_backend.addItem('GStreamer · NEW', 'gstreamer')
        self.capture_backend.setCurrentIndex(max(0, self.capture_backend.findData(
            self.settings_values.get('capture_backend', backend_spec.default))))
        self._capture_backend_tooltip = backend_spec.tooltip
        if not pyav_available():
            # shown, not hidden: the user sees why; no automatic switch to another backend
            self.capture_backend.model().item(self.capture_backend.findData('pyav')).setEnabled(False)
            self._capture_backend_tooltip += '\n\nPyAV: ' + PYAV_MISSING
        self.capture_backend.setToolTip(backend_spec.tooltip)
        self.capture_backend.currentIndexChanged.connect(
            lambda _index, field=self.capture_backend: self._setting_changed(
                'capture_backend', field.currentData()
            )
        )
        self._set_gstreamer_choice_enabled(False, 'Перевірка GStreamer…')
        step = lambda n, text: self._add_section(rtsp_controls_layout, 'Крок {} · {}'.format(n, text))
        step(1, 'програма прийому відео (бекенд)')
        self._add_source_row(rtsp_controls_layout, 'capture_backend', self.capture_backend)
        step(2, 'транспорт усіх камер профілю')
        self._build_transport_step(rtsp_controls_layout)
        step(3, 'параметри цієї пари')
        timeout_row_widget = QWidget()
        timeout_row_widget.setObjectName('sourceWidget:rtsp_open_timeout_s')
        timeout_row_layout = QHBoxLayout(timeout_row_widget)
        timeout_row_layout.setContentsMargins(0, 0, 0, 0)
        timeout_label = QLabel(S.RTSP_OPEN_TIMEOUT + ' · NEW')
        timeout_label.setObjectName('sourceRtspTimeoutLabel')
        self.rtsp_open_timeout = NoWheelDoubleSpinBox()
        self.rtsp_open_timeout.setObjectName('sourceRtspOpenTimeout')
        timeout_spec = PARAM_SPECS['rtsp_open_timeout_s']
        self.rtsp_open_timeout.setRange(timeout_spec.min, timeout_spec.max)
        self.rtsp_open_timeout.setSingleStep(timeout_spec.step)
        self.rtsp_open_timeout.setKeyboardTracking(False)
        self.rtsp_open_timeout.setValue(
            self.settings_values['rtsp_open_timeout_s']
        )
        timeout_tooltip = timeout_spec.tooltip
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
        stall_spec = PARAM_SPECS['rtsp_stall_timeout_ms']
        stall_row_widget = QWidget()
        stall_row_widget.setObjectName('sourceWidget:rtsp_stall_timeout_ms')
        stall_row_layout = QHBoxLayout(stall_row_widget)
        stall_row_layout.setContentsMargins(0, 0, 0, 0)
        stall_label = QLabel('{} · NEW'.format(stall_spec.label))
        stall_label.setObjectName('sourceRtspStallTimeoutLabel')
        self.rtsp_stall_timeout = NoWheelSpinBox()
        self.rtsp_stall_timeout.setObjectName('sourceRtspStallTimeout')
        self.rtsp_stall_timeout.setRange(int(stall_spec.min), int(stall_spec.max))
        self.rtsp_stall_timeout.setSingleStep(int(stall_spec.step))
        self.rtsp_stall_timeout.setKeyboardTracking(False)
        self.rtsp_stall_timeout.setValue(int(self.settings_values['rtsp_stall_timeout_ms']))
        self.rtsp_stall_timeout.setToolTip(stall_spec.tooltip)
        stall_label.setToolTip(stall_spec.tooltip)
        self.rtsp_stall_timeout.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_stall_timeout_ms', value)
        )
        stall_row_layout.addWidget(stall_label)
        stall_row_layout.addStretch(1)
        stall_row_layout.addWidget(self.rtsp_stall_timeout)
        rtsp_controls_layout.addWidget(stall_row_widget)
        self._register_copyable_row(
            stall_row_widget,
            stall_label,
            lambda field=self.rtsp_stall_timeout: field.value(),
        )
        backoff_spec = PARAM_SPECS['rtsp_reconnect_backoff_max_s']
        self.rtsp_backoff = NoWheelDoubleSpinBox()
        self.rtsp_backoff.setObjectName('sourceRtspBackoff')
        self.rtsp_backoff.setRange(backoff_spec.min, backoff_spec.max)
        self.rtsp_backoff.setSingleStep(backoff_spec.step)
        self.rtsp_backoff.setKeyboardTracking(False)
        self.rtsp_backoff.setValue(float(self.settings_values['rtsp_reconnect_backoff_max_s']))
        self.rtsp_backoff.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_reconnect_backoff_max_s', value))
        self._add_source_row(rtsp_controls_layout, 'rtsp_reconnect_backoff_max_s', self.rtsp_backoff)
        keep_spec = PARAM_SPECS['rtsp_old_session_keep_s']
        self.rtsp_old_session_keep = NoWheelDoubleSpinBox()
        self.rtsp_old_session_keep.setObjectName('sourceRtspOldSessionKeep')
        self.rtsp_old_session_keep.setRange(keep_spec.min, keep_spec.max)
        self.rtsp_old_session_keep.setSingleStep(keep_spec.step)
        self.rtsp_old_session_keep.setKeyboardTracking(False)
        self.rtsp_old_session_keep.setValue(float(self.settings_values['rtsp_old_session_keep_s']))
        self.rtsp_old_session_keep.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_old_session_keep_s', value))
        self._add_source_row(rtsp_controls_layout, 'rtsp_old_session_keep_s', self.rtsp_old_session_keep)
        guard_spec = PARAM_SPECS['rtsp_latency_guard_ms']
        self.rtsp_latency_guard = NoWheelSpinBox()
        self.rtsp_latency_guard.setObjectName('sourceRtspLatencyGuard')
        self.rtsp_latency_guard.setRange(int(guard_spec.min), int(guard_spec.max))
        self.rtsp_latency_guard.setSingleStep(int(guard_spec.step))
        self.rtsp_latency_guard.setKeyboardTracking(False)
        self.rtsp_latency_guard.setValue(int(self.settings_values['rtsp_latency_guard_ms']))
        self.rtsp_latency_guard.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_latency_guard_ms', value))
        self._add_source_row(rtsp_controls_layout, 'rtsp_latency_guard_ms', self.rtsp_latency_guard)
        catchup_spec = PARAM_SPECS['rtsp_catchup_timeout_s']
        self.rtsp_catchup = NoWheelDoubleSpinBox()
        self.rtsp_catchup.setObjectName('sourceRtspCatchup')
        self.rtsp_catchup.setRange(catchup_spec.min, catchup_spec.max)
        self.rtsp_catchup.setSingleStep(catchup_spec.step)
        self.rtsp_catchup.setKeyboardTracking(False)
        self.rtsp_catchup.setValue(float(self.settings_values['rtsp_catchup_timeout_s']))
        self.rtsp_catchup.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_catchup_timeout_s', value))
        self._add_source_row(rtsp_controls_layout, 'rtsp_catchup_timeout_s', self.rtsp_catchup)
        self.rtsp_gap_hold = QCheckBox()
        self.rtsp_gap_hold.setObjectName('sourceRtspGapHold')
        self.rtsp_gap_hold.setChecked(bool(self.settings_values['rtsp_gap_hold']))
        self.rtsp_gap_hold.toggled.connect(lambda value: self._setting_changed('rtsp_gap_hold', bool(value)))
        self._add_source_row(rtsp_controls_layout, 'rtsp_gap_hold', self.rtsp_gap_hold)
        srt_spec = PARAM_SPECS['srt_latency_ms']
        self.srt_latency = NoWheelSpinBox()
        self.srt_latency.setObjectName('sourceSrtLatency')
        self.srt_latency.setRange(int(srt_spec.min), int(srt_spec.max))
        self.srt_latency.setSingleStep(int(srt_spec.step))
        self.srt_latency.setKeyboardTracking(False)
        self.srt_latency.setValue(int(self.settings_values['srt_latency_ms']))
        self.srt_latency.valueChanged.connect(lambda value: self._setting_changed('srt_latency_ms', value))
        self._add_source_row(rtsp_controls_layout, 'srt_latency_ms', self.srt_latency)
        self.rtsp_udp_buffer = NoWheelSpinBox()
        self.rtsp_udp_buffer.setObjectName('sourceRtspUdpBuffer')
        buffer_spec = PARAM_SPECS['rtsp_udp_buffer_kb']
        self.rtsp_udp_buffer.setRange(int(buffer_spec.min), int(buffer_spec.max))
        self.rtsp_udp_buffer.setSingleStep(int(buffer_spec.step))
        self.rtsp_udp_buffer.setKeyboardTracking(False)
        self.rtsp_udp_buffer.setValue(int(self.settings_values['rtsp_udp_buffer_kb']))
        self.rtsp_udp_buffer.valueChanged.connect(
            lambda value: self._setting_changed('rtsp_udp_buffer_kb', value))
        self._add_source_row(rtsp_controls_layout, 'rtsp_udp_buffer_kb', self.rtsp_udp_buffer)
        for key, name in (('rtsp_udp_max_delay_ms', 'rtsp_udp_max_delay'), ('rtsp_udp_reorder_queue',
                                                                          'rtsp_udp_reorder_queue')):
            spec = PARAM_SPECS[key]
            field = NoWheelSpinBox()
            field.setObjectName('source' + ''.join(part.title() for part in name.split('_')))
            field.setRange(int(spec.min), int(spec.max))
            field.setSingleStep(int(spec.step))
            field.setKeyboardTracking(False)
            field.setValue(int(spec.default))
            field.valueChanged.connect(lambda value, key=key: self._setting_changed(key, value))
            setattr(self, name, field)
            self._add_source_row(rtsp_controls_layout, key, field)
        self.gst_latency = NoWheelSpinBox()
        self.gst_latency.setObjectName('sourceGstLatency')
        latency_spec = PARAM_SPECS['gst_latency_ms']
        self.gst_latency.setRange(int(latency_spec.min), int(latency_spec.max))
        self.gst_latency.setSingleStep(int(latency_spec.step))
        self.gst_latency.setKeyboardTracking(False)
        self.gst_latency.setValue(int(self.settings_values['gst_latency_ms']))
        self.gst_latency.valueChanged.connect(
            lambda value: self._setting_changed('gst_latency_ms', value))
        self._add_source_row(rtsp_controls_layout, 'gst_latency_ms', self.gst_latency)
        self.gst_decoder = QComboBox()
        self.gst_decoder.setObjectName('sourceGstDecoder')
        for text, value in (('авто', 'auto'), ('апаратний', 'hardware'), ('програмний', 'software')):
            self.gst_decoder.addItem(text, value)
        self.gst_decoder.setCurrentIndex(max(0, self.gst_decoder.findData(self.settings_values['gst_decoder'])))
        self.gst_decoder.currentIndexChanged.connect(
            lambda _index, field=self.gst_decoder: self._setting_changed('gst_decoder', field.currentData()))
        self._add_source_row(rtsp_controls_layout, 'gst_decoder', self.gst_decoder)
        self.gst_decoder_note = QLabel('')          # S13 A7: what the decoder in use really costs
        self.gst_decoder_note.setObjectName('hintLabel')
        self.gst_decoder_note.setWordWrap(True)
        self.gst_decoder_note.hide()
        self._slow_decoders = set()                 # decoders already named in the journal
        rtsp_controls_layout.addWidget(self.gst_decoder_note)
        self.gst_drop_on_latency = QCheckBox()
        self.gst_drop_on_latency.setObjectName('sourceGstDropOnLatency')
        self.gst_drop_on_latency.setChecked(bool(self.settings_values['gst_drop_on_latency']))
        self.gst_drop_on_latency.toggled.connect(
            lambda value: self._setting_changed('gst_drop_on_latency', bool(value)))
        self._add_source_row(rtsp_controls_layout, 'gst_drop_on_latency', self.gst_drop_on_latency)
        self.gst_retransmission = QCheckBox()
        self.gst_retransmission.setObjectName('sourceGstRetransmission')
        self.gst_retransmission.setChecked(bool(self.settings_values['gst_retransmission']))
        self.gst_retransmission.toggled.connect(
            lambda value: self._setting_changed('gst_retransmission', bool(value)))
        self._add_source_row(rtsp_controls_layout, 'gst_retransmission', self.gst_retransmission)
        self.connect_rtsp_button = QPushButton(S.CONNECT_RTSP)
        self.connect_rtsp_button.setToolTip(
            'Підключитися до RTSP-потоку. Детекція лишається вимкненою, доки ви її не ввімкнете.'
        )
        self.connect_rtsp_button.clicked.connect(self._start_rtsp)
        rtsp_controls_layout.addWidget(self.connect_rtsp_button)

        source_layout.addWidget(self.camera_controls)
        source_layout.addWidget(self.video_controls)
        source_layout.addWidget(self.rtsp_controls)
        self.source_label = QLabel(S.NO_SOURCE)
        self.source_label.setObjectName('mutedLabel')
        self.source_label.setWordWrap(True)
        source_layout.addWidget(self.source_label)
        # RTSP only: stream lag, reconnects (time to recover in the tooltip)
        self.network_label = QLabel('')
        self.network_label.setObjectName('mutedLabel')
        self.network_label.hide()
        source_layout.addWidget(self.network_label)
        self.algorithm_summary = QLabel()
        self.algorithm_summary.setObjectName('mutedLabel')
        source_layout.addWidget(self.algorithm_summary)
        sidebar_layout.addWidget(source_card)

        copy_selection_hint = QLabel(
            S.COPY_HINT
        )
        copy_selection_hint.setObjectName('hintLabel')
        copy_selection_hint.setWordWrap(True)
        sidebar_layout.addWidget(copy_selection_hint)

        action_card, action_layout = self._make_card(S.CARD_DETECTION)
        self.detection_state = detection_state.DetectionState()
        self.start_detection_button = QPushButton(S.ENABLE_DETECTION)
        self.start_detection_button.setObjectName('primaryButton')
        self.start_detection_button.clicked.connect(self._start_detection)
        action_layout.addWidget(self.start_detection_button)
        self.stop_detection_button = QPushButton(S.DISABLE_DETECTION)
        self.stop_detection_button.clicked.connect(self._disable_detection)
        action_layout.addWidget(self.stop_detection_button)
        self.pause_button = QPushButton(S.PAUSE_VIDEO)
        self.pause_button.clicked.connect(self._toggle_pause)
        action_layout.addWidget(self.pause_button)
        self.ignore_mask_button = QPushButton(S.TOGGLE_MASKS)
        self.ignore_mask_button.setToolTip(
            'Показати або сховати зони ігнорування на відео. Сховані зони й далі діють на детекцію.'
        )
        self.ignore_mask_button.clicked.connect(self._toggle_show_masks)
        action_layout.addWidget(self.ignore_mask_button)
        self.clear_masks_button = QPushButton(S.CLEAR_MASKS)
        self.clear_masks_button.setToolTip(
            'Одразу прибрати всі зони ігнорування — і намальовані, і застосовані. Детекція перестає '
            'їх враховувати відразу.'
        )
        self.clear_masks_button.clicked.connect(self._clear_ignore_masks)
        action_layout.addWidget(self.clear_masks_button)
        self.apply_roi_button = QPushButton('Ігнорувати вибрані зони')
        self.apply_roi_button.setObjectName('applyRoiButton')
        self.apply_roi_button.setToolTip(
            'Застосувати намальовані зони ігнорування до детекції. Зони діють лише після натискання '
            'цієї кнопки. Підтверджені треки, центр рамки яких лежить у застосованій зоні, не '
            'малюються і не дають тривог.'
        )
        self.apply_roi_button.setEnabled(False)
        self.apply_roi_button.clicked.connect(self._apply_roi_zones)
        action_layout.addWidget(self.apply_roi_button)
        self.roi_status_label = QLabel('ROI: активних зон 0')
        self.roi_status_label.setObjectName('roiStatusLabel')
        action_layout.addWidget(self.roi_status_label)
        self.confirm_change_button = QPushButton(S.CONFIRM_CHANGE)
        self.confirm_change_button.setToolTip(
            'Вимкнути звук тривоги і підтвердити поточну зміну сцени. Наступна підтверджена зміна '
            'знову ввімкне тривогу.'
        )
        self.confirm_change_button.clicked.connect(self._confirm_change)
        action_layout.addWidget(self.confirm_change_button)
        self.stop_source_button = QPushButton(S.STOP_SOURCE)
        self.stop_source_button.setObjectName('dangerButton')
        self.stop_source_button.clicked.connect(self._stop_source)
        action_layout.addWidget(self.stop_source_button)
        sidebar_layout.addWidget(self._panels.slot('detection', action_card))

        self.reset_parameters_button = QPushButton(S.RESET_PARAMETERS)
        self.reset_parameters_button.setToolTip(
            'Повернути типові значення спільних параметрів і параметрів алгоритму. Джерело, URL RTSP, '
            'файл результату і розмір обробки не змінюються.'
        )
        self.reset_parameters_button.clicked.connect(self._reset_parameters)
        parameter_buttons = QWidget()
        parameter_buttons_layout = QVBoxLayout(parameter_buttons)
        parameter_buttons_layout.setContentsMargins(0, 0, 0, 0)
        parameter_buttons_layout.setSpacing(14)
        parameter_buttons_layout.addWidget(self.reset_parameters_button)

        self.save_parameters_button = QPushButton(S.SAVE_PARAMETERS)
        self.save_parameters_button.setToolTip(
            'Зберегти всі поточні параметри у файл JSON, який можна завантажити пізніше.'
        )
        self.save_parameters_button.clicked.connect(self._save_parameters)
        parameter_buttons_layout.addWidget(self.save_parameters_button)

        self.load_parameters_button = QPushButton(S.LOAD_PARAMETERS)
        self.load_parameters_button.setToolTip(
            'Завантажити параметри з файлу JSON, раніше збереженого цією програмою.'
        )
        self.load_parameters_button.clicked.connect(self._load_parameters)
        parameter_buttons_layout.addWidget(self.load_parameters_button)
        sidebar_layout.addWidget(self._panels.slot('parameter_buttons', parameter_buttons))

        self.output_card, output_layout = self._make_card(S.CARD_VIDEO_OUTPUT)
        self.output_card.setObjectName('card:videoOutput')
        output_row_widget = QWidget()
        output_row = QHBoxLayout(output_row_widget)
        output_row.setContentsMargins(0, 0, 0, 0)
        output_label = QLabel(S.OUTPUT_PATH)
        self.output_path = QLineEdit('output.avi')
        self.output_path.setPlaceholderText('output.avi')
        self.output_path.setToolTip(
            'Куди зберегти відео з позначками. Результат зберігається у форматі AVI.'
        )
        output_row.addWidget(output_label)
        output_row.addWidget(self.output_path, 1)
        self.output_browse_button = QPushButton(S.BROWSE)
        self.output_browse_button.setToolTip(
            'Вибрати, куди зберегти файл AVI з позначками.'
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
        fps_row = QHBoxLayout()                        # S10 U8: app --fps (the annotated AVI's frame rate)
        fps_label = QLabel('Частота вихідного відео')
        self.output_fps_spin = NoWheelDoubleSpinBox()
        self.output_fps_spin.setObjectName('outputFps')
        self.output_fps_spin.setRange(0.0, 120.0)
        self.output_fps_spin.setDecimals(1)
        self.output_fps_spin.setSuffix(' к/с')
        self.output_fps_spin.setSpecialValueText('як у джерела')
        fps_tip = ('[NEW] Частота кадрів файлу AVI з позначками (як --fps у консолі). 0 = як у відеофайлу '
                   '(30 к/с, якщо файл її не повідомляє). Більше — відео пройде швидше, менше — повільніше; '
                   'обробка від цього не змінюється. Діапазон 0–120 к/с, 0 (за замовчуванням). Відео у вікні обробляється '
                   'один раз (як --no-loop).')
        self.output_fps_spin.setToolTip(fps_tip)
        fps_label.setToolTip(fps_tip)
        fps_row.addWidget(fps_label)
        fps_row.addStretch(1)
        fps_row.addWidget(self.output_fps_spin)
        output_layout.addLayout(fps_row)
        output_hint = QLabel(
            S.OUTPUT_HINT
        )
        output_hint.setObjectName('hintLabel')
        output_hint.setWordWrap(True)
        output_layout.addWidget(output_hint)
        self.screenshot_card, screenshot_layout = self._make_card(S.CARD_SCREENSHOTS)
        if self.session_dir is None:
            session_text = S.SCREENSHOTS_NUMBERED
        else:
            session_path = self.session_dir.relative_to(Path(__file__).resolve().parent)
            session_text = S.SCREENSHOTS_IN.format(session_path)
        self.session_label = QLabel(session_text)
        self.session_label.setObjectName('hintLabel')
        self.session_label.setWordWrap(True)
        screenshot_layout.addWidget(self.session_label)
        self.screenshot_dropped_label = QLabel('')
        self.screenshot_dropped_label.setObjectName('screenshotDroppedLabel')
        self.screenshot_dropped_label.setWordWrap(True)
        self.screenshot_dropped_label.setStyleSheet('color: #ffb347;')
        self.screenshot_dropped_label.setToolTip(
            'Набори файлів подій, викинуті, бо черга запису ({} подій) була повна: диск не встигав. '
            'Тривоги й банер від цього не залежать.'.format(
                getattr(self.screenshot_writer, 'max_jobs', 32)))
        self.screenshot_dropped_label.hide()
        screenshot_layout.addWidget(self.screenshot_dropped_label)
        sidebar_layout.addWidget(self.output_card)
        sidebar_layout.addWidget(self._panels.slot('screenshots', self.screenshot_card))

        self._build_parameter_panel(sidebar_layout)
        sidebar_layout.addStretch(1)
        sidebar_scroll.setWidget(sidebar)
        body.addWidget(sidebar_scroll)

        video_box = self._video_box = QWidget()
        video_box.setObjectName('videoPanel')
        content = QVBoxLayout(video_box)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(12)
        status_row = QHBoxLayout()
        self.live_status = QLabel(S.WAITING_FOR_INPUT)
        self.live_status.setObjectName('sectionTitle')
        status_row.addWidget(self.live_status)
        status_row.addStretch(1)
        self.region_count = QLabel(regions_text(0))
        self.region_count.setObjectName('metricLabel')
        status_row.addWidget(self.region_count)
        content.addLayout(status_row)

        self.alert_banner = QLabel(S.NO_ACTIVE_ALERTS)
        self.alert_banner.setObjectName('alertBanner')
        content.addWidget(self.alert_banner)

        self.canvas = VideoCanvas()
        self.canvas.resized = self._update_display_target
        self.canvas.setObjectName('videoCanvas')
        self.canvas.roi_changed = self._on_roi_changed
        content.addWidget(self.canvas, 1)

        self.roi_shortcut = QShortcut(QKeySequence('R'), self)
        self.roi_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self.roi_shortcut.activated.connect(self._toggle_roi_edit_mode)

        self.roi_hint = QLabel(ROI_HINT_CLASSIC)
        self.roi_hint.setObjectName('hintLabel')
        self.roi_hint.setWordWrap(False)
        content.addWidget(self.roi_hint)

        footer = QHBoxLayout()
        self.frame_label = QLabel(S.FRAME_NONE)
        self.frame_label.setObjectName('mutedLabel')
        footer.addWidget(self.frame_label)
        footer.addStretch(1)
        self.event_label = QLabel(S.READY)
        self.event_label.setObjectName('mutedLabel')
        footer.addWidget(self.event_label)
        self.event_count_label = QLabel('Подій: 0')
        self.event_count_label.setObjectName('eventCountLabel')
        self.event_count_label.setToolTip('Тривог про нові об’єкти за цю сесію.')
        footer.addWidget(self.event_count_label)
        content.addLayout(footer)
        self.alarm_muted_label = QLabel('ЗВУК ТРИВОГИ ВИМКНЕНО')
        self.alarm_muted_label.setObjectName('alarmMutedLabel')
        self.alarm_muted_label.setStyleSheet('color: #ffb347; font-weight: bold;')
        self.alarm_muted_label.setToolTip(
            'Звук тривоги вимкнено в «Тривога та вивід» → «Вимкнути звук тривоги». '
            'Банер, лічильник і скриншоти працюють.')
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().addPermanentWidget(self.alarm_muted_label)
        self.alarm_muted_label.setVisible(bool(self.settings_values.get('alarm_muted', False)))
        body.addWidget(self._panels.slot('video', video_box), 1)

        self.configuration_page = central
        self.page_stack.addWidget(self.selection_page)
        self.page_stack.addWidget(self.configuration_page)
        # S10 U2: the IP-camera / robot window; RTSP settings live in its Налаштування → Відео for good
        self.ip_page = IpPage(self, self.journal, self.actions)
        self.ip_page.settings_video.addWidget(self.rtsp_controls)
        self.video_apply = QPushButton('Застосувати')
        self.video_apply.setToolTip('Зберегти параметри для HD і SD усіх камер цього профілю. '
                                    'Вибраний транспорт отримають усі камери, крім srt://. '
                                    'Адреси, ролі й паролі залишаться без змін.')
        self.video_apply.clicked.connect(self._apply_video_options)
        self.ip_page.settings_video.addWidget(self.video_apply)
        self.video_result = QLabel()
        self.video_result.setWordWrap(True)
        self.video_result.setTextFormat(Qt.TextFormat.PlainText)
        self.ip_page.settings_video.addWidget(self.video_result)
        self.ip_page.settings_video.addStretch(1)
        self.robot_ui = RobotControl(self)          # S10 U4: the robot process, its chips, HUD, row, questions
        self.readiness_shortcut = self.robot_ui.shortcut     # G in IP mode; R always edits ROI
        self.robot_pages = RobotPages(self)         # S10 U5: the seven steps of the Робот tab
        self.robot_ui.attach_pages(self.robot_pages)
        self.driving = DrivingMode(self)             # S13 U4
        self.driving_shortcut, self.leave_driving_shortcut, self.save_layout_shortcut = (
            self.driving.shortcuts[key] for key in ('Q', 'Esc', 'C'))
        area = self.ip_page.cameras_view
        area.windowPlaced.connect(self._camera_window_placed)
        # moved by hand: kept until another layout is chosen, saved in the profile only by the button or C
        area.layoutEdited.connect(lambda: self.cameras.set_layout(area.current_layout(), save=False))
        self.action_bindings = ActionBindings(self)  # S10 U6: catalog actions on keys / remote buttons, macros
        self.robot_pages.attach_bindings(BindingsSection(self.action_bindings, self.robot_pages))
        self.video_record = VideoRecordControl(self, self.settings_store)   # S10 U7: «Запис відео»
        self._build_settings_pages()                                        # S10 U8
        self._build_detector_panels()                                       # S10 U8
        self.ip_page.connect_video_button.clicked.connect(lambda: self._connect_cameras())
        self.ip_page.disconnect_video_button.clicked.connect(lambda: self._disconnect_cameras())
        view = self.ip_page.cameras_view
        view.toggleStream.connect(self._camera_menu_stream)
        view.transport_for = self._camera_transport
        view.changeTransport.connect(self._camera_menu_transport)
        view.makeMain.connect(self._camera_menu_main)
        view.reconnect.connect(self._camera_menu_reconnect)
        view.checkStream.connect(self._camera_menu_check)
        view.data_shown_for = self._data_shown_for
        view.showData.connect(self._camera_menu_data)
        self.ip_page.camera_editor.arrange = (view.can_arrange, view.bring)
        self.ip_page.layout_combo.currentIndexChanged.connect(self._camera_layout_chosen)
        self.ip_page.save_layout_button.clicked.connect(self._camera_layout_save)
        self.ip_page.reset_layout_button.clicked.connect(self._camera_layout_reset)
        self.ip_page.pause_extras_box.toggled.connect(self._camera_pause_extras)
        self.ip_page.camera_editor.saved.connect(self._camera_list_saved)
        self.ip_page.top_bar.startScreen.connect(self._back_clicked)
        self.ip_page.top_bar.manageProfiles.connect(self._manage_profiles)
        self.page_stack.addWidget(self.ip_page)
        self.setCentralWidget(self.page_stack)
        if self.selected_source_type is None:
            self.page_stack.setCurrentWidget(self.selection_page)
        else:
            source_index = self.source_type_combo.findData(self.selected_source_type)
            if source_index >= 0:
                self.source_type_combo.setCurrentIndex(source_index)
            self._update_source_controls()
            if self.selected_source_type == 'rtsp':
                self._enter_ip_mode('', cli_only=True)
            else:
                self.page_stack.setCurrentWidget(self.configuration_page)
        self._apply_param_level()                 # the rows of the first algorithm too, nobody has chosen one yet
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

    def _make_param_control(self, spec):
        key = spec.key
        if spec.type == 'int':
            field = NoWheelSpinBox()
            field.setRange(int(spec.min), int(spec.max))
            field.setValue(int(self.settings_values[key]))
            field.setKeyboardTracking(False)
            field.valueChanged.connect(
                lambda value, setting=key: self._detector_tab_changed(setting, value)
            )
        elif spec.type == 'float':
            field = NoWheelDoubleSpinBox()
            field.setRange(float(spec.min), float(spec.max))
            field.setSingleStep(float(spec.step))
            field.setValue(float(self.settings_values[key]))
            field.setKeyboardTracking(False)
            field.valueChanged.connect(
                lambda value, setting=key: self._detector_tab_changed(setting, value)
            )
        elif spec.type == 'bool':
            field = QCheckBox()
            field.setChecked(bool(self.settings_values[key]))
            field.toggled.connect(
                lambda checked, setting=key: self._detector_tab_changed(setting, checked)
            )
        else:
            field = QComboBox()
            for option in spec.options:
                field.addItem(option_label(key, option), option)
            field.setCurrentIndex(field.findData(self.settings_values[key]))
            field.currentIndexChanged.connect(
                lambda _index, setting=key, widget=field: self._detector_tab_changed(
                    setting, widget.currentData()
                )
            )
        field.setObjectName('paramControl:{}'.format(key))
        field.setToolTip(spec.tooltip)
        return field

    @staticmethod
    def _set_control_value(field, value):
        previous = field.blockSignals(True)
        try:
            if isinstance(field, QComboBox):
                field.setCurrentIndex(field.findData(value))
            elif isinstance(field, QCheckBox):
                field.setChecked(bool(value))
            else:
                field.setValue(value)
        finally:
            field.blockSignals(previous)

    def _build_parameter_panel(self, sidebar_layout):
        card, layout = self._make_card(S.CARD_PARAMETERS)
        layout.setSpacing(6)
        self.params_panel = card
        self._param_controls = {}
        self._param_labels = {}
        self._param_algorithm_sections = {}
        self._param_section_widgets = {}
        self._param_subsection_titles = {}
        self._build_preset_controls(layout)
        subsection_containers = {}
        current_section = None

        visible_specs = [
            (key, spec) for key, spec in PARAM_SPECS.items() if spec.ui
        ]
        for key, spec in visible_specs:
            if spec.section != current_section:
                heading = QLabel(spec.section)
                heading.setObjectName('paramSectionHeading')
                heading.setStyleSheet(
                    'font-weight: bold; color: #888; margin-top: 8px; margin-bottom: 4px;'
                )
                layout.addWidget(heading)
                reset = QPushButton('Скинути розділ')
                reset.setObjectName('paramSectionReset')
                reset.setProperty('section', spec.section)
                reset.setToolTip(
                    'Скинути всі параметри розділу «{}» до значень за замовчуванням.'.format(
                        spec.section
                    )
                )
                reset.clicked.connect(
                    lambda _checked=False, section=spec.section: self._reset_section(
                        section
                    )
                )
                layout.addWidget(reset)
                self._param_section_widgets[spec.section] = (heading, reset)    # S10 U8: basic / advanced
                current_section = spec.section

            target_layout = layout
            subsection_key = (spec.section, spec.subsection)
            if spec.subsection:
                if subsection_key not in subsection_containers:
                    wrapper = QWidget()
                    wrapper.setObjectName(
                        'paramSubsection:{}'.format(spec.subsection)
                    )
                    wrapper_layout = QVBoxLayout(wrapper)
                    wrapper_layout.setContentsMargins(0, 0, 0, 0)
                    wrapper_layout.setSpacing(4)
                    title = QLabel(SUBSECTION_LABELS.get(spec.subsection, spec.subsection))
                    self._param_subsection_titles[subsection_key] = title
                    title.setObjectName('paramSubheading')
                    title.setStyleSheet('font-weight: bold; color: #6f9;')
                    wrapper_layout.addWidget(title)
                    layout.addWidget(wrapper)
                    subsection_containers[subsection_key] = wrapper_layout
                    if spec.algorithm in (
                        'mog2', 'gsoc', 'subsense', 'simple', 'ocsort'
                    ):
                        self._param_algorithm_sections.setdefault(
                            spec.section, {}
                        )[spec.subsection] = wrapper
                target_layout = subsection_containers[subsection_key]

            row_widget = QWidget()
            row_widget.setObjectName('paramRow:{}'.format(key))
            row = QHBoxLayout(row_widget)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            label = QLabel(spec.label)
            label.setObjectName('paramLabel:{}'.format(key))
            label.setToolTip(spec.tooltip)
            row.addWidget(label)
            if spec.new and SHOW_NEW_BADGE:
                badge = QLabel('NEW')
                badge.setObjectName('paramBadge:{}'.format(key))
                badge.setStyleSheet('color: #4caf50; font-size: 10px; font-weight: bold;')
                badge.setToolTip(spec.tooltip)
                row.addWidget(badge)
            row.addStretch(1)
            control = self._make_param_control(spec)
            row.addWidget(control)
            target_layout.addWidget(row_widget)

            self._param_labels[key] = label
            self._param_controls[key] = control
            if key == 'alarm_muted':
                target_layout.addWidget(self._make_alarm_test_row())
            if spec.type == 'bool':
                getter = lambda field=control: S.ENABLED if field.isChecked() else S.DISABLED
            elif spec.type == 'choice':
                getter = lambda field=control: field.currentText()
            else:
                getter = lambda field=control: field.value()
            self._register_copyable_row(row_widget, label, getter)

        self._bind_legacy_parameter_attributes()
        for key in ('mog2_var_min', 'mog2_var_init', 'mog2_var_max'):
            field = self._param_controls[key]
            field.valueChanged.connect(
                lambda value, setting=key: self._constrain_mog2_variances(
                    setting, value
                )
            )
        sidebar_layout.addWidget(self._panels.slot('parameters', card))

    def _bind_legacy_parameter_attributes(self):
        for key, control in self._param_controls.items():
            setattr(self, key, control)
        aliases = {
            'mog2_preprocessing_blur_size': 'preprocessing_blur_size',
            'gsoc_preprocessing_blur_size': 'preprocessing_blur_size',
            'min_area': 'min_area_px',
        }
        for attribute, key in aliases.items():
            setattr(self, attribute, self._param_controls[key])

    def _add_spin(self, layout, label, minimum, maximum, key):
        descriptions = {
            'background_frames': (
                'Old name of the shared warm-up length (warmup_frames); kept so old '
                'settings load.'
            ),
            'min_area_px': (
                'Minimum detected region area in pixels of the processing frame '
                '(after downscaling); it is not rescaled for the source size.'
            ),
            'max_area': (
                'Maximum mask area in processing pixels, expressed as a '
                'percentage of the frame area. Larger regions are ignored '
                '(e.g. cloud shadow or global illumination change). 0 disables.'
            ),
            'fill_ratio': (
                'Minimum mask pixels / bbox area, measured in processing pixels. '
                'Higher values reject thin or sparse shapes. 0 disables the filter.'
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
                'Legacy percent-of-diagonal threshold kept for compatibility only. '
                'Ignored by the shared MotionConfirmer.'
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
            'warmup_frames': (
                'Number of frames to process without tracking or alerts after '
                'start or reconnect, so the background model can settle.'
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
            'ocsort_ioumin_threshold': (
                'Share of the smaller box inside the other one that also ties a detection to a track.\n'
                '0 switches it off.'
            ),
            'ocsort_center_gate_bodies': (
                'Fallback association gate measured in body lengths. Detections '
                'within this distance of a predicted track can be matched even '
                'when IoU is below the threshold. Set to 0 to disable.'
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
        tooltip = '{}\nДіапазон: {}-{}'.format(
            descriptions[key],
            minimum,
            maximum,
        )
        spin.setObjectName('legacyControl:{}'.format(key))
        spin.setToolTip(tooltip)
        row_widget = QWidget()
        row_widget.setObjectName('legacyRow:{}'.format(key))
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        text = QLabel(label)
        text.setObjectName('legacyLabel:{}'.format(key))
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
        tooltip = '{}\nДіапазон: {}-{}'.format(
            description or descriptions[key],
            minimum,
            maximum,
        )
        spin.setObjectName('legacyControl:{}'.format(key))
        spin.setToolTip(tooltip)
        row_widget = QWidget()
        row_widget.setObjectName('legacyRow:{}'.format(key))
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        text = QLabel(label)
        text.setObjectName('legacyLabel:{}'.format(key))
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
        checkbox.setObjectName('legacyControl:{}'.format(key))
        checkbox.setChecked(self.settings_values[key])
        checkbox.setToolTip(description)
        checkbox.toggled.connect(
            lambda checked, setting=key: self._setting_changed(setting, checked)
        )
        row_widget.setObjectName('legacyRow:{}'.format(key))
        row.addWidget(checkbox)
        row.addStretch(1)
        layout.addWidget(row_widget)
        self._register_copyable_row(
            row_widget,
            checkbox,
            lambda field=checkbox: S.ENABLED if field.isChecked() else S.DISABLED,
        )
        return checkbox

    def _add_combo(self, layout, label, key, options, description):
        combo = QComboBox()
        combo.setObjectName('legacyControl:{}'.format(key))
        for option_label, value in options:
            combo.addItem(option_label, value)
        combo.setCurrentIndex(combo.findData(self.settings_values[key]))
        combo.setToolTip(description)
        combo.currentIndexChanged.connect(
            lambda _index, setting=key, field=combo: self._detector_tab_changed(
                setting,
                field.currentData(),
            )
        )
        row_widget = QWidget()
        row_widget.setObjectName('legacyRow:{}'.format(key))
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        text = QLabel(label)
        text.setObjectName('legacyLabel:{}'.format(key))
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
                self._detector_tab_changed(key, value)

    def _rtsp_transport_picked(self, transport):
        self._session_rtsp_transport = None        # the user's own choice replaces --transport
        self._setting_changed('rtsp_transport', transport)
        self._show_camera_transport()

    def _restore_controls(self):
        self._set_control_value(
            self.rtsp_transport, self._session_rtsp_transport or self.settings_values['rtsp_transport']
        )
        self._set_control_value(
            self.rtsp_open_timeout, self.settings_values['rtsp_open_timeout_s']
        )
        self._set_control_value(
            self.rtsp_stall_timeout, self.settings_values['rtsp_stall_timeout_ms']
        )
        self._set_control_value(self.capture_backend, self.settings_values['capture_backend'])
        self._set_control_value(self.rtsp_backoff, self.settings_values['rtsp_reconnect_backoff_max_s'])
        self._set_control_value(self.rtsp_old_session_keep, self.settings_values['rtsp_old_session_keep_s'])
        self._set_control_value(self.gst_decoder, self.settings_values['gst_decoder'])
        self._show_pair(self._pair_in_use())
        self._set_control_value(self.rtsp_gap_hold, self.settings_values['rtsp_gap_hold'])
        self._set_control_value(self.gst_retransmission, self.settings_values['gst_retransmission'])
        self._set_control_value(self.srt_latency, self.settings_values['srt_latency_ms'])
        for key, field in self._param_controls.items():
            self._set_control_value(field, self.waiting.shown(key))

    def _parameter_controls(self):
        return dict(self._param_controls)

    def _parameter_labels(self):
        return dict(self._param_labels)

    def _reset_parameters(self):
        defaults = {key: value for key, value in DEFAULT_SETTINGS.items() if key != 'processing_max_dimension'}   # its tooltip
        if self._changes_wait():
            self._let_wait(defaults)
        else:
            self._apply_values(defaults)

    def _build_preset_controls(self, layout):
        row_widget = QWidget()
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        label = QLabel('Оптимальний пресет')
        row.addWidget(label)
        if SHOW_NEW_BADGE:
            badge = QLabel('NEW')
            badge.setStyleSheet('color: #4caf50; font-size: 10px; font-weight: bold;')
            row.addWidget(badge)
        self.preset_combo = QComboBox()
        for name, title in OPTIMAL_PRESETS:
            self.preset_combo.addItem(title, name)
        tooltip = (
            'Набір параметрів, підібраний оптимізацією (presets/<алгоритм>_<день|ніч>.json) '
            'для алгоритму та умов освітлення. Вибір нічого не змінює, поки не натиснуто '
            '«Скинути до оптимальних».'
        )
        self.preset_combo.setToolTip(tooltip)
        label.setToolTip(tooltip)
        row.addWidget(self.preset_combo, 1)
        layout.addWidget(row_widget)
        self.reset_optimal_button = QPushButton('Скинути до оптимальних')
        self.reset_optimal_button.setObjectName('resetOptimal')
        self.reset_optimal_button.setToolTip(
            'Замінити параметри значеннями вибраного пресета й вибрати його алгоритм. '
            'Модель фону перезапускається один раз. Інші параметри (джерело, ROI) не змінюються.'
        )
        self.reset_optimal_button.clicked.connect(self._reset_to_optimal)
        layout.addWidget(self.reset_optimal_button)

    def _reset_to_optimal(self):
        self.use_preset(self.preset_combo.currentData(), at_once=not self._changes_wait())

    def use_preset(self, name, at_once=True):
        """The preset's title, or '' when it cannot be used. at_once: the radio's button, a key or a macro, also while
        other changes wait in the tab."""
        title = dict(OPTIMAL_PRESETS).get(name)
        if title is None:
            return ''
        try:
            algorithm, values = load_optimal_preset(name)
        except (OSError, ValueError) as error:
            self._set_status('Пресет «{}» не прочитано: {}'.format(name, error))
            return ''
        if self.algorithm_combo.findData(algorithm) >= 0:
            values = dict(values, **{ALGORITHM: algorithm})
        if at_once:
            self._apply_values(values)
            self._set_status('Пресет «{}» застосовано.'.format(title))
        else:
            self._let_wait(values)
            self._set_status('Пресет «{}» чекає на «Застосувати зміни».'.format(title))
        return title

    def _reset_section(self, section):
        keys = [
            key
            for key, spec in PARAM_SPECS.items()
            if spec.section == section and spec.ui
        ]
        defaults = {key: DEFAULT_SETTINGS[key] for key in keys}
        if self._changes_wait():
            self._let_wait(defaults)
            self._set_status('Типові значення розділу «{}» чекають на «Застосувати зміни».'.format(section))
        else:
            self._apply_values(defaults)
            self._set_status('Параметри розділу «{}» скинуто.'.format(section))

    def _setting_changed(self, key, value):
        if key in video_pairs.PAIR_KEYS and hasattr(self, 'video_transport'):
            # S12 P1: a value of the pair shown belongs to that pair only (a key the shown pair does not use: the
            # same backend's other transport, which does); the common key mirrors it for tools reading it
            backend, transport = self._pair_shown()
            if key not in video_pairs.recommended(backend, transport):
                transport = 'udp' if transport == 'tcp' else 'tcp'
            if key in video_pairs.recommended(backend, transport):
                self.settings_values[key] = value
                key, value = 'video_pairs', video_pairs.set_own(self.settings_values, backend, transport, key,
                                                                 value)['video_pairs']
                self.settings_values[key] = value
                self._show_pair(self._pair_shown())
        self.settings_values[key] = value
        if key == 'capture_backend' and hasattr(self, 'video_transport'):
            self._show_pair(self._pair_shown())
        if key in VIDEO_OPTIONS:
            if self.selected_source_type == 'rtsp' and not self.cameras.cli_only:
                self.waiting.drop(key)                       # a file waited with it: the last action wins
                self._show_waiting()
                self.video_result.setText('Є зміни. Натисніть «Застосувати» для HD і SD всіх камер профілю.')
                return
            self._video_defaults[key] = value
        self.settings_store.setValue(key, value)
        if self.worker is not None and self.worker.isRunning():
            algorithm = getattr(self.worker, 'algorithm', None)
            if key in model_restart_keys(algorithm):
                if not self._pending_model_settings:
                    self._status_before_pending = self.event_label.text()
                self._pending_model_settings[key] = value
                self._model_apply_timer.start()  # restarts the window
                self._set_status(MODEL_PENDING_STATUS)
            self._push_worker_settings()
        if key == 'tracker_type':
            self._apply_param_level()
        self._alarm_setting_changed(key)
        if not self._in_detector_tab(key):
            self.waiting.drop(key)                       # a file or the defaults waited with it: the last action wins
        elif self._changes_wait():                       # changed elsewhere (a radio button): shown, unless one waits
            self.waiting.settle()
            if key in self._param_controls:
                self._set_control_value(self._param_controls[key], self.waiting.shown(key))
        self._show_waiting()

    def _alarm_setting_changed(self, key):
        value = self.settings_values.get(key)
        if key == 'alarm_muted':
            self.alarm_muted_label.setVisible(bool(value))
            if value:
                self._alarm.stop()
            elif self._alarm_active:
                self._alarm.start(self._alarm_volume())
        elif key == 'alarm_volume_pct' and self._alarm_active and not self.settings_values.get('alarm_muted'):
            self._alarm.start(self._alarm_volume())      # a sounding alarm takes the new volume now

    def _attach_worker_settings(self, settings):
        """Record the settings a new worker starts with; drop stale pending."""
        self._discard_pending_model_settings()
        self._worker_settings = dict(settings)

    def _push_worker_settings(self):
        """Send current settings, holding pending 'restarts_model' keys back."""
        if self.worker is None or not self.worker.isRunning():
            return
        settings = self._capture_settings()
        for key in self._pending_model_settings:
            if key in self._worker_settings:
                settings[key] = self._worker_settings[key]
        self._worker_settings = settings
        self.worker.update_settings(settings)

    def _apply_pending_model_settings(self):
        """Send every setting now; the worker resets its model at most once."""
        self._end_pending_model_settings()
        self._push_worker_settings()

    def _discard_pending_model_settings(self):
        """Stopping or closing: the source ends with its current model.

        Pending values are already in settings_values and the settings store,
        so the next start uses them.
        """
        self._end_pending_model_settings()

    def _end_pending_model_settings(self):
        self._model_apply_timer.stop()
        self._pending_model_settings.clear()
        # Give the status line back to the source state it showed before.
        if self.event_label.text() == MODEL_PENDING_STATUS:
            self.event_label.setText(self._status_before_pending)
            self.live_status.setText(self._status_before_pending)

    def _save_parameters(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            S.SAVE_PARAMETERS_TITLE,
            'frameguard_params.json',
            S.JSON_FILTER,
        )
        if not path:
            return
        try:
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump({**self._settings_snapshot(), RTSP_TIMEOUT_MIGRATION: True}, handle, indent=2)
        except OSError as error:
            QMessageBox.warning(self, S.SAVE_FAILED, str(error))
            return
        self._set_status(S.PARAMETERS_SAVED.format(path))

    def _load_parameters(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            S.LOAD_PARAMETERS_TITLE,
            '',
            S.JSON_FILTER,
        )
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                loaded = json.load(handle)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, S.LOAD_FAILED, str(error))
            return
        if not isinstance(loaded, dict):
            QMessageBox.warning(
                self,
                S.INVALID_FILE,
                S.INVALID_PARAMETER_FILE,
            )
            return
        # keys the app no longer has (e.g. the removed CVVideoChange's) are ignored
        stored = {
            key: loaded[key]
            for key in DEFAULT_SETTINGS
            if key in loaded
        }
        if not loaded.get(RTSP_TIMEOUT_MIGRATION):
            migrate_rtsp_timeout(stored)
        saved_algorithm = loaded.get('algorithm') or (loaded.get('meta') or {}).get('algorithm')
        algorithm_note = algorithm = None
        if saved_algorithm:
            algorithm, algorithm_note = migrate_algorithm(str(saved_algorithm))
        if LEGACY_MIN_AREA_KEY in loaded:
            stored[LEGACY_MIN_AREA_KEY] = loaded[LEGACY_MIN_AREA_KEY]
        for key in LEGACY_SUBSENSE_MORPH_KEYS.values():
            if key in loaded:
                stored[key] = loaded[key]
        stored = migrate_warmup_settings(stored)
        stored = migrate_morphology_settings(stored)
        stored = migrate_night_settings(migrate_min_area_settings(stored))
        settings = dict(DEFAULT_SETTINGS)
        settings.update(stored)
        settings = self._sanitize_settings(settings)
        if isinstance(loaded.get('video_pairs'), str):
            settings['video_pairs'] = loaded['video_pairs']          # S12 P1: each pair's own video values
        else:                                                         # a file saved before the pairs
            settings, _moved = migrate_video_pairs(dict(settings, video_pairs=''))
        if self.algorithm_combo.findData(algorithm) >= 0:
            settings[ALGORITHM] = algorithm
        if self._changes_wait():
            self._let_wait(settings)
            note = ' · чекають на «Застосувати зміни»'
        else:
            self._apply_values(settings)
            note = ''
        self._set_status(S.PARAMETERS_LOADED.format(path) + note + (' · ' + algorithm_note if algorithm_note else ''))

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
        }

    def _choose_video(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            S.OPEN_VIDEO_TITLE,
            '',
            S.VIDEO_FILTER,
        )
        if path:
            self._start_video(path)

    def _choose_output(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            S.SAVE_VIDEO_TITLE,
            self.output_path.text() or 'output.avi',
            S.AVI_FILTER,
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

    # -- S12 P1: the video values of a backend + transport pair ---------------------------------------------------
    def _build_transport_step(self, layout):
        """S13 U6: the transport «Застосувати» gives to every camera of the profile, and what the pair uses."""
        row = QWidget()
        row.setObjectName('sourceWidget:video_transport')
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel('Транспорт · NEW')
        tip = ('[NEW] Транспорт, який «Застосувати» дає всім камерам профілю одразу. TCP — лише цілі кадри, але на слабкому '
               'зв’язку картинка чекає на втрачені пакети. UDP — картинка йде далі, після втрат може бути пошкоджена. Одну '
               'камеру можна потім перемкнути правою кнопкою на ній; наступне «Застосувати» знову змінить усі. Камери '
               'srt:// лишаються на SRT. Нижче видно лише параметри вибраної пари; змінене значення належить тільки їй. '
               'Варіанти: TCP / UDP. За замовчуванням: TCP.')
        self.video_transport = QComboBox()
        self.video_transport.setObjectName('sourceVideoTransport')
        for text, value in (('TCP', 'tcp'), ('UDP', 'udp')):
            self.video_transport.addItem(text, value)
        self.video_transport.currentIndexChanged.connect(lambda _i: self._transport_step_chosen())
        for widget in (label, self.video_transport):
            widget.setToolTip(tip)
        self.video_pair_reset = QPushButton('Повернути рекомендовані')
        self.video_pair_reset.setObjectName('sourceVideoPairReset')
        self.video_pair_reset.setToolTip('Скинути власні значення показаної пари до рекомендованих. Інші пари не змінюються.')
        self.video_pair_reset.clicked.connect(self._reset_pair)
        row_layout.addWidget(label)
        row_layout.addStretch(1)
        row_layout.addWidget(self.video_transport)
        row_layout.addWidget(self.video_pair_reset)
        layout.addWidget(row)
        self.video_transport_note = QLabel()
        self.video_transport_note.setObjectName('hintLabel')
        self.video_transport_note.setWordWrap(True)
        layout.addWidget(self.video_transport_note)
        self.video_pair_values = QLabel()
        self.video_pair_values.setObjectName('sourceVideoPairValues')
        self.video_pair_values.setWordWrap(True)
        layout.addWidget(self.video_pair_values)

    def _transport_step_chosen(self):
        self._show_pair(self._pair_shown())
        if self.selected_source_type == 'rtsp' and not self.cameras.cli_only:
            self.video_result.setText('Є зміни. Натисніть «Застосувати» для HD і SD всіх камер профілю.')

    def _show_camera_transport(self):
        """The profile's cameras were loaded: the step shows the transport they have (the main camera's)."""
        if not hasattr(self, 'cameras') or not hasattr(self, 'video_transport'):
            return
        setup = self.cameras.setup
        ordered = [c for c in (setup.main(),) + setup.cameras if c is not None and c.transport in ('tcp', 'udp')]
        transport = ordered[0].transport if ordered else self._pair_in_use()[1]
        self.ip_page.camera_editor.new_transport = transport
        self._show_pair((self.capture_backend.currentData() or 'pyav', transport))

    def _pair_in_use(self):
        transport = normalize_rtsp_transport(self._session_rtsp_transport or self.settings_values.get('rtsp_transport'))
        return self.settings_values.get('capture_backend', 'pyav'), 'udp' if transport == 'udp' else 'tcp'

    def _pair_shown(self):
        return self.capture_backend.currentData() or 'pyav', self.video_transport.currentData() or 'tcp'

    def _pair_controls(self):
        return {'rtsp_latency_guard_ms': self.rtsp_latency_guard, 'rtsp_catchup_timeout_s': self.rtsp_catchup,
                'rtsp_udp_buffer_kb': self.rtsp_udp_buffer, 'rtsp_udp_max_delay_ms': self.rtsp_udp_max_delay,
                'rtsp_udp_reorder_queue': self.rtsp_udp_reorder_queue, 'gst_latency_ms': self.gst_latency,
                'gst_drop_on_latency': self.gst_drop_on_latency}

    def _show_pair(self, pair):
        """Show the pair's values: only the rows it uses, its values, which ones are recommended."""
        backend, transport = pair
        self._set_control_value(self.video_transport, transport)
        vals = video_pairs.values(self.settings_values, backend, transport)
        cameras = self.cameras.setup.cameras if hasattr(self, 'cameras') else ()
        shown = set(vals) | camera_options(Camera('пара', transport=transport), dict(
            self.settings_values, capture_backend=backend)).keys()
        if any(is_srt_url(c.url) or c.transport == 'srt' for c in cameras):
            shown.add('srt_latency_ms')
        for key in PAIR_ROWS:                              # S13 U6: a row the pair does not use is not there
            row = self.findChild(QWidget, 'sourceWidget:{}'.format(key))
            if row is not None:
                row.setVisible(key in shown)
        if 'gst_decoder' not in shown:
            self.gst_decoder_note.hide()
        for key, field in self._pair_controls().items():
            if key in vals:
                self._set_control_value(field, vals[key])
        other = ['{} ({})'.format(c.name, c.transport.upper()) for c in cameras if c.transport != transport]
        self.video_transport_note.setText('Зараз інакше: {}.'.format(', '.join(other)) if other else '')
        self.video_transport_note.setVisible(bool(other))
        in_use = ' (у роботі)' if (backend, transport) == self._pair_in_use() else ''
        self.video_pair_values.setText(video_pairs.summary(
            self.settings_values, backend, transport, lambda key: PARAM_SPECS[key].label) + in_use)

    def _reset_pair(self):
        backend, transport = self._pair_shown()
        self._setting_changed('video_pairs', video_pairs.reset(self.settings_values, backend, transport)['video_pairs'])
        self._show_pair((backend, transport))

    def _add_source_row(self, layout, key, field):
        """A hand-written IP-camera row for a registered setting (label, NEW marker, tooltip)."""
        spec = PARAM_SPECS[key]
        row = QWidget()
        row.setObjectName('sourceWidget:{}'.format(key))
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel('{} · NEW'.format(spec.label) if spec.new else spec.label)
        label.setObjectName('sourceLabel:{}'.format(key))
        label.setToolTip(spec.tooltip)
        field.setToolTip(spec.tooltip)
        row_layout.addWidget(label)
        row_layout.addStretch(1)
        row_layout.addWidget(field)
        layout.addWidget(row)
        self._register_copyable_row(
            row, label,
            lambda field=field: (field.currentText() if isinstance(field, QComboBox)
                                 else field.isChecked() if isinstance(field, QAbstractButton) else field.value()),
        )

    def _set_gstreamer_choice_enabled(self, enabled, reason):
        item = self.capture_backend.model().item(self.capture_backend.findData('gstreamer'))
        item.setEnabled(enabled)
        self.capture_backend.setToolTip('{}\n\nGStreamer: {}'.format(self._capture_backend_tooltip, reason))

    def _start_gstreamer_probe(self):
        """Probe GStreamer off the UI thread (the first registry scan can take seconds)."""
        def probe():
            try:
                status = gst_support.gstreamer_status()
            except Exception as error:   # report, never crash the window
                LOG.warning('GStreamer probe failed: %s', error)
                status = gst_support.GstStatus(False, 'GStreamer недоступний: {}. Див. {}.'.format(
                    error, gst_support.SETUP_DOC))
            try:
                self.gstreamerProbed.emit(status)
            except RuntimeError as error:   # the window was closed before the probe finished
                LOG.info('GStreamer probe result dropped: %s', error)
        threading.Thread(target=probe, name='gstreamer-probe', daemon=True).start()

    def _apply_gstreamer_status(self, status):
        self._gstreamer_status = status
        self._set_gstreamer_choice_enabled(status.available, status.message)

    def _start_rtsp(self, stream='hd'):
        weak_link = stream == 'sd'                # S10 U3: the SD stream of the typed camera
        url = self.rtsp_url.text().strip()
        if not url and not self.rtsp_sub_url.text().strip():
            QMessageBox.warning(self, 'Немає камери', 'Додайте камеру в Робот → Профіль і збережіть список.')
            return
        if weak_link:
            # strict: the sub stream or nothing, never a silent fall back to the main stream
            url = self.rtsp_sub_url.text().strip()
            if not is_valid_rtsp_url(url):
                QMessageBox.warning(
                    self, 'SD-потік',
                    'Вибрано SD-потік камери, але SD URL (під-потік) не задано або він неправильний. '
                    'Введіть SD URL або перемкніть камеру на HD (права кнопка на камері).',
                )
                return
        if not is_valid_rtsp_url(url):
            QMessageBox.warning(
                self,
                S.INVALID_RTSP_TITLE,
                S.INVALID_RTSP,
            )
            return
        if self.capture_backend.currentData() == 'gstreamer':
            status = getattr(self, '_gstreamer_status', None)
            if status is None or not status.available:
                # no automatic switch to FFmpeg: the user chooses
                QMessageBox.warning(
                    self, 'GStreamer недоступний',
                    status.message if status is not None else 'Перевірка GStreamer ще триває.',
                )
                return
        if self._ensure_stopped():
            extra = {'weak_link': True} if weak_link else {}     # the usual call stays as it was
            if is_valid_rtsp_url(self.rtsp_sub_url.text().strip()):
                extra['both_streams'] = True
            self._start_worker(
                'rtsp',
                url,
                '',
                None,
                self.rtsp_transport.currentData(),
                **extra,
            )

    def _start_rtsp_from_arguments(self, url, transport=None, weak_link=False, sub_url=None):
        """--rtsp URL [--transport]: fill the form for this session only and connect.

        The saved URL and transport are not changed (signals blocked); the transport
        is used strictly as given, with no fallback.
        """
        if (self.capture_backend.currentData() == 'gstreamer'
                and getattr(self, '_gstreamer_status', None) is None):
            # the GStreamer probe is still running: start once it has reported
            def start_after_probe(_status):
                self.gstreamerProbed.disconnect(start_after_probe)
                self._start_rtsp_from_arguments(url, transport, weak_link, sub_url)
            self.gstreamerProbed.connect(start_after_probe)
            return
        for widget, apply in ((self.rtsp_url, lambda: self.rtsp_url.setText(url)),
                              (self.rtsp_sub_url, lambda: sub_url and self.rtsp_sub_url.setText(sub_url)),
                              (self.rtsp_transport, lambda: transport and self.rtsp_transport.setCurrentIndex(
                                  self.rtsp_transport.findData(transport)))):
            blocked = widget.blockSignals(True)
            try:
                apply()
            finally:
                widget.blockSignals(blocked)
        if transport:
            self._session_rtsp_transport = normalize_rtsp_transport(transport)
        self._form_stream = 'sd' if weak_link else 'hd'     # --weak-link: the SD stream of this session's camera
        self._start_rtsp(stream=self._form_stream)

    def _start_video(self, path, output=None, fps=None):
        if not self._ensure_stopped():
            return
        source_path = Path(path)
        if not source_path.is_file():
            QMessageBox.warning(self, S.VIDEO_UNAVAILABLE, S.FILE_NOT_FOUND.format(path))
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
                S.INVALID_OUTPUT_TITLE,
                S.OUTPUT_REPLACES_INPUT,
            )
            return
        if fps:
            self.output_fps_spin.setValue(float(fps))       # app --fps shows in the window
        fps = self.output_fps_spin.value() or None
        self._start_worker('video', str(source_path), str(output_path), fps)

    def _start_worker(self, source_type, source, output_path, output_fps, rtsp_transport='tcp',
                      weak_link=False, both_streams=False, keep_alarm=False):
        self._last_error = None
        if hasattr(self, 'stage_table'):         # S10 U8: a new source: the stage table starts empty
            self.stage_table.reset()
            self._last_stage_timings = None
        self._weak_link_active = bool(weak_link) and source_type == 'rtsp'
        # S10 U3: the HUD names the shown stream (HD / SD) when the camera has both
        self._show_stream_label = self._weak_link_active or bool(both_streams)
        if source_type == 'camera':
            self.current_source = S.SOURCE_WEBCAM_N.format(source)
        elif source_type == 'rtsp':
            self.current_source = S.SOURCE_RTSP
        else:
            self.current_source = Path(source).name
        self.worker_source_type = source_type
        self.source_label.setText(self.current_source)
        self.last_frame_sequence = 0
        self._file_overlay_boxes = []
        self._last_display_sequence = 0
        self._last_info_sequence = 0
        self._display_fps = 0.0
        self._last_display_refresh = None
        worker_settings = self._capture_settings()
        self._last_new_frame_at = time.perf_counter()     # the stale timer starts with the connection
        self._last_frame_shown_at = None
        self._frame_display_error = None
        self.canvas.set_stale_text('')
        worker = CaptureWorker(
            source_type,
            source,
            output_path,
            worker_settings,
            output_fps,
            self.screenshot_writer,
            self.selected_algorithm,
            rtsp_transport,
            self.canvas.roi_state.committed,
        )
        worker.native_processing = self._weak_link_active
        worker.stream = 'sd' if self._weak_link_active else 'hd'
        self._attach_worker_settings(worker_settings)
        self.worker = worker
        self._stop_display_scaler()
        if source_type in ('camera', 'rtsp'):
            # live frames are reduced to the canvas off the UI thread
            self._display_scaler = DisplayScaler(worker.take_display_frame)
            self._update_display_target()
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
        if hasattr(worker, 'boxGapEnded'):
            worker.boxGapEnded.connect(lambda text: self.journal.add(JOURNAL_INFO, 'детектор', text))
        if hasattr(worker, 'sampleDone'):
            worker.sampleDone.connect(self._sample_done)
        if hasattr(worker, 'cameraTurned'):
            worker.cameraTurned.connect(lambda text: self.journal.add(JOURNAL_INFO, 'детектор', text))
        if hasattr(worker, 'shadowsDropped'):
            worker.shadowsDropped.connect(lambda text: self.journal.add(JOURNAL_INFO, 'детектор', text))
        if hasattr(worker, 'objectHeld'):
            worker.objectHeld.connect(lambda text: self.journal.add(JOURNAL_INFO, 'детектор', text))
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
        self.status_chip.setText(S.CHIP_CONNECTING)
        if keep_alarm and self._alarm_active:
            return                               # it sounds until the user confirms it
        self._stop_alarm()
        self.alert_banner.setText(S.MONITORING_STARTED)
        self.alert_banner.setProperty('alert', False)
        self.alert_banner.style().unpolish(self.alert_banner)
        self.alert_banner.style().polish(self.alert_banner)

    def _ensure_stopped(self):
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(
                self,
                S.SOURCE_ACTIVE_TITLE,
                S.SOURCE_ACTIVE,
            )
            return False
        return True

    def _send_command(self, command):
        if self.worker is not None and self.worker.isRunning():
            self.worker.request(command)

    def _start_detection(self):
        if (
            self.worker is None
            or not self.worker.isRunning()
            or self.worker_source_type not in ('camera', 'rtsp')
        ):
            return
        # Pending model changes go first so the model is built once.
        self._apply_pending_model_settings()
        self._send_command('start_detection')
        self.detection_state.ask(True)
        self._show_detection(detection_state.ON)

    def _disable_detection(self):
        self._send_command('disable_detection')
        self.detection_state.ask(False)
        if self.worker is not None and self.worker.isRunning():
            self.live_status.setText(STATE_PREVIEW)
        self._show_detection(detection_state.OFF)

    def _show_detection(self, state):
        text = {detection_state.WARMING: S.WARMING_UP, detection_state.ON: S.DETECTION_ACTIVE}.get(state, S.ENABLE_DETECTION)
        self.start_detection_button.setText(text)
        self.start_detection_button.setEnabled(state == detection_state.OFF)
        self.detector_apply.show_detecting(state != detection_state.OFF)

    def _toggle_pause(self):
        if (
            self.worker is None
            or not self.worker.isRunning()
            or self.worker_source_type != 'video'
        ):
            return
        self._send_command('pause')
        if self.pause_button.text() == S.PAUSE_VIDEO:
            self.pause_button.setText(S.RESUME_VIDEO)
        else:
            self.pause_button.setText(S.PAUSE_VIDEO)

    def _toggle_show_masks(self):
        self.canvas.toggle_show_regions()
        self._set_status(
            S.MASKS_VISIBLE if self.canvas.show_regions else S.MASKS_HIDDEN
        )

    def _clear_ignore_masks(self):
        self.canvas.clear_ignore_regions()
        self._publish_roi_zones()
        self._set_status(S.MASKS_CLEARED)

    def _toggle_roi_edit_mode(self):
        focus = QApplication.focusWidget()
        if isinstance(
            focus,
            (QLineEdit, QTextEdit, QAbstractSpinBox),
        ):
            return
        self.canvas.set_draw_mode(not self.canvas.draw_mode)
        self._refresh_roi_controls()

    def _on_roi_changed(self):
        self._refresh_roi_controls()

    def _publish_roi_zones(self):
        worker = self.worker
        if worker is not None:
            worker.set_roi_zones(self.canvas.roi_state.committed)

    def _apply_roi_zones(self):
        if not self.canvas.roi_state.apply():
            return
        self.canvas.set_draw_mode(False)
        self._publish_roi_zones()
        self._refresh_roi_controls()

    def _refresh_roi_controls(self):
        state = self.canvas.roi_state
        dirty = state.dirty
        self.apply_roi_button.setEnabled(dirty)
        self.apply_roi_button.setText(
            'Ігнорувати вибрані зони •' if dirty else 'Ігнорувати вибрані зони'
        )
        self.apply_roi_button.setStyleSheet(
            'QPushButton#applyRoiButton { background: #ffd34d; color: #18202e; font-weight: 700; }'
            if dirty
            else ''
        )
        if self.canvas.draw_mode:
            message = 'ROI: редагування увімкнено'
        elif dirty:
            message = 'ROI: є незастосовані зміни'
        else:
            message = 'ROI: активних зон {}'.format(len(state.committed))
        self.roi_status_label.setText(message)

    def _stop_source(self):
        self._discard_pending_model_settings()
        if self.worker is not None and self.worker.isRunning():
            self.worker.request('stop')
            self.status_chip.setText(S.CHIP_STOPPING)

    def _worker_finished(self, finished_worker=None):
        if finished_worker is not None and finished_worker is not self.worker:
            return
        self._stop_display_scaler()
        self.canvas.set_stale_text('')
        self._discard_pending_model_settings()
        event_text = self.event_label.text().lower()
        if self._last_error is not None:
            self.status_chip.setText(S.CHIP_ERROR)
        elif 'завершено' in event_text:
            self.status_chip.setText(S.CHIP_COMPLETE)
        elif 'зупинено' in event_text:
            self.status_chip.setText(S.CHIP_STOPPED)
        else:
            self.status_chip.setText(S.CHIP_READY)
        self._set_running_controls(False)
        self.worker_source_type = None
        self.video_record.video_stopped()       # S10 U7: camera-only mode: the ride's video ends with the video
        self.detection_state.reset()
        self.start_detection_button.setText(S.ENABLE_DETECTION)
        self.pause_button.setText(S.PAUSE_VIDEO)

    def _set_running_controls(self, running):
        self._controls_running = running
        self.change_setup_button.setEnabled(not running)
        self.connect_camera_button.setEnabled(not running)
        self.connect_rtsp_button.setEnabled(not running)
        self.open_video_button.setEnabled(not running)
        self.camera_index.setEnabled(not running)
        self.rtsp_url.setEnabled(not running)
        self.stop_source_button.setEnabled(running)
        is_camera = running and self.worker_source_type in ('camera', 'rtsp')
        is_video = running and self.worker_source_type == 'video'
        self.start_detection_button.setEnabled(is_camera)
        self.stop_detection_button.setEnabled(is_camera)
        self.pause_button.setEnabled(is_video)
        self._enable_model_fields()
        self.output_path.setEnabled(not running)
        self.output_browse_button.setEnabled(not running)

    def _enable_model_fields(self):
        """While the video runs only the fields of the shown algorithm can be changed."""
        running = self._controls_running
        algorithm = self.waiting.shown(ALGORITHM)
        fields = {'mog2': (*self._mog2_numeric_fields().values(), self.mog2_detect_shadows),
                  'gsoc': tuple(self._gsoc_fields().values()), 'subsense': tuple(self._subsense_fields().values())}
        used = {id(field) for field in fields.get(algorithm, ())}      # a field may belong to several
        for field in {id(field): field for group in fields.values() for field in group}.values():
            field.setEnabled(not running or id(field) in used)
        if algorithm == 'mog2':
            self.mog2_shadow_value.setEnabled(
                self.mog2_detect_shadows.isChecked()
            )

    def _set_status(self, message):
        from robot.privacy import mask
        message = mask(message)
        self.event_label.setText(message)
        self.live_status.setText(message)
        lowered = message.lower()
        if message == MODEL_PENDING_STATUS:
            return  # parameter feedback; the source state is unchanged
        if 'втрачено' in lowered:
            self.status_chip.setText(S.CHIP_SIGNAL_LOST)
        elif 'завершено' in lowered:
            self.status_chip.setText(S.CHIP_COMPLETE)
        elif 'зупинено' in lowered:
            self.status_chip.setText(S.CHIP_STOPPED)
        elif lowered.startswith('пауза'):
            self.status_chip.setText(S.CHIP_PAUSED)
        elif 'погіршено' in lowered:
            self.status_chip.setText(S.CHIP_SIGNAL_DEGRADED)
        elif (
            lowered.startswith('обробка')
            or 'активна' in lowered
            or message.startswith(('Биті кадри', 'Сигнал відновлено'))
        ):
            self.status_chip.setText(S.CHIP_RUNNING)
        elif 'не показуються' in lowered or 'кадрів немає' in lowered:
            self.status_chip.setText(S.CHIP_SIGNAL_DEGRADED)
        else:
            self.status_chip.setText(S.CHIP_CONNECTED)

    def _show_error(self, message):
        self._last_error = message
        self.status_chip.setText(S.CHIP_ERROR)
        self.event_label.setText(message)
        QMessageBox.critical(self, S.PROCESSING_ERROR, message)

    def _show_alert(self, message):
        LOG.warning('%s', mask_rtsp_text(message))
        self._alert_events += 1
        self.event_label.setText(message)
        self.event_count_label.setText('Подій: {}'.format(self._alert_events))
        self._start_alarm()

    def _alarm_volume(self):
        return max(0, min(100, int(self.settings_values.get('alarm_volume_pct', 100)))) / 100.0

    def _start_alarm(self):
        """Start the alarm, or restart its pattern from the beginning for a new object."""
        self._alarm_active = True
        if self.settings_values.get('alarm_muted', False):
            return                              # the banner and the counter still show the alert
        self._alarm_testing = False
        self._alarm.start(self._alarm_volume())

    def _stop_alarm(self):
        self._alarm_active = False
        self._alarm_testing = False
        self._alarm.stop()

    def _make_alarm_test_row(self):
        row = QWidget()
        row.setObjectName('alarmTestRow')
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addStretch(1)
        self.alarm_test_button = QPushButton('Тест звуку')
        self.alarm_test_button.setToolTip(
            'Програє звук тривоги 2 с з поточною гучністю, навіть коли звук вимкнено. Якщо тихо: '
            'перевірте системну гучність і гучність python.exe у мікшері гучності ОС.')
        self.alarm_test_button.clicked.connect(self._test_alarm)
        layout.addWidget(self.alarm_test_button)
        return row

    def _test_alarm(self):
        backend = self._alarm.start(self._alarm_volume())
        self._alarm_testing = True
        self._set_status('Тест звуку: {}'.format(backend or 'жоден спосіб відтворення не спрацював'))
        self._alarm_test_timer.start()          # a second click restarts the 2 s

    def _end_alarm_test(self):
        if not self._alarm_testing:
            return
        self._alarm_testing = False
        if self._alarm_active and not self.settings_values.get('alarm_muted', False):
            return                              # a real alert is sounding: leave it on
        self._alarm.stop()

    def _confirm_change(self):
        self._stop_alarm()
        self._set_status(S.CHANGE_ACKNOWLEDGED)

    def _screenshots_saved(self, event_number, saved_count):
        if self.session_dir is None:
            return
        session_path = self.session_dir.relative_to(Path(__file__).resolve().parent)
        self.event_label.setText(
            S.SCREENSHOTS_SAVED.format(
                saved_count,
                event_number,
                session_path,
            )
        )

    def _screenshots_dropped(self, total):
        self.screenshot_dropped_label.setText(
            'Пропущено подій: {} (черга запису була повна)'.format(total))
        self.screenshot_dropped_label.show()

    def _show_screenshot_error(self, message):
        self._last_error = message
        self.status_chip.setText(S.CHIP_ERROR)
        self.event_label.setText(message)
        # one dialog per session: a full disk would otherwise stack one per file
        if not getattr(self, '_screenshot_error_shown', False):
            self._screenshot_error_shown = True
            QMessageBox.critical(self, S.SCREENSHOT_ERROR, message)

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
            self.display_fps_chip, S.FPS.format(self._display_fps)
        )

    def _stop_display_scaler(self):
        scaler, self._display_scaler = getattr(self, '_display_scaler', None), None
        if scaler is not None:
            scaler.stop()

    def _update_display_target(self):
        scaler = getattr(self, '_display_scaler', None)
        if scaler is not None:
            ratio = self.canvas.devicePixelRatioF()
            scaler.set_target(round(self.canvas.width() * ratio), round(self.canvas.height() * ratio),
                              self.canvas.stretched)

    def _set_network_metric(self, metrics):
        if getattr(self, 'worker_source_type', None) != 'rtsp':
            self.network_label.hide()
            return
        self.network_label.show()
        self.network_label.setText('Мережа: відставання {:.0f} мс · перепідключень {}'.format(
            float(metrics.get('stream_lag_ms', 0.0)),
            int(metrics.get('reconnects', 0)),
        ))
        self.network_label.setToolTip(
            'Відставання потоку від його міток часу: {:.0f} мс. Перепідключень: {}. '
            'Останнє відновлення: {:.1f} с.'.format(
                float(metrics.get('stream_lag_ms', 0.0)),
                int(metrics.get('reconnects', 0)),
                float(metrics.get('last_recover_s', 0.0)),
            ))

    def _update_stale_indicator(self, now):
        """Live sources: 'немає сигналу N с' once no new frame came for the stall timeout."""
        stall_s = float(self.settings_values.get('rtsp_stall_timeout_ms', 2000)) / 1000.0
        last = getattr(self, '_last_new_frame_at', None)
        worker = getattr(self, 'worker', None)
        state_text = ''
        if worker is not None and self.worker_source_type == 'rtsp':
            state_text = worker.video_state_text()
        text = '' if last is None else video_overlay_text(now - last, stall_s, state_text)
        self.canvas.set_stale_text(text)
        self.canvas.set_hud_text(self._hud_text(worker, now, last, stall_s))
        # S11 C1: don't show plain "connected" while frames are not actually rendered.
        if (
            worker is not None
            and self.worker_source_type in ('camera', 'rtsp')
            and getattr(self, '_last_frame_shown_at', None) is None
            and not getattr(self, '_frame_display_error', None)
            and last is not None
        ):
            waited = max(0.0, now - last)
            if waited >= stall_s:
                self._set_status('підключено, кадрів немає {:.0f} с'.format(waited))

    def _hud_text(self, worker, now, last, stall_s):
        """The plate of the detector's camera; '' when its check mark is off."""
        if worker is None or self.worker_source_type != 'rtsp' or not self._detector_camera().shows_data:
            return ''
        return self._plate_text(self._detector_camera(), worker, now, last is not None and now - last >= stall_s,
                                getattr(self, '_show_stream_label', False))

    def _plate_text(self, camera, worker, now, stalled, stream_label=None):
        """S15 V4: the plate of any camera."""
        if not camera.shows_data:
            return ''
        pair = worker_hud_state(worker, 'камера {}'.format(camera.name))
        if pair is None:                                # no state (stand-ins, a worker being replaced)
            return ''
        with_label = camera.has_both() if stream_label is None else stream_label
        stream = STREAM_LABELS.get(getattr(worker, 'stream', 'hd'), '') if with_label else ''
        plate = self._video_plates.setdefault(camera.name, VideoPlate())
        return plate.text(worker, now, stream, stalled, camera.transport == 'srt', pair)

    def _data_shown_for(self, name):
        """For the camera's menu: (on, tooltip); None for a camera of no profile."""
        camera = self.cameras.setup.get(name)
        if camera is None:
            return None
        backend = self._check_options().get('capture_backend') or 'pyav'
        return camera.shows_data, MENU_TIP + (FFMPEG_TIP if backend == 'ffmpeg' else '')

    def _camera_menu_data(self, name, on):
        if self.cameras.set_show_data(name, on):
            self.ip_page.camera_editor.set_show_data(name, on)

    def _old_kbps_switch(self):
        """The check box «Показувати кбіт/с на відео» is gone (S15 V4): «ні» hides the main camera's plate, once."""
        if not self.settings_store.contains(HUD_KBPS_KEY) or self.cameras.setup.main() is None:
            return
        if str(self.settings_store.value(HUD_KBPS_KEY)).lower() == 'false':
            if not self.cameras.set_show_data(self.cameras.setup.main().name, False):
                return                                  # not saved: asked again the next time
        self.settings_store.remove(HUD_KBPS_KEY)

    def _set_latency_labels(self, display, metrics):
        captured_at = float(display.get('captured_at', 0.0))
        display_ms = (
            max(0.0, (time.perf_counter() - captured_at) * 1000.0)
            if captured_at > 0
            else 0.0
        )
        alert_ms = float(metrics.get('alert_latency_ms', 0.0))
        self._set_metric_text(
            self.display_latency_label, S.MS.format(display_ms)
        )
        self._set_metric_text(
            self.latency_label, S.MS.format(alert_ms)
        )
        self._set_metric_text(
            self.dropped_frames_label,
            '{}'.format(int(metrics.get('dropped_frames', 0))),
        )
        self._set_metric_text(
            self.corrupted_frames_label,
            _compact_count(int(metrics.get('corrupted_frames', 0))),
        )
        self._set_network_metric(metrics)
        stride = int(metrics.get('analysis_stride', 1) or 1)
        fps_text = S.FPS.format(float(metrics.get('processing_fps', 0.0)))
        self._set_metric_text(
            self.processing_fps_label,
            fps_text if stride <= 1 else S.FPS_STRIDE.format(stride, float(metrics.get('processing_fps', 0.0))),
        )
        if 'analysis_fps' in metrics:
            self.processing_fps_label.setToolTip(
                '{}. Аналізується {} кадр ({:.1f} к/с); трек без оновлень тримається {:.1f} с.'.format(
                    fps_text,
                    'кожен' if stride <= 1 else 'кожен {}-й'.format(stride),
                    float(metrics['analysis_fps']),
                    float(metrics.get('max_age_s', 0.0)),
                ) if 'max_age_s' in metrics else '{}. Аналізується кожен кадр ({:.1f} к/с).'.format(
                    fps_text, float(metrics['analysis_fps']))
            )
        gaps = metrics.get('box_gaps') or {}
        self.box_gaps_label.setToolTip(box_gap_totals(gaps))
        self._set_metric_text(self.box_gaps_label, S.BOX_GAPS.format(
            sum(count for count, _s in gaps.values()), sum(s for _c, s in gaps.values())) if gaps else '0')
        shadows = metrics.get('shadows') or (0, 0)
        self.shadows_label.setToolTip('\n'.join((shadow_totals_text(shadows), cleaned_text(metrics.get('cleaned')),
                                                 held_total_text(metrics.get('held')))))
        self._set_metric_text(self.shadows_label, _compact_count(shadows[0]))
        timings = metrics.get('stage_timings') or {}
        shown = [
            '{}={:.2f}'.format(stage, value)
            for stage, value in list(timings.items())[:3]
        ]
        extra = max(0, len(timings) - len(shown))
        stage_text = ', '.join(shown)
        if extra:
            stage_text += ' +{}'.format(extra)
        self._set_metric_text(self.stage_timing_label, stage_text or '—')
        # S10 U8: the Детектор tab's table: one sample per detector result (the same result shows on many frames)
        if timings and timings != getattr(self, '_last_stage_timings', None):
            self._last_stage_timings = dict(timings)
            if getattr(self, '_stage_algorithm', None) != self.selected_algorithm:
                self._stage_algorithm = self.selected_algorithm      # another algorithm: its own p95 and budget
                self.stage_table.reset()
            self.stage_table.update_metrics(timings, self.selected_algorithm)

    def _apply_frame_info(self, info):
        camera = self.worker_source_type in ('camera', 'rtsp')
        seen = state_of_detection(info['state'])
        shown = self.detection_state.seen(seen) if seen is not None else None
        if seen is None or shown is not None:                    # S16 B1: a frame from before the click says nothing
            self.live_status.setText(info['state'])
        if shown is not None and (camera or shown != detection_state.OFF):
            self._show_detection(shown)
        if info['state'].startswith(STATE_WARMING_UP) and shown is not None:
            self.status_chip.setText(S.CHIP_WARMING_UP)
        elif info['state'] == STATE_DETECTING and shown is not None:
            self.status_chip.setText(S.CHIP_DETECTING)
        else:
            self.status_chip.setText(S.CHIP_LIVE if camera else S.CHIP_PROCESSING)
        self._set_metric_text(self.fps_chip, S.FPS.format(info['fps']))
        min_speed = minimum_confirmed_speed_bodies_per_second(
            self._settings_snapshot(), info.get('source_fps', REFERENCE_FPS)
        )
        self._set_metric_text(
            self.min_move_label, S.BODY_SPEED.format(min_speed)
        )
        processing_size = info.get('processing_size')
        if processing_size is not None:
            self._set_metric_text(
                self.processing_size_label,
                S.PROCESSING_SIZE.format(processing_size[0], processing_size[1]),
            )
        if not info.get('corrupted'):
            # A skipped frame has no blobs of its own; keep the last count.
            self.region_count.setText(regions_text(info['nblobs']))
        if info['total_frames']:
            self.frame_label.setText(
                S.FRAME_OF.format(info['frame_index'], info['total_frames'])
            )
        else:
            self.frame_label.setText(S.FRAME.format(info['frame_index']))
        metrics = info.get('metrics')
        if metrics is not None:
            self._set_latency_labels(
                {'captured_at': metrics.get('captured_at', 0.0)}, metrics
            )
        active_ids = list(info.get('active_ids', []))
        if active_ids:
            banner_text = S.NEW_OBJECT_BANNER.format(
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
            self.alert_banner.setText(S.MONITORING_NO_CHANGE)
            self.alert_banner.setProperty('alert', False)
            self.alert_banner.style().unpolish(self.alert_banner)
            self.alert_banner.style().polish(self.alert_banner)
        if info['artifact_suspicious']:
            self.event_label.setText('Різкий кадр · оновлення фону затримано')

    def active_alert_text(self):
        return self.alert_banner.text() if self.alert_banner.property('alert') else ''

    def video_delay_ms(self):
        """The delay of the detector camera's picture, None when it is not known."""
        worker = self.worker
        if worker is None or not worker.isRunning() or self.worker_source_type != 'rtsp':
            return None
        pair = worker_hud_state(worker, 'детектор')
        if pair is None or pair[0] not in ('ok', 'catchup'):
            return None
        return worker.take_metrics().get('stream_lag_ms')

    @staticmethod
    def _tile_state(worker):
        if worker is None or not worker.isRunning():
            return 'відео вимкнено'
        pair = worker_hud_state(worker, '')
        return '' if pair is None or pair[0] == 'ok' else str(pair[1]).strip(' ·:')

    def _sync_tile_labels(self):
        """S13 U1: the alert and the ROI help lie over the detector camera's picture."""
        for tile in self.ip_page.cameras_view.tiles.values():
            extra = self.cameras.extras.get(tile.name)
            detector = tile.canvas is self.canvas
            state = self._tile_state(self.worker if detector else extra.worker if extra is not None else None)
            if detector:
                state = ' · '.join(text for text in (state or self.event_label.text(), self.event_count_label.text()) if text)
            if state != tile.state:
                tile.set_info(state=state)
            if detector:
                tile.set_alert('' if self.driving.active else self.active_alert_text())
                tile.set_hint(ROI_HINT_IP if self.canvas.draw_mode else '')

    def _refresh_frame(self):
        self._alarm.tick()                      # repeats the beep, when that is the only way to sound
        self._sync_tile_labels()
        worker = self.worker
        if worker is None or not worker.isRunning():
            return

        if self.worker_source_type in ('camera', 'rtsp'):
            scaler = getattr(self, '_display_scaler', None)
            if scaler is not None:
                self._update_display_target()        # also follows a move to a screen with another DPI
            display = scaler.take() if scaler is not None else worker.take_display_frame()
            now = time.perf_counter()
            if display is not None and display['sequence'] != self._last_display_sequence:
                self._last_new_frame_at = now
                self._last_display_sequence = display['sequence']
                overlay = worker.take_overlay()
                age = max(
                    0,
                    display['sequence'] - int(overlay.get('sequence', display['sequence'])),
                )
                try:
                    self.canvas.set_frame(
                        display['frame'],
                        overlay_boxes=overlay.get('boxes', []),
                        overlay_age=age,
                        corrupted=(
                            overlay.get('corrupted', False)
                            and 0
                            <= display['sequence']
                            - int(overlay.get('corrupted_sequence', display['sequence']))
                            <= 1
                        ),
                        source_size=display.get('source_size'),
                        pixel_aspect=display.get('pixel_aspect', (1, 1)),
                    )
                except Exception as err:   # S11 C1: never leave a black canvas with a "connected" status
                    _log_rate_limited('frame-display', 'Frame display failed: %s', err)
                    self._frame_display_error = str(err)
                    self._set_status('підключено, кадри надходять, але не показуються: {}'.format(err))
                else:
                    self._frame_display_error = None
                    self._last_frame_shown_at = now
                    self._update_display_fps()
                    self._set_latency_labels(display, worker.take_metrics())
            self._update_stale_indicator(now)

        latest = worker.take_latest_frame()
        if latest is None or latest['sequence'] == self.last_frame_sequence:
            return
        self.last_frame_sequence = latest['sequence']
        if self.worker_source_type not in ('camera', 'rtsp'):
            # video files: the boxes published with this very frame; a corrupted frame has
            # none of its own and keeps the last ones, as in live mode
            if 'overlay_boxes' in latest['info']:
                self._file_overlay_boxes = latest['info']['overlay_boxes']
            self.canvas.set_frame(
                latest['frame'],
                overlay_boxes=self._file_overlay_boxes,
                corrupted=latest['info'].get('corrupted', False),
            )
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
            QCheckBox::indicator, QAbstractItemView::indicator, QGroupBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 4px;
                border: 1px solid #aec9e7;
                background: #17273e;
            }
            QCheckBox::indicator:checked, QAbstractItemView::indicator:checked, QGroupBox::indicator:checked {
                background: #74dbba;
                border-color: #a7f1d7;
                image: url("@check@");
            }
            QCheckBox::indicator:indeterminate, QAbstractItemView::indicator:indeterminate {
                background: #ffd34d;
            }
            QCheckBox:disabled { color: #92a3ba; }
            QCheckBox::indicator:disabled, QAbstractItemView::indicator:disabled, QGroupBox::indicator:disabled {
                border-color: #64748b;
                background: #263448;
            }
            QCheckBox::indicator:disabled:checked, QAbstractItemView::indicator:disabled:checked,
            QGroupBox::indicator:disabled:checked {
                background: #8293a9;
                image: url("@check@");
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
            """.replace('@check@', (Path(__file__).resolve().parent / 'assets' / 'check.svg').as_posix())
        )

    def closeEvent(self, event):
        if not self._waiting_resolved(running=False):
            event.ignore()
            return
        self._stop_display_scaler()
        self._discard_pending_model_settings()
        self.settings_store.sync()
        if self.worker is not None and self.worker.isRunning():
            self.worker.request('stop')
            if not self.worker.wait(2500):
                QMessageBox.warning(
                    self,
                    S.STOPPING_SOURCE_TITLE,
                    S.STOPPING_SOURCE,
                )
                event.ignore()
                return
        for worker in list(self._retired_workers):   # captures the detector left: a running QThread must not be destroyed
            if not worker.wait(2500):
                QMessageBox.warning(self, S.STOPPING_SOURCE_TITLE, S.STOPPING_SOURCE)
                event.ignore()
                return
        if self.screenshot_writer is not None and self.screenshot_writer.isRunning():
            if not self.screenshot_writer.stop_saving():
                QMessageBox.warning(
                    self,
                    S.SAVING_SCREENSHOTS_TITLE,
                    S.SAVING_SCREENSHOTS,
                )
                event.ignore()
                return
        self._stop_alarm()                      # only once the window really closes
        # keyboard STOP (Space, Pause) stays until the window really closes: a cancelled close keeps it
        # every child process and thread below ends in a bounded time: closing never hangs
        self.video_record.shutdown()
        self.events_gallery.shutdown()
        self.ip_page.journal_tab.runs.shutdown()  # «Звіт поїздки»
        self.service_page.shutdown()
        self.video_check_page.shutdown()
        self.robot_ui.disconnect()
        self.robot_pages.shutdown()
        self.cameras.stop_all()
        self.driving.leave()                   # before the camera windows close: leaving would open them again
        self.ip_page.cameras_view.close_windows()
        self._unregister_global_hotkey()
        self.ip_page.close_filters()
        self.driving.shutdown()
        self.action_bindings.shutdown()
        # a closed window does no more work: its timers stop (they kept running in every closed test window)
        for timer in (self.refresh_timer, self.top_bar_timer, self._model_apply_timer, self._alarm_test_timer):
            timer.stop()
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
    parser.add_argument('-nl', '--no-loop', action='store_true', help='process a video once')
    parser.add_argument('--rtsp', metavar='URL', help='open an RTSP stream (like the start form)')
    parser.add_argument('--transport', choices=('tcp', 'udp'),
                        help='RTSP transport for --rtsp, used strictly (default: the saved choice)')
    parser.add_argument('--weak-link', action='store_true',
                        help="S7: «слабкий зв'язок» for this session: open --sub-url instead of --rtsp, "
                             'detector at its native size')
    parser.add_argument('--sub-url', metavar='URL', help="the camera's sub-stream URL for --weak-link")
    return parser.parse_args(argv)


def check_arguments(args):
    if args.weak_link and not (args.rtsp and args.sub_url):
        raise SystemExit('--weak-link needs --rtsp and --sub-url (no fall back to the main stream).')
    if args.sub_url and not is_valid_rtsp_url(args.sub_url):
        raise SystemExit('--sub-url must be an rtsp:// or rtsps:// URL.')


def main(argv=None):
    args = parse_arguments(sys.argv[1:] if argv is None else argv)
    check_arguments(args)
    if sum((bool(args.input), args.webcam is not None, bool(args.rtsp))) > 1:
        raise SystemExit('Choose one source: a video file, a webcam or an RTSP URL.')
    if args.transport and not args.rtsp:
        raise SystemExit('--transport applies only to --rtsp.')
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
            S.SESSION_DIR_FAILED.format(exc)
        ) from exc
    window = MainWindow(args, session_dir)
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
