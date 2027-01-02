"""The sealed data, once, with the setting the search ended on: rows A, E, E+ and G (section 6)."""
import json

from tools.acontrario import clips, evaluate, long_video, pipeline, store, work

VIDEOS = clips.SEALED
CLEAN = ('S_clean_sealed', 'M_clean_sealed')                                                 # minutes 18-20
WITH_OBJECTS = tuple('{}_v{}_sealed'.format(video, version) for version in (1, 2, 3, 4, 5) for video in 'SM')      # 4 and 5: 15-20
NAMES = (*VIDEOS, *CLEAN, *WITH_OBJECTS)


def _path():
    return clips.WORK / 'sealed.json'


def record(name):
    """Everything the run needs of one name and nobody has to look at: the video, the masks, the features, the whole program."""
    if name not in NAMES:
        raise ValueError('{} is not one of {}'.format(name, NAMES))
    if '/' not in name and not (long_video.LONG / (name + '.mp4')).exists():
        video, piece, _sealed = name.split('_')
        long_video.write_piece(video, 0 if piece == 'clean' else int(piece[1:]), sealed=True)
    clip = clips.any_clip(name)
    for setting in (work.USUAL, work.CALM, work.BEST):
        evaluate.judged(clip, setting)
    store.extract(clip, work.BEST.looks, [(each.colour, each.smallest) for each in (work.CALM, work.BEST)])
    pipeline.stored(clip)


def run():
    """{name: {row: score}}; refuses to run again."""
    if _path().exists():
        raise FileExistsError('the sealed data have been seen: {}'.format(_path()))
    out = {}
    for name in NAMES:
        out[name] = {'A': work.plain(name, work.USUAL), 'E': work.scored(name, work.CALM, ('E',))['E'],
                     'E+': work.scored(name, work.BEST, ('E',))['E'], 'G': work.ours(name)}
    clips.write_json(_path(), out)
    return stored()


def stored():
    return json.loads(_path().read_text(encoding='utf-8'))
