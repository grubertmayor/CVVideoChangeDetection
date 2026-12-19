"""The robot tools need pymavlink and pysdl2 (+ pysdl2-dll, the SDL2 binaries), pip-installed into the
bgslibrary pixi env (they are not on conda-forge).

Every robot tool entry point calls require_pymavlink() / require_sdl2() before it imports them: when the
import fails (plain `python`, or a `pixi install` in bgslibrary dropped the pip packages), it prints one
line with the fix and exits with EXIT_NO_PYMAVLINK (6) instead of a traceback.
"""
import sys

PYMAVLINK_VERSION = '2.4.50'          # as pinned in requirements.txt and the robot_deps pixi task
PYSDL2_VERSION = '0.9.17'
PYSDL2_DLL_VERSION = '2.32.10'
AV_VERSION = '19.1.0'                 # PyAV: S7 video stream analysis (tools/video_link_check.py)
PYSERIAL_VERSION = '3.5'              # S9.1: the serial transport (robot.link._Serial, robot.autodetect)
EXIT_NO_PYMAVLINK = 6
EXIT_MISSING = EXIT_NO_PYMAVLINK

MESSAGE = ('Помилка: pymavlink не імпортується в цьому Python ({exe}): {error}. '
           'Виправлення: pixi run robot_deps (ставить pymavlink=={version} у середовище bgslibrary); '
           'запускайте інструменти лише в середовищі bgslibrary: pixi run <задача> або '
           'bgslibrary\\.pixi\\envs\\default\\python.exe -m tools.<інструмент>, не звичайним python.')


SDL_MESSAGE = ('Помилка: pysdl2 (SDL2 для джойстика) не імпортується в цьому Python ({exe}): {error}. '
               'Виправлення: pixi run robot_deps (ставить pysdl2=={version} і pysdl2-dll=={dll} у середовище '
               'bgslibrary); запускайте інструменти лише в середовищі bgslibrary.')


AV_MESSAGE = ('Помилка: PyAV (av) не імпортується в цьому Python ({exe}): {error}. '
              'Виправлення: pixi run robot_deps (ставить av=={version} у середовище bgslibrary).')


def require_av():
    try:
        import av  # noqa: F401
    except ImportError as exc:
        _fail(AV_MESSAGE.format(exe=sys.executable, error=exc, version=AV_VERSION))


def require_pymavlink():
    try:
        import pymavlink  # noqa: F401
    except ImportError as exc:
        _fail(MESSAGE.format(exe=sys.executable, error=exc, version=PYMAVLINK_VERSION))


def require_sdl2():
    try:
        import sdl2  # noqa: F401
    except ImportError as exc:
        _fail(SDL_MESSAGE.format(exe=sys.executable, error=exc, version=PYSDL2_VERSION, dll=PYSDL2_DLL_VERSION))


def _fail(line):
    if True:
        try:
            print(line, file=sys.stderr, flush=True)
        except UnicodeEncodeError:            # a console code page without Cyrillic
            sys.stderr.buffer.write(line.encode('utf-8') + b'\n')
            sys.stderr.flush()
        sys.exit(EXIT_NO_PYMAVLINK)
