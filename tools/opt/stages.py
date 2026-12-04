"""Stage-wise optimization: stage definitions and the stage-1 pipeline.

A stage = the keys it searches, the keys it fixes (the previous stage's
result file: its top-3 candidates are the beam passed on), the modules it
disables, its metric and its selection rule.  Results:
tools/opt/results/<stage>_<algorithm>_<preset>.json.

Stages (1 to 3 exist so far): 1) background model + blur;
2) morphology; 3) blob merge and filters; 4) tracker and motion
confirmation; 5) short joint refinement.

Stage 1 evaluates the RAW foreground mask: corruption filter, exposure
guard, stabilizer and ROI off, morphology 0/0, and blob extraction replaced
by a capture of the mask (so blob merge, filters and the tracker see
nothing).  MOG2 shadows (127) are thresholded to background by the
processor as in the app.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from params import default_settings
from tools.eval_events import create_processor
from tools.opt.spaces import load_space
from tools.opt.stage_rule import rank

RESULTS = Path(__file__).resolve().parent / 'results'


@dataclass(frozen=True)
class Stage:
    name: str
    previous: Optional[str]
    searched: Callable[[str], dict]      # algorithm -> {key: dimension}
    disabled: dict                       # settings that switch other modules off
    metric: str
    description: str
    select: Callable = rank              # (candidates, k) -> top k under the stage's rule


def _stage1_space(algorithm):
    """Model keys and blur: the Phase 0 outer space (expensive keys are fixed there)."""
    return dict(load_space(algorithm)['outer'])


STAGE1 = Stage(
    name='stage1', previous=None, searched=_stage1_space,
    disabled={
        'corruption_filter_enabled': False, 'exposure_guard_enabled': False, 'wind_stabilization': False,
        'morph_open_size': 0, 'morph_close_size': 0,
        'subsense_morph_open_size': 0, 'subsense_morph_close_size': 0,
    },
    metric='mask', description='background model + blur, raw foreground mask',
)


MORPH_OPEN = (0, 1, 3, 5, 7)
MORPH_CLOSE = (0, 3, 5, 7, 9, 11, 13)


def morph_params(open_size, close_size):
    """Shared morphology keys (read by every processor) and the legacy SuBSENSE copies."""
    return {'morph_open_size': open_size, 'morph_close_size': close_size,
            'subsense_morph_open_size': open_size, 'subsense_morph_close_size': close_size}


STAGE2 = Stage(
    name='stage2', previous='stage1',
    searched=lambda algorithm: {'morph_open_size': {'type': 'choice', 'values': list(MORPH_OPEN)},
                                'morph_close_size': {'type': 'choice', 'values': list(MORPH_CLOSE)}},
    disabled={'corruption_filter_enabled': False, 'exposure_guard_enabled': False, 'wind_stabilization': False},
    metric='mask', description='morphology on the recorded stage-1 masks (replay, no model runs)',
)


BLOB_MIN_AREA = (5, 10, 20, 40, 80)          # processing pixels
BLOB_FILL = (0.0, 0.2, 0.3, 0.4)
BLOB_DISTANCES = (8, 12, 16, 20)

STAGE3 = Stage(
    name='stage3', previous='stage2',
    searched=lambda algorithm: {'min_area_px': {'type': 'choice', 'values': list(BLOB_MIN_AREA)},
                                'fill_ratio': {'type': 'choice', 'values': list(BLOB_FILL)},
                                'blob_merge_distance': {'type': 'choice', 'values': list(BLOB_DISTANCES)}},
    disabled={'corruption_filter_enabled': False, 'exposure_guard_enabled': False, 'wind_stabilization': False,
              'max_area': 0},
    metric='blobs', description='blob merge and filters on the stage-2 masks (replay, no model runs)',
)


def result_path(stage_name, algorithm, preset, folder=RESULTS):
    return Path(folder) / '{}_{}_{}.json'.format(stage_name, algorithm, preset)


def beam(stage, algorithm, preset, folder=RESULTS):
    """Parameter sets fixed by the previous stage (its top candidates)."""
    if stage.previous is None:
        return [{}]
    path = result_path(stage.previous, algorithm, preset, folder)
    if not path.is_file():
        raise FileNotFoundError('{} needs {}'.format(stage.name, path))
    result = json.loads(path.read_text(encoding='utf-8'))
    return [dict(candidate['params']) for candidate in result['candidates']]


def stage_settings(stage, algorithm, params, fixed=None):
    """App defaults + the space's fixed keys + previous-stage keys + params,
    with the stage's disabled modules switched off."""
    settings = dict(default_settings())
    for layer in (load_space(algorithm)['fixed'], fixed or {}, params, stage.disabled):
        settings.update(current_keys(layer))
    return settings


def current_keys(params):
    """``params`` with the old ``min_area`` key of stored results renamed to ``min_area_px``.

    The optimization has always used processing pixels (its clips are 320 px,
    where the old source-to-processing scaling was the identity), so the value
    is kept as it is.
    """
    if 'min_area' not in params:
        return params
    out = dict(params)
    value = out.pop('min_area')
    out.setdefault('min_area_px', value)
    return out


def capture_masks(processor, frames):
    """Yield (frame number, mask at blob extraction or None during warm-up,
    the frame's stage timings) through ``processor`` with blob extraction
    captured (blobs, filters and the tracker see nothing)."""
    processor.set_roi_zones([])          # stage 1 and 2: no ROI
    captured = []

    def capture(mask, timer):
        captured.append(mask.copy())
        processor.blobs[:] = []
        timer.lap('blobs')

    processor._extract_blobs = capture
    for number, frame in enumerate(frames, start=1):
        captured.clear()
        result = processor.process_frame(frame, use_artifact_filter=False, frame_idx=number)
        yield number, (captured[0] if captured else None), (result.get('timings') or {})


def mask_frames(frames, algorithm, settings):
    """Yield (frame number, raw foreground mask or None during warm-up,
    model + blur ms) through the app processor with blob extraction captured."""
    processor = create_processor(algorithm, 'simple', settings)
    for number, mask, timings in capture_masks(processor, frames):
        yield number, mask, float(timings.get('blur', 0.0)) + float(timings.get('apply', 0.0))
