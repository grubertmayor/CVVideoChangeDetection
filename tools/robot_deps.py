"""The robot tools need pymavlink, pip-installed into the bgslibrary pixi env (it is not on conda-forge).

Every robot tool entry point calls require_pymavlink() before it imports pymavlink: when the import
fails (plain `python`, or a `pixi install` in bgslibrary dropped the pip package), it prints one line
with the fix and exits with EXIT_NO_PYMAVLINK instead of a traceback.
"""
import sys

PYMAVLINK_VERSION = '2.4.50'          # as pinned in requirements.txt and the robot_deps pixi task
EXIT_NO_PYMAVLINK = 6

MESSAGE = ('Помилка: pymavlink не імпортується в цьому Python ({exe}): {error}. '
           'Виправлення: pixi run robot_deps (ставить pymavlink=={version} у середовище bgslibrary); '
           'запускайте інструменти лише в середовищі bgslibrary: pixi run <задача> або '
           'bgslibrary\\.pixi\\envs\\default\\python.exe -m tools.<інструмент>, не звичайним python.')


def require_pymavlink():
    try:
        import pymavlink  # noqa: F401
    except ImportError as exc:
        line = MESSAGE.format(exe=sys.executable, error=exc, version=PYMAVLINK_VERSION)
        try:
            print(line, file=sys.stderr, flush=True)
        except UnicodeEncodeError:            # a console code page without Cyrillic
            sys.stderr.buffer.write(line.encode('utf-8') + b'\n')
            sys.stderr.flush()
        sys.exit(EXIT_NO_PYMAVLINK)
