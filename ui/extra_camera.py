"""S10 U3: an extra camera of the IP window: its own capture (display only, no detector) on its own canvas.

The classes of app.py come in as factories, so this module needs no import of app:

    extra = ExtraCamera(camera, url, transport, make_worker, make_canvas, make_scaler)
    extra.start(); extra.switch(url, 'hd'); extra.stop()

S10 U3 review: a capture repeats its error on every reopen; the journal gets one line per state change (a new kind
of error, or the video back) with how many times the previous error came (numbers in it ignored: «спроба 3»).
"""
import logging
import re
import time

from PySide6.QtCore import QTimer

from robot.cameras import STREAMS

log = logging.getLogger(__name__)
REFRESH_MS = 40                 # 25 Hz is enough for a side tile; the detector camera keeps its 16 ms
STALL_S = 2.0
_STOPPING = set()               # captures asked to stop that have not ended yet


class ExtraCamera:
    def __init__(self, camera, url, transport, make_worker, make_canvas, make_scaler, state_text=None,
                 on_error=None, plate_text=None):
        self.camera = camera
        self.url = url
        self.transport = transport
        self.stream = camera.url_role
        self.canvas = make_canvas()
        self.canvas.roi_allowed = False          # double-click edits ROI only on the detector camera
        self.canvas.setMinimumSize(1, 1)            # the tile gives the size (S13 U2)
        self._make_worker = make_worker
        self._make_scaler = make_scaler
        self._state_text = state_text or (lambda _worker: '')   # worker -> '' when the video is fine
        # S15 V4: (camera, worker, now, stalled) -> the plate, '' when it is switched off
        self._plate_text = plate_text or (lambda _camera, _worker, _now, _stalled: '')
        self._on_error = on_error or (lambda _text: None)         # the capture's error, for the journal
        self.worker = None
        self.scaler = None
        self._ending = None                 # a capture asked to end by retire() that still runs
        self._last_sequence = 0
        self._last_frame_at = None
        self.timer = QTimer()
        self.timer.timeout.connect(self.refresh)
        self.errors = []
        self._error_kind = None             # the error of the open episode (digits blanked), None = video fine
        self._error_text = None
        self._error_count = 0

    @property
    def name(self):
        return self.camera.name

    def start(self):
        if self.worker is not None:
            return
        worker = self._make_worker(self.url, self.transport)
        worker.display_only = True
        worker.stream = self.stream
        worker.native_processing = self.stream == 'sd'
        worker.camera_name = self.camera.name
        worker.errorOccurred.connect(self._error)
        self.worker = worker
        self.scaler = self._make_scaler(worker.take_display_frame)
        self._last_frame_at = time.perf_counter()
        worker.start()
        self.timer.start(REFRESH_MS)

    def _error(self, text):
        self.errors.append(text)
        kind = re.sub(r'\d+', '#', str(text))
        if kind == self._error_kind:
            self._error_count += 1
            return
        self._close_episode()
        self._error_kind, self._error_text, self._error_count = kind, text, 1
        self._on_error(text)

    def _close_episode(self, recovered=False):
        if self._error_kind is None:
            return
        if self._error_count > 1 or recovered:
            self._on_error('{}«{}» — разів: {}'.format('відео відновилось; ' if recovered else '',
                                                       self._error_text, self._error_count))
        self._error_kind, self._error_text, self._error_count = None, None, 0

    def _recovered(self):
        """Frames again after an error: the episode closes with its count."""
        self._close_episode(recovered=True)

    def switch(self, url, stream):
        """The other stream of this camera: the same worker reopens (one stream at a time)."""
        if stream not in STREAMS:
            raise ValueError(stream)
        self.url, self.stream = url, stream
        if self.worker is not None:
            self.worker.switch_stream(url, stream)

    def reconnect(self):
        if self.worker is not None:
            self.worker.switch_stream(self.url, self.stream)

    def refresh(self):
        worker, scaler = self.worker, self.scaler
        if worker is None:
            return
        ratio = self.canvas.devicePixelRatioF()
        scaler.set_target(round(self.canvas.width() * ratio), round(self.canvas.height() * ratio),
                          getattr(self.canvas, 'stretched', False))
        display = scaler.take()
        now = time.perf_counter()
        if display is not None and display['sequence'] != self._last_sequence:
            self._last_sequence = display['sequence']
            self._last_frame_at = now
            if self._error_kind is not None:
                self._recovered()
            self.canvas.set_frame(display['frame'], source_size=display.get('source_size'),
                                  pixel_aspect=display.get('pixel_aspect', (1, 1)))
        state = self._state_text(worker)
        stalled = self._last_frame_at is not None and now - self._last_frame_at >= STALL_S
        if not state and stalled:
            state = 'немає сигналу {} с'.format(int(now - self._last_frame_at))
        self.canvas.set_stale_text(state)
        self.canvas.set_hud_text(self._plate_text(self.camera, worker, now, stalled))

    def retire(self):
        """Ask the capture to end without waiting for it; the worker while it still runs, else None (S13 A3)."""
        self.timer.stop()
        self.canvas.set_hud_text('')             # no numbers of a stream that has ended
        worker, scaler = self.worker, self.scaler
        self.worker = self.scaler = None
        if scaler is not None:
            scaler.stop()
        if worker is not None:
            worker.request('stop')
            self._ending = worker
        if self._ending is not None and not self._ending.isRunning():
            self._ending = None
        return self._ending

    def stop(self, timeout=5.0):
        self.timer.stop()
        self.canvas.set_hud_text('')
        worker, scaler = self.worker, self.scaler
        self.worker = self.scaler = None
        if scaler is not None:
            scaler.stop()
        if worker is not None:
            worker.request('stop')
            if not worker.wait(int(timeout * 1000)):
                # kept referenced until it ends: a QThread destroyed while running aborts the process
                _STOPPING.add(worker)
                worker.finished.connect(lambda: _STOPPING.discard(worker))
                log.warning('Extra camera %s: the capture did not stop in %.0f s', self.camera.name, timeout)
                return False
        return True
