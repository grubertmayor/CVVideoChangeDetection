"""Which video belongs where. Split by video, never by picture: neighbouring frames look the same.

A module of the other scripts; ``python -m tools.comparator.videos`` prints the folds.
"""
from pathlib import Path

import numpy as np

from tools.opt.splits import CDNET_SPLITS, NIGHT_VIDEOS

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'datasets' / 'comparator'
WORK = ROOT / '.bench' / 's20'
CDNET = ROOT / 'datasets' / 'dataset'          # without the thermal videos: their pictures were deleted in S23, only their clips are left
NEW_CLIPS = OUT / 'clips'                        # clips of the new categories, made like datasets/clips/cdnet
MODELS, LEVELS = ('subsense', 'gsoc'), ('preset', 'loose')

NEW = {'intermittentObjectMotion': ('abandonedBox', 'parking', 'sofa', 'streetLight', 'tramstop', 'winterDriveway'),
       'thermal': ('corridor', 'diningRoom', 'lakeSide', 'library', 'park'),
       'cameraJitter': ('badminton', 'boulevard', 'sidewalk', 'traffic'),
       'turbulence': ('turbulence0', 'turbulence1', 'turbulence2', 'turbulence3')}
# fixed on 2026-12-31, before any result was seen
NEW_EXAM = ('intermittentObjectMotion/winterDriveway', 'thermal/park', 'cameraJitter/traffic', 'turbulence/turbulence3')
OLD_EXAM = tuple(CDNET_SPLITS['holdout'])
SAME_PLACE = ()                                  # new videos that show the place of an exam video: never learned from
NEW_NIGHT = ()                                   # new videos at night, by looking at their pictures
FOLDS = 5
# learning videos that look like the same place or the same day (by eye, no shared view). They share a fold in every split but
# the first one, whose runs were finished when this was noticed
RELATED = (('cameraJitter/sidewalk', 'intermittentObjectMotion/abandonedBox', 'intermittentObjectMotion/tramstop'),
           ('dynamicBackground/boats', 'dynamicBackground/canoe', 'dynamicBackground/overpass'),
           ('badWeather/blizzard', 'badWeather/snowFall'))


def slug(video):
    return video.replace('/', '_')


def new_videos():
    return ['{}/{}'.format(category, name) for category, names in NEW.items() for name in names]


def exam_videos():
    return list(OLD_EXAM + NEW_EXAM)


def learning_videos():
    old = [video for name in ('tune', 'validation') for video in CDNET_SPLITS[name]]
    return old + [video for video in new_videos() if video not in NEW_EXAM and video not in SAME_PLACE]


def is_new(video):
    return video.split('/')[0] in NEW


def is_night(video):
    return video in NIGHT_VIDEOS or video in NEW_NIGHT


def folds(split=0, videos=None, count=FOLDS):
    """[videos of fold 0, 1, ...]: the night videos and every category spread evenly. ``split`` 0 is the one all trials are
    compared on, another number is another way to deal the same videos out, there with the ``RELATED`` ones together."""
    videos = sorted(learning_videos() if videos is None else videos)
    order = np.random.default_rng(1000 + split).permutation(len(videos))
    groups = {}
    for index in order:
        video = videos[index]
        groups.setdefault('night' if is_night(video) else video.split('/')[0], []).append(video)
    out = [[] for _ in range(count)]
    if split:
        for related in sorted(RELATED, key=len, reverse=True):
            together = [video for video in videos if video in related]
            min(out, key=len).extend(together)
            for videos_of in groups.values():
                videos_of[:] = [video for video in videos_of if video not in together]
    for name in sorted(groups, key=lambda name: (name != 'night', -len(groups[name]), name)):
        taken = {number: sum(video.split('/')[0] == name for video in out[number]) for number in range(count)}
        for video in groups[name]:
            place = min(range(count), key=lambda number: (taken[number], len(out[number]), number))
            out[place].append(video)
            taken[place] += 1
    return out


def fold_of(split=0):
    return {video: number for number, each in enumerate(folds(split)) for video in each}


if __name__ == '__main__':
    print('exam:', ' '.join(exam_videos()))
    for split in (0, 1):
        for number, each in enumerate(folds(split)):
            print('split', split, 'fold', number, len(each), ' '.join(each))
