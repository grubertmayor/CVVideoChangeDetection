"""The sealed data, once, with the setting the search ended on: rows A, E, E+ and G (section 6)."""
import json

from tools.acontrario import clips, work

VIDEOS = clips.SEALED
CLEAN = ('S_clean_sealed', 'M_clean_sealed')                                                 # minutes 18-20
WITH_OBJECTS = tuple('{}_v{}_sealed'.format(video, version) for version in (1, 2, 3, 4, 5) for video in 'SM')      # 4 and 5: 15-20
NAMES = (*VIDEOS, *CLEAN, *WITH_OBJECTS)


def _path():
    return clips.WORK / 'sealed.json'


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
