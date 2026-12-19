"""Robot profiles (S6.10.1): a human name instead of an address, `pixi run teleop robot1`.

    store = ProfileStore()                       # robot_profiles.json in the robot settings folder, never the repo
    store.add('robot1', 'tcp_client', '100.64.1.204', 15760)
    resolved = resolve(['robot1'], store, target_sysid=0)     # or ['tcp_client', HOST, PORT] / ['tcp:HOST:PORT']
    resolved.settings                            # robot.settings.LinkSettings
    resolved.name                                # 'robot1', or None for a raw connection
    resolved.hint                                # «збережіть профіль: ...» for a raw connection no profile has

A profile is only the human name: the RC mapping, the vehicle-config cache and the link-loss «так» stay keyed by the
robot's identity (sysid + board uid, robot.vehicle_config), so two profiles that reach the same robot share them.
`cameras` (name, url, role main | extra) is stored for the UI stage and not used yet.

File: {"version": 1, "profiles": {"robot1": {"transport": ..., "host": ..., "port": ..., "sysid": 0, "notes": "",
"cameras": []}}}. A missing file is an empty store; an unreadable one too, with a warning (and it is copied to
robot_profiles.json.bad-<time> before the next save, never silently overwritten).
"""
import dataclasses
import json
import logging
import os
import re
import threading
import time

from robot import privacy
from robot.privacy import connection_text
from robot.settings import PYMAVLINK_PREFIXES, TRANSPORTS, default_robot_settings_dir, parse_connection, settings_for

log = logging.getLogger(__name__)

PROFILES_FILE = 'robot_profiles.json'
FORMAT_VERSION = 1
NAME_RE = re.compile(r'^[\w.-]{1,40}$')
CAMERA_ROLES = ('main', 'extra', 'sub')      # sub: the main camera's sub stream (S7 V6 «слабкий зв'язок»)
ADD_HINT = 'pixi run robot_profile add'


@dataclasses.dataclass(frozen=True)
class Camera:
    name: str
    url: str
    role: str = 'main'


@dataclasses.dataclass(frozen=True)
class RobotProfile:
    name: str
    transport: str
    host: str
    port: int
    sysid: int = 0                    # 0 = the first vehicle that answers
    notes: str = ''
    cameras: tuple = ()               # Camera, reserved for the UI stage

    def settings(self, **overrides):
        """LinkSettings for this profile; a target_sysid override of 0 keeps the profile's sysid."""
        overrides = dict(overrides)
        if not overrides.get('target_sysid'):
            overrides['target_sysid'] = self.sysid
        return settings_for(self.transport, self.host, self.port, **overrides)

    def connection(self, show=False):
        """'tcp_client 100.64.*.* ****' (masked unless show)."""
        return connection_text(self.transport, self.host, self.port, show=show)

    def to_json(self):
        return {'transport': self.transport, 'host': self.host, 'port': self.port, 'sysid': self.sysid,
                'notes': self.notes, 'cameras': [dataclasses.asdict(c) for c in self.cameras]}

    @classmethod
    def from_json(cls, name, data):
        cameras = tuple(Camera(str(c['name']), str(c['url']), str(c.get('role', 'main')))
                        for c in data.get('cameras') or ())
        for camera in cameras:
            if camera.role not in CAMERA_ROLES:
                raise ValueError('camera {!r}: role must be main or extra'.format(camera.name))
        profile = cls(name, str(data['transport']), str(data['host']), int(data['port']), int(data.get('sysid', 0)),
                      str(data.get('notes', '') or ''), cameras)
        profile.settings()                # validates transport / host / port / sysid
        return profile


def check_name(name):
    """ValueError (Ukrainian) for a name that cannot be a profile: it must not look like a connection."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError('назва профілю: 1–40 літер, цифр, «-», «_» або «.» без пробілів і «:», а не {!r}'.format(name))
    if name in TRANSPORTS or name in PYMAVLINK_PREFIXES or name.startswith('-'):
        raise ValueError('назва профілю {!r} збігається з назвою транспорту: виберіть іншу'.format(name))
    return name


class ProfileStore:
    """robot_profiles.json in the robot settings folder; thread-safe; read errors give an empty store + warning."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), PROFILES_FILE)
        self.warning = None               # the last read problem in words (for the tools to print), or None
        self._lock = threading.Lock()

    # -- reading -----------------------------------------------------------------------------------
    def _read(self):
        """(profiles {name: RobotProfile}, ok): ok False when the file exists but cannot be used."""
        self.warning = None
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}, True
        except (OSError, ValueError) as exc:
            return self._bad('файл профілів {} не читається ({}): профілів немає'.format(self.path, exc))
        if not isinstance(data, dict) or not isinstance(data.get('profiles'), dict):
            return self._bad('файл профілів {} не того формату: профілів немає'.format(self.path))
        version = data.get('version')
        if version != FORMAT_VERSION:
            return self._bad('файл профілів {}: версія формату {!r}, програма знає {}: профілів немає'.format(
                self.path, version, FORMAT_VERSION))
        profiles, ok = {}, True
        for name, entry in data['profiles'].items():
            try:
                if not isinstance(entry, dict):
                    raise ValueError('запис має бути об’єктом JSON')
                profiles[name] = RobotProfile.from_json(check_name(name), entry)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self.warning = 'профіль {!r} у {} пропущено: {}'.format(name, self.path, exc)
                log.warning(self.warning)
                ok = False                # the next save keeps the whole file aside (.bad-<time>) first
        return profiles, ok

    def _bad(self, text):
        self.warning = text
        log.warning(text)
        return {}, False

    def all(self):
        with self._lock:
            return self._read()[0]

    def names(self):
        return sorted(self.all())

    def get(self, name):
        """The profile, or ValueError listing the known names (Ukrainian)."""
        profiles = self.all()
        if name in profiles:
            return profiles[name]
        known = ', '.join(sorted(profiles)) if profiles else 'профілів ще немає'
        problem = '; увага: ' + self.warning if self.warning else ''
        raise ValueError('профіль «{}» не знайдено (відомі: {}){}. Додати: {} {} <транспорт> <адреса> <порт>'.format(
            name, known, problem, ADD_HINT, name))

    def find(self, transport, host, port):
        """Names of the profiles with this connection (sorted)."""
        return sorted(n for n, p in self.all().items()
                      if (p.transport, p.host.lower(), p.port) == (transport, str(host).lower(), int(port)))

    # -- writing -----------------------------------------------------------------------------------
    def _write(self, profiles, ok):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if not ok and os.path.exists(self.path):          # never lose a file we could not read
            backup = '{}.bad-{}'.format(self.path, time.strftime('%Y%m%d-%H%M%S'))
            os.replace(self.path, backup)
            log.warning('unreadable robot profiles file kept as %s', backup)
        data = {'version': FORMAT_VERSION, 'profiles': {n: profiles[n].to_json() for n in sorted(profiles)}}
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)

    def add(self, profile, overwrite=False):
        """Save a RobotProfile (validated); ValueError if the name exists and not overwrite."""
        check_name(profile.name)
        profile.settings()
        with self._lock:
            profiles, ok = self._read()
            if profile.name in profiles and not overwrite:
                raise ValueError('профіль «{}» уже є; щоб замінити: --force'.format(profile.name))
            profiles[profile.name] = profile
            self._write(profiles, ok)
        return profile

    def rename(self, old, new):
        check_name(new)
        with self._lock:
            profiles, ok = self._read()
            if old not in profiles:
                raise ValueError('профіль «{}» не знайдено'.format(old))
            if new in profiles:
                raise ValueError('профіль «{}» уже є'.format(new))
            profiles[new] = dataclasses.replace(profiles.pop(old), name=new)
            self._write(profiles, ok)

    def remove(self, name):
        with self._lock:
            profiles, ok = self._read()
            if name not in profiles:
                raise ValueError('профіль «{}» не знайдено'.format(name))
            del profiles[name]
            self._write(profiles, ok)


def profile_from_words(name, words, sysid=0, notes=''):
    """RobotProfile from `add NAME TRANSPORT HOST PORT`, `add NAME tcp:HOST:PORT` or (S9.1) `add NAME serial COM5
    57600`."""
    check_name(name)
    if len(words) == 3 and words[0] == 'serial':
        settings = settings_for(*words)
        if not settings.baud:
            raise ValueError('serial: потрібна швидкість (бод), наприклад serial {} 57600'.format(words[1]))
    elif len(words) == 3:
        if words[0] not in TRANSPORTS:
            raise ValueError('транспорт має бути одним із {}, а не {!r}'.format(', '.join(TRANSPORTS), words[0]))
        settings = settings_for(*words)
    elif len(words) == 1:
        settings = parse_connection(words[0])
    else:
        raise ValueError('потрібно ТРАНСПОРТ АДРЕСА ПОРТ або один рядок tcp:АДРЕСА:ПОРТ')
    return RobotProfile(name, settings.transport, settings.host, settings.port, sysid, notes)


@dataclasses.dataclass(frozen=True)
class Resolved:
    settings: object                  # LinkSettings
    name: str = None                  # the profile name, None for a raw connection
    hint: str = None                  # raw connection that no profile has: how to save one


def _register_words(words):
    parts = words[0].split() if len(words) == 1 and len(words[0].split()) == 3 else words
    if parts and parts[0] == 'serial':
        return                        # S9.1: a COM port name is not secret
    if len(parts) == 3:
        privacy.register(parts[1])
    elif len(parts) == 1 and ':' in parts[0]:
        host = parts[0].partition(':')[2].rpartition(':')[0]
        if host:
            privacy.register(host)


def resolve(words, store=None, **overrides):
    """The connection from a command line: a profile name, TRANSPORT HOST PORT, or a pymavlink string. Raises
    ValueError (a profile name the store does not know: the known names listed)."""
    words = list(words)
    _register_words(words)                # before parsing: an error message never shows the host (S6.10.2)
    if len(words) == 1 and len(words[0].split()) == 1 and ':' not in words[0] and words[0] not in TRANSPORTS:
        store = store if store is not None else ProfileStore()
        profile = store.get(words[0])
        if profile.transport != 'serial':
            privacy.register(profile.host, profile.port, profile.name)    # S6.10.2: shown as «robot1»
        return Resolved(profile.settings(**overrides), profile.name)
    if len(words) == 2 and words[0] == 'serial':
        settings = settings_for('serial', words[1], 0, **overrides)       # S9.1: the baud is detected
    elif len(words) == 3:
        if words[0] not in TRANSPORTS:
            raise ValueError('transport must be one of {}, got {!r}'.format(', '.join(TRANSPORTS), words[0]))
        settings = settings_for(*words, **overrides)
    elif len(words) == 1:
        settings = parse_connection(words[0], **overrides)
    else:
        raise ValueError('expected a profile name, TRANSPORT HOST PORT or one pymavlink string')
    store = store if store is not None else ProfileStore()
    names = store.find(settings.transport, settings.host, settings.port)
    if settings.transport != 'serial':
        privacy.register(settings.host, settings.port, names[0] if names else None)
    if names:                         # the same connection as a saved profile: shown under its name
        return Resolved(settings, names[0])
    hint = 'збережіть профіль: {} <назва> {}  (потім: pixi run teleop <назва>)'.format(
        ADD_HINT, connection_text(settings.transport, settings.host, settings.port))
    return Resolved(settings, None, hint)
