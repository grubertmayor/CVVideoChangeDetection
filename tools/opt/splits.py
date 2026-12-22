"""Fixed CDnet split (A7).  TUNE and VALIDATION never share a background
video or a seed; HOLDOUT is never used for tuning.  Sprites are cut per
split and composed only within it (HOLDOUT composites use HOLDOUT sprites),
so no two splits share a synthetic object.

Night (nightVideos, colour street scenes with headlights; the target is IR
with a dynamic background): tramStation is the only one with people, so it
stays in HOLDOUT as the untouched real check of night people; night people
for tuning come from synthetic IR composition.  streetCornerAtNight (the
most object-free minutes: headlights, glare) tunes false alarms; winterStreet
(snow, dynamic) validates.
"""

CDNET_SPLITS = {
    'tune': [
        'dynamicBackground/overpass', 'dynamicBackground/boats', 'dynamicBackground/fountain01',
        'baseline/highway', 'baseline/office',
        'shadow/backdoor', 'shadow/bungalows', 'shadow/cubicle',
        'badWeather/blizzard', 'badWeather/snowFall',
        'nightVideos/busyBoulvard', 'nightVideos/fluidHighway', 'nightVideos/streetCornerAtNight',
    ],
    'validation': [
        'dynamicBackground/canoe', 'dynamicBackground/fountain02',
        'baseline/PETS2006',
        'shadow/peopleInShade', 'shadow/copyMachine',
        'badWeather/skating', 'badWeather/wetSnow',
        'nightVideos/winterStreet',
    ],
    'holdout': [
        'dynamicBackground/fall',
        'baseline/pedestrians',
        'shadow/busStation',
        'nightVideos/tramStation', 'nightVideos/bridgeEntry',
    ],
}

NIGHT_VIDEOS = {
    'nightVideos/' + name for name in (
        'bridgeEntry', 'busyBoulvard', 'fluidHighway', 'streetCornerAtNight',
        'tramStation', 'winterStreet',
    )
}

# Base seeds for composition; a clip's seed is base + clip index.
SPLIT_SEEDS = {'tune': 100000, 'validation': 200000, 'holdout': 300000}


def split_of(name):
    for split, names in CDNET_SPLITS.items():
        if name in names:
            return split
    raise KeyError(name)


def is_night(name):
    return name in NIGHT_VIDEOS
