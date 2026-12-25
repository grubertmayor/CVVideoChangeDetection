"""«Записати приклад» (S15 R): what the detector saw, for a repeat on another PC.

    recorder = SampleRecorder(on_done=print)
    recorder.add(frame, seconds, result, settings)   # detector thread, every analysed frame; copies and returns
    recorder.save()                                  # any thread: the last BEFORE_S and the next AFTER_S go to a folder
    recorder.close()                                 # the video ends: an unfinished sample keeps what it has

The frames are those the detector gets (its size, after the stabilisation, without boxes), JPEG quality 90, encoded on an
own thread. Until ``save`` they stay in memory, at most MAX_BYTES; nothing is written to the disk. The folder
``logs/samples/<date_time>/`` (git-ignored, never sent anywhere) gets the pictures and ``sample.json``: the time and the
boxes of every frame and the detector's settings; no addresses, no passwords.

    python -m tools.track_bench --sample <folder>    # plays it: alerts and boxes, then and now
"""

import json
import logging
import os
import queue
import threading
import time
from collections import deque
from pathlib import Path

import cv2

from params import PARAM_SPECS

LOG = logging.getLogger(__name__)
BEFORE_S, AFTER_S = 20.0, 10.0
MAX_BYTES = 60 * 1024 * 1024
QUALITY = 90
WAITING = 16                                     # frames not encoded yet; more than that are left out, the detector never waits
SAMPLE_FILE = 'sample.json'
KEPT_SETTINGS = ('tracker_type', 'processing_max_dimension', '_capture_fps')


def samples_folder():
    runs = os.environ.get('FRAMEGUARD_RUNS_DIR')
    return Path(runs) / 'samples' if runs else Path(__file__).resolve().parent / 'logs' / 'samples'


def plain_settings(settings):
    """Only the detector's own numbers and choices: no address or password can be among them."""
    return {key: value for key, value in settings.items()
            if (key in PARAM_SPECS or key in KEPT_SETTINGS) and isinstance(value, (bool, int, float, str))}


class SampleRecorder:
    def __init__(self, folder=None, on_done=None, max_bytes=MAX_BYTES):
        self.folder = Path(folder) if folder else samples_folder()
        self.on_done = on_done or (lambda folder, frames, error: None)
        self.max_bytes = max_bytes
        self.left_out = 0                        # frames the encoder had no time for
        self._queue = queue.Queue()
        self._thread = None
        self._lock = threading.Lock()
        self._asked = False
        self._kept = deque()                     # (jpeg, record): only the encoder thread touches these
        self._bytes = 0
        self._sample = None

    @property
    def busy(self):
        """A sample is being recorded."""
        with self._lock:
            return self._asked

    def add(self, frame, seconds, result, settings, algorithm='', zones=()):
        if self._queue.qsize() >= WAITING:
            self.left_out += 1
            return
        record = {'t': round(float(seconds), 4), 'learning': bool(result.get('calibrating')),
                  'detection': bool(result.get('detection_enabled', True)),
                  'boxes': [[int(number)] + [int(v) for v in box[:4]] for number, box in zip(
                      result.get('confirmed_ids') or (), result.get('confirmed_boxes') or ())],
                  'new': [int(number) for number in result.get('new_tracks') or ()]}
        self._start()
        self._queue.put(('frame', frame, record, settings, algorithm, [list(zone) for zone in zones or ()]))

    def save(self):
        """Begin a sample; False when one is being recorded or there is no frame yet."""
        with self._lock:
            if self._asked or self._thread is None:
                return False
            self._asked = True
        self._queue.put(('save',))
        return True

    def close(self, timeout=5.0):
        thread, self._thread = self._thread, None
        if thread is not None:
            self._queue.put(None)
            thread.join(timeout)

    # -- the encoder thread -----------------------------------------------------------------------------------
    def _start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, name='sample-recorder', daemon=True)
            self._thread.start()

    def _work(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    if self._sample is not None:
                        self._finish()
                    return
                if item[0] == 'save':
                    self._begin()
                else:
                    self._frame(*item[1:])
            except Exception as error:           # a full disk must not stop the detector or the next sample
                LOG.warning('sample not recorded: %s', error)
                self._finish(error)

    def _frame(self, frame, record, settings, algorithm, zones):
        done, jpeg = cv2.imencode('.jpg', frame, (cv2.IMWRITE_JPEG_QUALITY, QUALITY))
        if not done:
            raise OSError('JPEG')
        self._facts = {'settings': plain_settings(settings), 'algorithm': algorithm, 'zones': zones,
                       'size': [int(frame.shape[1]), int(frame.shape[0])]}
        self._kept.append((jpeg.tobytes(), record))
        self._bytes += len(self._kept[-1][0])
        if self._sample is not None:
            if self._sample['pressed_at'] is None:           # pressed before any frame was kept
                self._sample['pressed_at'] = record['t']
            self._write_kept()
            if not 0 <= record['t'] - self._sample['pressed_at'] < AFTER_S:
                self._finish()
            return
        while self._kept and (self._bytes > self.max_bytes or not 0 <= record['t'] - self._kept[0][1]['t'] <= BEFORE_S):
            self._bytes -= len(self._kept.popleft()[0])

    def _begin(self):
        stamp = time.strftime('%Y-%m-%d_%H-%M-%S')
        folder = next(path for path in (self.folder / (stamp + end) for end in [''] + ['_%d' % n for n in range(2, 100)])
                      if not path.exists())
        folder.mkdir(parents=True)
        self._sample = {'folder': folder, 'frames': [], 'pressed_at': self._kept[-1][1]['t'] if self._kept else None}
        self._write_kept()

    def _write_kept(self):
        while self._kept:
            jpeg, record = self._kept.popleft()
            name = '{:05d}.jpg'.format(len(self._sample['frames']))
            (self._sample['folder'] / name).write_bytes(jpeg)
            self._sample['frames'].append(dict(file=name, **record))
        self._bytes = 0

    def _finish(self, error=None):
        sample, self._sample = self._sample, None
        with self._lock:
            asked, self._asked = self._asked, False
        if sample is None and not asked:
            return
        folder, frames = (sample['folder'], sample['frames']) if sample else (None, [])
        if sample is not None:
            try:
                (folder / SAMPLE_FILE).write_text(json.dumps(
                    dict(self._facts, version=1, pressed_at=sample['pressed_at'], frames=frames), ensure_ascii=False,
                    indent=1), encoding='utf-8')
            except OSError as problem:
                error = error or problem
        self.on_done(str(folder or self.folder), len(frames), str(error or ''))


def load(folder):
    """(what sample.json holds, a generator of (picture, its record))."""
    folder = Path(folder)
    sample = json.loads((folder / SAMPLE_FILE).read_text(encoding='utf-8'))

    def frames():
        for record in sample['frames']:
            picture = cv2.imread(str(folder / Path(record['file']).name))
            if picture is not None:
                yield picture, record
    return sample, frames()
