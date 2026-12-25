"""Search spaces (B4): tools/opt/spaces/<algorithm>.json.

outer = model keys (masks change; need a model run), inner = post-model
keys (replayed from recorded masks).  Ranges are search bounds inside the
registry bounds [ПРИПУЩЕННЯ]; ``step`` is the one-step neighbour distance
used by local refinement (B5) and the robustness check (B6).

Fixed, never searched:
- expensive: processing_max_dimension 320, gsoc_samples, subsense_bg_samples,
  gsoc_motion_compensation;
- out of scope (modules stay ON with defaults): corrupted-frame filter,
  exposure guard, stabilization;
- product decisions: blob_merge_distance 16, alert_cooldown_s 0.1;
- legacy algorithm keys and tracker keys the code no longer reads.
"""

import json
import math
from pathlib import Path

from params import PARAM_SPECS, default_settings

SPACES_DIR = Path(__file__).resolve().parent / 'spaces'

FIXED = {
    'processing_max_dimension': 320,
    'gsoc_samples': 20,
    'subsense_bg_samples': 20,
    'gsoc_motion_compensation': 0,
    'blob_merge_distance': 16,
    'alert_cooldown_s': 0.1,
}
FIXED_REASON = {
    'processing_max_dimension': 'expensive: fixed at 320',
    'gsoc_samples': 'expensive',
    'subsense_bg_samples': 'expensive',
    'gsoc_motion_compensation': 'expensive',
    'blob_merge_distance': 'product decision (default 16)',
    'alert_cooldown_s': 'product decision (default 0.1)',
}
UNUSED_KEYS = (
    'tracker_motion_window', 'tracker_path_efficiency', 'tracker_direction_consistency',
    'tracker_gating_factor', 'tracker_net_displacement_pct', 'tracker_size_change_weight',
    'tracker_displacement_pct',
)


def _int(low, high, step=1):
    return {'type': 'int', 'low': low, 'high': high, 'step': step}


def _float(low, high, step, log=False):
    return {'type': 'float', 'low': low, 'high': high, 'step': step, 'log': log}


def _choice(*values):
    return {'type': 'choice', 'values': list(values)}


OUTER = {
    'subsense': {          # no blur: the SuBSENSE processor never blurs the frame
        'subsense_rel_lbsp_threshold': _float(0.2, 0.5, 0.05),
        'subsense_desc_dist_threshold_offset': _int(0, 8),
        'subsense_min_color_dist_threshold': _int(10, 60, 5),
        'subsense_required_bg_samples': _int(1, 4),
        'subsense_samples_for_moving_avgs': _int(25, 150, 25),
    },
    'gsoc': {
        'preprocessing_blur_size': _choice(0, 3, 5, 7),
        'gsoc_replace_rate': _float(0.001, 0.01, 1.5, log=True),
        'gsoc_propagation_rate': _float(0.003, 0.03, 1.5, log=True),
        'gsoc_hits_threshold': _int(8, 64, 8),
        'gsoc_alpha': _float(0.003, 0.03, 1.5, log=True),
        'gsoc_beta': _float(0.0007, 0.007, 1.5, log=True),
        'gsoc_blinking_suppression_decay': _float(0.03, 0.3, 1.5, log=True),
        'gsoc_blinking_suppression_multiplier': _float(0.03, 0.3, 1.5, log=True),
        'gsoc_noise_removal_background': _float(0.0001, 0.0016, 1.5, log=True),
        'gsoc_noise_removal_foreground': _float(0.0002, 0.0032, 1.5, log=True),
        'gsoc_learning_rate': _choice(-1.0, 0.002, 0.005, 0.01, 0.02),
    },
    'mog2': {
        'preprocessing_blur_size': _choice(0, 3, 5, 7),
        'mog2_history': _int(100, 1000, 100),
        'mog2_mixtures': _int(3, 7),
        'mog2_background_ratio': _float(0.7, 0.95, 0.05),
        'mog2_var_threshold': _float(8.0, 40.0, 2.0),
        'mog2_var_threshold_gen': _float(4.0, 16.0, 1.0),
        'mog2_complexity_reduction': _float(0.0, 0.1, 0.02),
        'mog2_detect_shadows': _choice(True, False),
        'mog2_shadow_threshold': _float(0.3, 0.7, 0.05),
        'mog2_learning_rate': _choice(-1.0, 0.002, 0.005, 0.01, 0.02),
    },
}

INNER_COMMON = {
    'min_area_px': _int(4, 100, 2),       # holds the app default 80
    'fill_ratio': _float(0.0, 0.4, 0.05),
    # S13 T2: one row of limits per window (seconds)
    'tracker_shift_w040': _float(0.2, 0.9, 0.02),
    'tracker_t_w040': _float(6, 24, 1.0),
    'tracker_straight_w040': _float(0.6, 0.96, 0.02),
    'tracker_shift_w065': _float(0.2, 0.8, 0.02),
    'tracker_t_w065': _float(6, 24, 1.0),
    'tracker_straight_w065': _float(0.6, 0.96, 0.02),
    'tracker_shift_w100': _float(0.14, 0.6, 0.02),
    'tracker_t_w100': _float(6, 22, 1.0),
    'tracker_straight_w100': _float(0.6, 0.96, 0.02),
    'tracker_shift_w200': _float(0.1, 0.5, 0.02),
    'tracker_t_w200': _float(6, 22, 1.0),
    'tracker_straight_w200': _float(0.6, 0.96, 0.02),
    'tracker_growth_w100': _float(0.1, 0.4, 0.01),
    'tracker_growth_t_w100': _float(3.0, 15.0, 1.0),
    'tracker_growth_w200': _float(0.05, 0.4, 0.01),
    'tracker_growth_t_w200': _float(3.0, 15.0, 1.0),
    'tracker_sigma_floor_px': _float(0.1, 1.5, 0.1),
    'tracker_max_step_bodies': _float(0.3, 1.5, 0.05),
    'tracker_max_age': _int(5, 45, 5),
    'alert_dedup_iou': _float(0.1, 0.6, 0.05),
}
INNER_MORPHOLOGY = {
    'subsense': {'morph_open_size': _int(0, 7), 'morph_close_size': _int(0, 15)},
    'gsoc': {'morph_open_size': _int(0, 7), 'morph_close_size': _int(0, 15)},
    'mog2': {'morph_open_size': _int(0, 7), 'morph_close_size': _int(0, 15)},
}
INNER_TRACKER = {
    'simple': {
        'tracker_iou_threshold': _float(0.1, 0.6, 0.05),
        'tracker_ioumin_threshold': _float(0.05, 0.4, 0.05),
        'tracker_confirm_n': _int(1, 6),
        'tracker_confirm_m': _int(2, 10),
        'tracker_center_gate': _float(0.5, 5.0, 0.25),
    },
    'ocsort': {
        'ocsort_det_thresh': _float(0.3, 0.95, 0.05),
        'ocsort_min_hits': _int(1, 6),
        'ocsort_iou_threshold': _float(0.1, 0.6, 0.05),
        'ocsort_ioumin_threshold': _float(0.0, 0.5, 0.05),
        'ocsort_center_gate_bodies': _float(0.5, 5.0, 0.25),
        'ocsort_delta_t': _int(1, 6),
        'ocsort_asso_func': _choice('iou', 'giou', 'ciou', 'diou', 'ct_dist'),
        'ocsort_inertia': _float(0.0, 0.6, 0.05),
        'ocsort_use_byte': _choice(False, True),
    },
}


def build_space(algorithm):
    return {
        'algorithm': algorithm,
        'fixed': {key: FIXED[key] for key in FIXED},
        'fixed_reason': FIXED_REASON,
        'unused_keys': list(UNUSED_KEYS),
        'outer': OUTER[algorithm],
        'inner': dict(INNER_COMMON, **INNER_MORPHOLOGY[algorithm]),
        'inner_tracker': INNER_TRACKER,
    }


def validate(space):
    """Every searched key exists in the registry and stays inside its bounds."""
    problems = []
    parts = [space['outer'], space['inner']] + list(space['inner_tracker'].values())
    for part in parts:
        for key, dim in part.items():
            spec = PARAM_SPECS.get(key)
            if spec is None:
                problems.append('{}: not in PARAM_SPECS'.format(key))
                continue
            if key in UNUSED_KEYS or key in FIXED:
                problems.append('{}: fixed or unused key searched'.format(key))
            values = dim['values'] if dim['type'] == 'choice' else [dim['low'], dim['high']]
            for value in values:
                if spec.options and value not in spec.options:
                    problems.append('{}: {} not an option'.format(key, value))
                elif not spec.options and spec.type in ('int', 'float') and not (spec.min <= value <= spec.max):
                    problems.append('{}: {} outside [{}, {}]'.format(key, value, spec.min, spec.max))
    return problems


def write_spaces(folder=SPACES_DIR):
    folder.mkdir(parents=True, exist_ok=True)
    for algorithm in OUTER:
        space = build_space(algorithm)
        (folder / '{}.json'.format(algorithm)).write_text(json.dumps(space, indent=1), encoding='utf-8')


def load_space(algorithm, folder=SPACES_DIR):
    return json.loads((Path(folder) / '{}.json'.format(algorithm)).read_text(encoding='utf-8'))


# ------------------------------------------------------------------ sampling

def sample(dims, rng):
    out = {}
    for key, dim in dims.items():
        if dim['type'] == 'choice':
            out[key] = dim['values'][int(rng.integers(len(dim['values'])))]
        elif dim['type'] == 'int':
            count = (dim['high'] - dim['low']) // dim['step']
            out[key] = int(dim['low'] + dim['step'] * int(rng.integers(count + 1)))
        elif dim.get('log'):
            out[key] = float(math.exp(rng.uniform(math.log(dim['low']), math.log(dim['high']))))
        else:
            out[key] = float(rng.uniform(dim['low'], dim['high']))
    return out


def neighbours(params, dims):
    """One-step neighbours: each key moved one step down and up (in bounds)."""
    out = []
    for key, dim in dims.items():
        value = params[key]
        if dim['type'] == 'choice':
            values = dim['values']
            index = values.index(value) if value in values else 0
            candidates = [values[i] for i in (index - 1, index + 1) if 0 <= i < len(values)]
        elif dim.get('log'):
            candidates = [value / dim['step'], value * dim['step']]
            candidates = [c for c in candidates if dim['low'] <= c <= dim['high']]
        else:
            candidates = [value - dim['step'], value + dim['step']]
            candidates = [c for c in candidates if dim['low'] - 1e-12 <= c <= dim['high'] + 1e-12]
            if dim['type'] == 'int':
                candidates = [int(round(c)) for c in candidates]
            else:
                candidates = [round(c, 6) for c in candidates]
        for candidate in candidates:
            out.append(dict(params, **{key: candidate}))
    return out


def defaults_for(dims):
    defaults = default_settings()
    return {key: defaults[key] for key in dims}


if __name__ == '__main__':
    write_spaces()
    for algorithm in OUTER:
        issues = validate(build_space(algorithm))
        print(algorithm, 'OK' if not issues else issues)
