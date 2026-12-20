"""File names of one run (S6.10.9): logs/robot/{date}_{time}_{robot}.jsonl / .csv, never appended to.

{date} = YYYY-MM-DD and {time} = HH-MM-SS of the run's start, {robot} = the profile name, else sysidN of the robot
(a raw connection), else «robot». An existing name gets _2, _3, ... before the extension. No deletion, rotation or
compression.
"""
import os

# FRAMEGUARD_RUNS_DIR: another folder for the run files (tests: never the user's logs/robot; inherited by the
# window's robot process)
DEFAULT_DIR = os.environ.get('FRAMEGUARD_RUNS_DIR') or os.path.join('logs', 'robot')
RECORD_NAME = '{date}_{time}_{robot}.csv'


def safe_name(name):
    """Letters, digits, - and _ only (a file name on any system)."""
    return ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in str(name or '')) or 'robot'


def robot_label(profile=None, sysid=None):
    """robot1 (profile), sysid1 (a raw connection), robot (not known yet)."""
    if profile:
        return safe_name(profile)
    if sysid:
        return 'sysid{}'.format(int(sysid))
    return 'robot'


def stamp_fields(started):
    return {'date': started.strftime('%Y-%m-%d'), 'time': started.strftime('%H-%M-%S')}


def unique_path(path):
    """path, or path_2.ext, path_3.ext, ... : the first that does not exist."""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists('{}_{}{}'.format(base, n, ext)):
        n += 1
    return '{}_{}{}'.format(base, n, ext)


def open_new(path, **kwargs):
    """(file, its path): a NEW file at path or path_2.ext, path_3.ext, ...; created exclusively ('x'), so two
    programs started in the same second never share one file. kwargs go to open()."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    base, ext = os.path.splitext(path)
    candidate, n = path, 1
    while True:
        try:
            return open(candidate, 'x', **kwargs), candidate
        except FileExistsError:
            n += 1
            candidate = '{}_{}{}'.format(base, n, ext)


def is_folder(arg):
    """--record DIR: an existing folder or a name ending with a separator."""
    return bool(arg) and (os.path.isdir(arg) or arg.endswith(('/', '\\')))


def is_explicit(arg):
    """--record FILE: a file name given by the operator, used as is (overwritten)."""
    return bool(arg) and not is_folder(arg)


def record_path(arg, robot, started):
    """--record without a name (arg '') or with a folder -> the run's name in it (open_new adds _2 when taken); an
    explicit file as is."""
    if is_explicit(arg):
        return arg
    folder = arg or DEFAULT_DIR
    return os.path.join(folder, RECORD_NAME.format(robot=robot, **stamp_fields(started)))
