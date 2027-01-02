"""Row G: our whole program, SuBSENSE and the simple tracker, as it stands in ``master``."""
import json
import time

import numpy as np

from tools import eval_events, track_bench, track_real
from tools.acontrario import bare
from tools.acontrario.store import own_folder


def settings(clip):
    return track_real.settings_for({'night': clip.night, 'fps': clip.fps}, 'subsense', 'simple')


def whole(clip, masks_path=None):
    """(sights of the boxes it shows, {track: frame of its alert}, ms per frame without the model)"""
    from tools.opt import replay
    with own_folder():
        if 'row' in clip.about and masks_path is None:     # a clip of the program's bench: its records, the same to the last bit
            masks = track_real.masks(clip.about['row'], 'subsense', track_real.CACHE)[:clip.count]        # the sealed end stays out
        else:
            masks = track_real.recorded_masks(masks_path or clip.folder / 'masks_whole.pkl', 'subsense', settings(clip), clip.fps, clip.frames)
        eval_events.configure_determinism(True)
        rows, alerts, costs = [], {}, []
        with replay.replaying('subsense', masks):
            processor = eval_events.create_processor('subsense', 'simple', settings(clip))
            for index, frame in enumerate(clip.frames()):
                begin = time.perf_counter()
                result = track_bench._process(processor, frame, index, index / clip.fps)
                costs.append((time.perf_counter() - begin) * 1000)
                if result.get('calibrating'):
                    continue
                rows += [(index, int(number), *(int(round(float(v))) for v in box[:4]))
                         for number, box in zip(result['confirmed_ids'], result['confirmed_boxes'])]
                for number in result['new_tracks']:
                    alerts.setdefault(int(number), index)
    return as_sights(rows, clip), alerts, costs


def as_sights(rows, clip):
    rows = np.array(rows, int).reshape(-1, 6)
    grid = -(-clip.size[1] // bare.CELL), -(-clip.size[0] // bare.CELL)
    return bare.Sights(rows[:, 0], rows[:, 1], rows[:, 2:], np.zeros(len(rows), int), np.zeros(len(rows) + 1, int), np.zeros((0, 2), int),
                       clip.fps, grid, clip.count)


def stored(clip):
    """``whole``, kept beside the other records of the clip."""
    path = clip.folder / 'whole.npz'
    if not path.exists():
        sights, alerts, costs = whole(clip)
        sights.save(path)
        path.with_suffix('.json').write_text(json.dumps({'alerts': alerts, 'ms_p95': float(np.percentile(costs, 95)),
                                                         'ms_median': float(np.median(costs))}), encoding='utf-8')
    about = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
    return bare.Sights.load(path), {int(k): v for k, v in about['alerts'].items()}, about
