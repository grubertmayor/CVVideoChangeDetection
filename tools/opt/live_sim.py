"""--live-sim: run a clip as a live camera through the app's reader path.

PacedCapture releases decoded frames at the clip FPS in wall-clock time
(like an RTSP camera); app.LatestFrameReader grabs them on its own thread
and drops stale frames; the processing loop takes the latest frame like
CaptureWorker does.  Reported: processing time per processed frame, the
share of dropped frames and capture-to-result latency.
"""

import threading
import time

import cv2

from tools.eval_events import create_processor, make_clip_transform
from tools.opt.evaluate import ClipRun


class PacedCapture:
    """cv2.VideoCapture look-alike that releases frames in real time."""

    def __init__(self, path, fps, max_frames=None):
        self._capture = cv2.VideoCapture(str(path))
        if not self._capture.isOpened():
            raise IOError('cannot open {}'.format(path))
        self._period = 1.0 / float(fps)
        self._next = None
        self._frame = None
        self._lock = threading.Lock()
        self._left = max_frames
        self.finished = threading.Event()

    def grab(self):
        now = time.perf_counter()
        if self._next is None:
            self._next = now
        if now < self._next:
            time.sleep(self._next - now)
        self._next += self._period
        with self._lock:
            ok, frame = self._capture.read()
        if ok and self._left is not None:
            self._left -= 1
            ok = self._left >= 0
        if not ok:
            self.finished.set()
            time.sleep(0.01)
            return False
        self._frame = frame
        return True

    def retrieve(self):
        return self._frame is not None, self._frame

    def release(self):
        with self._lock:
            self._capture.release()


def run_live(row, clips_root, algorithm, tracker, settings, max_seconds=None):
    """(ClipRun with frame numbers = source frame numbers, live stats)."""
    from app import LatestFrameReader      # the app's own reader thread

    path = '{}/{}'.format(clips_root, row['clip'])
    limit = None if max_seconds is None else int(max_seconds * row['fps'])
    capture = PacedCapture(path, row['fps'], limit)
    processor = create_processor(algorithm, tracker, settings)
    transform = make_clip_transform(settings, 0, processor)
    reader = LatestFrameReader(capture, drop_stale=True)
    run = ClipRun(row['clip'])
    latency = []
    sequence = generation = 0
    try:
        while True:
            data = reader.read_latest_detailed(sequence, generation, timeout=0.5)
            generation = data['generation']
            if not data['ret']:
                if capture.finished.is_set():
                    break
                continue
            sequence = data['sequence']
            started = time.perf_counter()
            image = transform(data['frame']) if transform is not None else data['frame']
            if image is not None:
                result = processor.process_frame(image, use_artifact_filter=True, frame_idx=sequence)
                for track_id in sorted(int(i) for i in result.get('new_tracks', [])):
                    box = None
                    for detail in result.get('alert_details') or []:
                        if int(detail.get('id', -1)) == track_id and detail.get('box') is not None:
                            box = tuple(float(v) for v in detail['box'][:4])
                    if box is None:
                        box = (getattr(processor, 'confirmed_tracks', {}) or {}).get(track_id)
                    run.alerts.append((sequence, track_id, None if box is None else tuple(float(v) for v in box[:4])))
                for stage, ms in (result.get('timings') or {}).items():
                    run.stage_ms.setdefault(stage, []).append(float(ms))
            done = time.perf_counter()
            run.frame_ms.append((done - started) * 1000.0)
            latency.append((done - data['captured_at']) * 1000.0)
            run.frames += 1
    finally:
        reader.stop()
        capture.release()
    stats = {
        'processed': run.frames,
        'source_frames': sequence,
        'dropped_share': 1.0 - run.frames / sequence if sequence else 0.0,
        'latency_ms': latency,
    }
    return run, stats
