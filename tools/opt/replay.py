"""Two-level evaluation (B3): record foreground masks once, replay them.

The background model is the expensive part.  For one (algorithm, model
parameter set, clip) the masks the model returns are recorded; every
post-model parameter set (morphology, blob merge and filters, tracker,
motion confirmation, warm-up length) then replays those masks through the
real processor with a stand-in model.  Everything except model.apply()
runs for real, including exposure-guard resets: a reset creates a new
stand-in that continues the same mask stream, exactly as the recorded run
created a new model at that frame.

Replay is exact only when the model saw the same input, so keys that change
the mask (model_keys()) must equal the recorded ones; replay_run() checks it
when given the recorded settings.  Use deterministic mode (one OpenCV
thread) for GSOC, and the eval rand() reseed for SuBSENSE.
"""

import contextlib
from dataclasses import dataclass, field
from unittest import mock

import cv2

import frame_processor
from params import PARAM_SPECS, PIPELINE_ORDER
from tools.eval_events import create_processor

MODEL_SECTION = PIPELINE_ORDER[6]
EXPOSURE_SECTION = PIPELINE_ORDER[4]
_FACTORIES = {
    'mog2': (cv2, 'createBackgroundSubtractorMOG2'),
    'gsoc': (cv2.bgsegm, 'createBackgroundSubtractorGSOC'),
    'subsense': (frame_processor, 'create_subsense_model'),
}


def model_keys(algorithm):
    """Keys whose value changes the masks the model produces."""
    keys = {'preprocessing_blur_size', 'processing_max_dimension'}
    for key, spec in PARAM_SPECS.items():
        if spec.section == MODEL_SECTION and spec.algorithm == algorithm:
            keys.add(key)
        elif spec.section == EXPOSURE_SECTION:
            keys.add(key)  # guard resets restart the model
    return keys


class ReplayError(RuntimeError):
    """Frames and recorded masks do not line up."""


@dataclass
class Recording:
    algorithm: str
    settings: dict
    masks: list = field(default_factory=list)


class _RecordingModel:
    """Delegates to the real model; a failed apply is recorded as None."""

    def __init__(self, model, sink):
        self._model = model
        self._sink = sink

    def apply(self, *args, **kwargs):
        try:
            mask = self._model.apply(*args, **kwargs)
        except Exception:
            self._sink.append(None)
            raise
        self._sink.append(mask.copy())
        return mask

    def __getattr__(self, name):
        return getattr(self._model, name)


class _Stream:
    def __init__(self, masks):
        self.masks = masks
        self.index = 0
        self.overrun = False

    def next(self):
        if self.index >= len(self.masks):
            # Processors catch model errors, so remember the overrun too.
            self.overrun = True
            raise ReplayError('replay ran past the recorded masks')
        mask = self.masks[self.index]
        self.index += 1
        return mask


class _ReplayModel:
    def __init__(self, stream):
        self._stream = stream

    def apply(self, *args, **kwargs):
        mask = self._stream.next()
        if mask is None:
            raise RuntimeError('the recorded model failed on this frame')
        return mask.copy()

    def __getattr__(self, name):
        if name.startswith('set'):
            return lambda *args, **kwargs: None  # model parameters are baked in
        raise AttributeError(name)


@contextlib.contextmanager
def recording(algorithm, sink):
    owner, name = _FACTORIES[algorithm]
    real = getattr(owner, name)
    with mock.patch.object(owner, name, lambda *a, **k: _RecordingModel(real(*a, **k), sink)):
        yield


def _check_consumed(stream):
    if stream.overrun:
        raise ReplayError('more model calls than recorded masks')
    if stream.index != len(stream.masks):
        raise ReplayError('{} recorded masks left unused'.format(len(stream.masks) - stream.index))


@contextlib.contextmanager
def replaying(algorithm, masks):
    owner, name = _FACTORIES[algorithm]
    stream = _Stream(masks)
    with mock.patch.object(owner, name, lambda *a, **k: _ReplayModel(stream)):
        yield stream
    _check_consumed(stream)


def replay_processor(algorithm, settings, masks, tracker='simple'):
    """(processor, check): a processor whose model replays ``masks``, for
    running several processors in lockstep.  Call check() after the last
    frame: it raises ReplayError unless every mask was used exactly once by
    the model created here (a processor that recreated its model would run a
    real one)."""
    owner, name = _FACTORIES[algorithm]
    stream = _Stream(masks)
    with mock.patch.object(owner, name, lambda *a, **k: _ReplayModel(stream)):
        processor = create_processor(algorithm, tracker, settings)
    model = processor._model

    def check():
        if processor._model is not model or not isinstance(model, _ReplayModel):
            raise ReplayError('the processor recreated its model during replay')
        _check_consumed(stream)
    return processor, check


def _trace(processor, result):
    blobs = tuple((b.minX, b.minY, b.maxX, b.maxY, b.area) for b in processor.blobs)
    return (
        blobs,
        tuple(tuple(int(v) for v in box[:4]) for box in result.get('confirmed_boxes') or ()),
        tuple(result.get('active_ids') or ()),
        tuple(result.get('new_tracks') or ()),
    )


def run_direct(algorithm, settings, frames, tracker=None):
    """Per-frame trace of a normal run (frames are copied, never modified)."""
    tracker = tracker or settings.get('tracker_type', 'simple')
    processor = create_processor(algorithm, tracker, settings)
    trace = []
    for number, frame in enumerate(frames, start=1):
        result = processor.process_frame(frame.copy(), frame_idx=number)
        trace.append(_trace(processor, result))
    return trace


def record_run(algorithm, settings, frames, tracker=None):
    """(trace, Recording): a normal run that also keeps every model mask."""
    result = Recording(algorithm, dict(settings))
    with recording(algorithm, result.masks):
        trace = run_direct(algorithm, settings, frames, tracker)
    return trace, result


def replay_run(algorithm, settings, frames, recorded, tracker=None):
    """Trace of a run whose model returns the recorded masks.

    Raises ValueError when a model key differs from the recording and
    ReplayError when frames and masks do not line up.
    """
    if recorded.algorithm != algorithm:
        raise ValueError('recorded with {}, replayed with {}'.format(recorded.algorithm, algorithm))
    changed = sorted(
        key for key in model_keys(algorithm)
        if settings.get(key) != recorded.settings.get(key)
    )
    if changed:
        raise ValueError('model keys differ from the recording: {}'.format(changed))
    with replaying(algorithm, recorded.masks):
        trace = run_direct(algorithm, settings, frames, tracker)
    return trace
