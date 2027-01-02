"""The live run (section 5): minutes 0-15 without objects, then an exam piece with them, and the scene is never frozen. Who passes may be
learned after all: into the picture of the background, or into the history of the noise."""
from dataclasses import replace

import numpy as np

from tools.acontrario import bare, clips, evaluate, long_video, store
from tools.acontrario.truth import IGNORED, Judged


def _joined(one, two, later):
    """Two lots of sights after one another, ``later`` frames between their beginnings; the tracks keep apart."""
    apart = int(one.track.max(initial=0)) + 1
    return bare.Sights(np.r_[one.frame, two.frame + later], np.r_[one.track, two.track + apart], np.r_[one.box, two.box], np.r_[one.area, two.area],
                       np.r_[one.begin, two.begin[1:] + one.begin[-1]], np.r_[one.cells, two.cells], one.fps, one.grid, two.count + later)


def _later(truth, frames):
    moved = [dict(e, first_object_frame=e['first_object_frame'] + frames, last_frame=e['last_frame'] + frames) for e in truth.row['events']]
    return replace(truth, row=dict(truth.row, events=moved, eval_first=truth.row['eval_first'] + frames, eval_last=truth.row['eval_last'] + frames))


def going_on(name, setting):
    """(judged sights, scores, None) of the whole run, kept on the disk; the last None says that the factor of CUSUM is a live one too."""
    piece, whole = clips.any_clip(name), clips.any_clip(name[0])
    for clip in (piece, whole):
        store.extract(clip, setting.looks, [(setting.colour, setting.smallest)])
    shown, later = evaluate.judged(piece, setting), long_video.LEARN - long_video.LEAD
    before, after = setting.recorded(whole), setting.recorded(piece)
    first = int(np.searchsorted(shown.sights.frame, long_video.LEAD))
    one, two = store.cut(before.sights, 0, long_video.LEARN), store.cut(after.sights, long_video.LEAD, piece.count)
    sights = _joined(one, two, later)
    path = piece.folder / 'live_{}.npz'.format(setting.key())
    if not path.exists():
        evaluate.keep(path, _watched(setting, whole, piece, before, after, sights, one, first, later))
    nobody = len(one)
    found = Judged(sights, _later(piece.truth, later), np.r_[np.full(nobody, IGNORED, np.int8), shown.kind[first:]],
                   [None] * nobody + list(shown.hit[first:]), [()] * nobody + list(shown.covers[first:]))
    return found, evaluate.kept(path), None


def _watched(setting, whole, piece, before, after, sights, one, first, later):
    """The scores of one run over the pictures of both."""
    view, = store.LOOKS[setting.looks]
    clip, describe, learned, pictures = replace(whole, count=sights.count), store.VIEWS[view].make(), later + long_video.LEAD, {}
    wanted = {index - later for index in store.learned_frames(clip, setting.scene) if index >= learned}
    for index, frame in enumerate(piece.frames()):
        if index in wanted:
            pictures[index + later] = store.weighed(describe(frame), before.weights[0])
    looks = np.r_[before.views[0][1][:one.begin[-1]], after.views[0][1][after.sights.begin[first]:]]
    run = store.Recorded.of(clip, sights, looks, lambda index: pictures[index] if index >= learned else before.picture(index)[0])
    return store.watch(run, setting.scene)[0]
