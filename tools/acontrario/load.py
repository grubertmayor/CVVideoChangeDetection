"""What the learning costs when it runs as a process of its own beside the detector (section 5, «Load»).

The detector: SuBSENSE, blobs, tracker, and for every frame with blobs their features, score, rank and CUSUM. Twice a second it hands a
picture and the blobs since then to the learner and takes the newest model it finds; it never waits for one.
"""
import multiprocessing
import pickle
import queue
import time
from collections import deque
from dataclasses import dataclass

import cv2
import numpy as np

import frame_processor
from tools import eval_events
from tools.acontrario import bare, rank_cusum, store
from tools.acontrario.scene import Batch, Part, Scene, Schedule

NOT_COUNTED = 30                              # frames at the start: the models are being built
LAST_WORD_S = 10                              # how long a learner may take to end
WAITING = 4                                   # pictures on their way to a learner that is late; further ones are left out


@dataclass
class Load:
    ms: np.ndarray                            # of the detector per frame
    parts: dict                               # {step: ms per frame}
    renewed: int                              # models that came over
    bytes: int                                # of the largest one
    scored: int                               # sights with a score
    x: float                                  # the largest score
    learner_share: float                      # of one core
    late: int                                 # frames that began later than one frame behind their time
    lost: int                                 # pictures the learner was too late for


def _light(scene):
    """What the detector needs of the scene; the looks of old noise stay with the learner."""
    out = scene.frozen()
    out.noise.entries = deque((when, place, None) for when, place, _look in out.noise.entries)
    return out


def _learn(come, go, view, grid, size, fps, options, cell):
    cv2.setNumThreads(1)
    describe, weights = store.VIEWS[view].make(), _weights(view)
    scene, began, busy = Scene((grid,), size, fps, options, [cell]), None, time.process_time()
    while True:
        item = come.get()
        if item is None:
            break
        began = began or time.perf_counter()
        now, frame, batch = item
        scene.see(now, batch)
        scene.picture(now, (store.weighed(describe(frame), weights),))
        if scene.learners is not None:
            go.put(pickle.dumps(_light(scene), protocol=5))
    go.put((time.process_time() - busy) / max(time.perf_counter() - (began or 0), 1e-9))


def _ended(go, come, worker):
    """(its share of a core, models that were still on their way). A learner that is gone or hangs is not waited for."""
    more, until = 0, time.monotonic() + LAST_WORD_S
    try:
        go.put(None, timeout=LAST_WORD_S)
        while time.monotonic() < until:
            try:
                item = come.get(timeout=.5)
            except queue.Empty:
                if not worker.is_alive():
                    break
                continue
            if isinstance(item, float):
                return item, more
            more += 1
        return 0., more
    except queue.Full:
        return 0., more
    finally:
        worker.join(2)
        if worker.is_alive():
            worker.terminate()
        go.cancel_join_thread()


def _weights(view):
    weights = store.VIEWS[view].weights
    weights = weights() if callable(weights) else weights
    return None if weights is None else np.array(weights, np.float32)


def _together(sights, looks):
    frames, tracks, boxes, cells = (list(each) for each in zip(*sights)) if sights else ([], [], [], [])
    begin = np.r_[0, np.cumsum([len(each) for each in cells])].astype(int)
    part = Part(begin, np.concatenate(cells) if cells else np.zeros((0, 2), int), np.concatenate(looks) if looks else np.zeros((0, 1), np.float32))
    return Batch(np.array(frames, int), np.array(tracks, int), np.array(boxes, int).reshape(-1, 4), (part,))


def run(frames, fps, setting, beside=True, real_time=True, patient=False):
    """``patient``: the detector waits for every model, so that a test does not depend on the speed of the PC."""
    view, = store.LOOKS[setting.looks]
    cell, describe, weights = store.VIEWS[view].cell, store.VIEWS[view].make(), _weights(view)
    plan, limits = Schedule(setting.scene), rank_cusum.limits(setting.rule.k, setting.rule.arl, setting.rule.lengths)
    parts = {name: [] for name in ('model', 'blobs and tracks', 'features', 'score', 'hand over')}
    model = tracker = scene = worker = go = come = None
    whole, waiting, looks, sums = [], [], [], {}
    renewed = largest = scored = late = lost = 0
    highest, start, newest = -np.inf, None, None
    with store.own_folder():
        eval_events.configure_determinism(False)                                    # as in the program: no fixed chance
        for index, frame in enumerate(frames):
            if model is None:
                size = (frame.shape[1], frame.shape[0])
                grid = tuple(-(-side // cell) for side in frame.shape[:2])
                model = frame_processor.create_subsense_model(bare.model_settings(False, setting.colour))
                tracker = bare.tracker_for(fps, size=size, **dict(setting.tracker))
                if beside:
                    go, come = multiprocessing.Queue(WAITING), multiprocessing.Queue()          # each has a thread of its own that sends
                    worker = multiprocessing.Process(target=_learn, args=(go, come, view, grid, size, fps, setting.scene, (cell, cell)), daemon=True)
                    worker.start()
                start = time.perf_counter()
            if real_time:
                ahead = start + index / fps - time.perf_counter()
                late += ahead < -1 / fps
                time.sleep(max(0., ahead))
            marks = [time.perf_counter()]
            mask = model.apply(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
            marks.append(time.perf_counter())
            found = []
            if index >= bare.WARMUP:
                found = bare.blobs(np.where(mask == 255, 255, 0).astype(np.uint8), setting.smallest, cell)
                tracker.update([blob.box for blob in found], index, index / fps)
            marks.append(time.perf_counter())
            mine = []
            if beside and found:
                cells = describe(frame)
                number = {each['box']: each['id'] for each in tracker.tracks if not each['missed']}
                mine = [((index, number[blob.box], blob.box, blob.cells), store.weighed(cells[blob.cells[:, 0], blob.cells[:, 1]], weights)) for blob in found]
            marks.append(time.perf_counter())
            if mine and scene is not None:
                seen = scene.see(index / fps, _together(*zip(*mine)))
                scored, highest = scored + len(mine), max(highest, float(np.nanmax(seen.x)))
                for (_frame, track, _box, _cells), rank in zip((each for each, _look in mine), seen.rank.tolist()):
                    if rank == rank:
                        sums[track] = rank_cusum.step(*sums.get(track, (0., 0)), rank, setting.rule.k)
                        rank_cusum.limit_at(np.array([sums[track][1]]), limits)
            marks.append(time.perf_counter())
            if beside:
                waiting += [each for each, _look in mine]
                looks += [look for _each, look in mine]
                if plan.wants(index / fps):
                    plan.took(index / fps)
                    try:
                        go.put((index / fps, frame, _together(waiting, looks)), block=patient)
                        waiting, looks = [], []
                    except queue.Full:                                                          # the blobs go with the next picture
                        lost += 1
                    if patient and plan.number > setting.scene.start_pictures:
                        newest, renewed = come.get(timeout=20), renewed + 1
                while True:
                    try:
                        newest = come.get_nowait()
                    except queue.Empty:
                        break
                    renewed += 1
                if newest is not None:
                    scene, largest, newest = pickle.loads(newest), max(largest, len(newest)), None
            marks.append(time.perf_counter())
            whole.append((marks[-1] - marks[0]) * 1000)
            for name, took in zip(parts, np.diff(marks)):
                parts[name].append(took * 1000)
    share = 0.
    if beside:
        share, more = _ended(go, come, worker)
        renewed += more
    return Load(np.array(whole[NOT_COUNTED:]), {name: np.array(each[NOT_COUNTED:]) for name, each in parts.items()}, renewed, largest, scored,
                highest, share, late, lost)


def text(got):
    lines = ['detector ms: median {:.1f}, p95 {:.1f}, max {:.0f}; frames late {} of {}'.format(*np.percentile(got.ms, (50, 95, 100)), got.late, len(got.ms))]
    lines += ['  {:17s} median {:5.1f}  p95 {:5.1f}'.format(name, *np.percentile(each, (50, 95))) for name, each in got.parts.items()]
    lines.append('learner: {:.0%} of one core; {} models, up to {:.0f} KB; {} pictures too many for it; {} sights scored'.format(
        got.learner_share, got.renewed, got.bytes / 1024, got.lost, got.scored))
    return '\n'.join(lines)
