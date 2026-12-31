"""The user's own recordings, without a ground truth. Everything stays on this PC (datasets/comparator is git-ignored).

A module of collect.py: ``python -m tools.comparator.collect --own --part 1/3``.
"""
import json

import cv2

from tools.comparator import videos

SAMPLES = videos.ROOT / 'logs' / 'samples'
PIECE_S, STREET_FPS = 580.0, 15.0


def street():
    from tools import room_scenes
    return room_scenes.street()


def tasks():
    """[(cost, (name, model, level))]"""
    out = []
    for folder in sorted(SAMPLES.glob('*/sample.json')):
        count = len(json.loads(folder.read_text(encoding='utf-8'))['frames'])
        out += [(count, ('own/sample-{}'.format(folder.parent.name), model, level))
                for model in videos.MODELS for level in videos.LEVELS]
    if street() is not None:
        import av
        with av.open(str(street())) as video:
            seconds = video.duration / 1e6
        pieces = int(-(-seconds // PIECE_S))
        out += [(int(min(PIECE_S, seconds - number * PIECE_S) * STREET_FPS) * (75 if model == 'subsense' else 45),
                 ('own/street-{}'.format(number), model, level))
                for number in range(pieces) for model in videos.MODELS for level in videos.LEVELS]
    return out


def sample_frames(folder):
    for each in json.loads((folder / 'sample.json').read_text(encoding='utf-8'))['frames']:
        yield cv2.imread(str(folder / each['file']))


def street_frames(number):
    """One piece of the recording as the camera gave it: without the black sides, the program's plate and the camera's
    clock painted over (as in tools.room_scenes), at 320 px."""
    import av
    from tools import eval_events, room_scenes
    with av.open(str(street())) as video:
        stream = video.streams.video[0]
        begin = number * PIECE_S
        video.seek(int(begin / stream.time_base), stream=stream)
        for picture in video.decode(stream):
            if picture.time is None or picture.time < begin:
                continue
            if picture.time >= begin + PIECE_S:
                return
            whole = picture.to_ndarray(format='bgr24')[room_scenes.STREET_PART]
            whole = cv2.resize(whole, (room_scenes.WIDTH, room_scenes.HEIGHT), interpolation=cv2.INTER_AREA)
            whole[498:568, 6:556] = (60, 70, 60)
            whole[20:44, 520:690] = (230, 230, 210)
            yield eval_events.prepare_processing_frame(whole, 320)


def run_task(name, model, level):
    from tools.comparator import collect
    if name.startswith('own/sample-'):
        folder = SAMPLES / name[len('own/sample-'):]
        stamps = [each['t'] for each in json.loads((folder / 'sample.json').read_text(encoding='utf-8'))['frames']]
        fps = (len(stamps) - 1) / max(stamps[-1] - stamps[0], 1e-6)
        return collect.run(name, model, level, False, round(fps, 2), sample_frames(folder))
    return collect.run(name, model, level, False, STREET_FPS, street_frames(int(name.rsplit('-', 1)[1])))
