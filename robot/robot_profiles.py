"""Robot profiles (S6.10.1): a human name instead of an address, `pixi run teleop robot1`.

    store = ProfileStore()                       # robot_profiles.json in the robot settings folder, never the repo
    store.add('robot1', 'tcp_client', '100.64.0.10', 15760)
    resolved = resolve(['robot1'], store, target_sysid=0)     # or ['tcp_client', HOST, PORT] / ['tcp:HOST:PORT']
    resolved.settings                            # robot.settings.LinkSettings
    resolved.name                                # 'robot1', or None for a raw connection
    resolved.hint                                # «збережіть профіль: ...» for a raw connection no profile has

A profile is only the human name: the RC mapping, the vehicle-config cache and the link-loss «так» stay keyed by the
robot's identity (sysid + board uid, robot.vehicle_config), so two profiles that reach the same robot share them.
`cameras` (robot.cameras.Camera: name, HD / SD URL without the password, role main | extra, transport, the shown
stream), `layout`, `detector_camera` and `control` (S10 U5: the teleop options of this robot, saved per profile; a
console key still overrides them for one run) and `macros` (S10 U6, ui.bindings) are the S10 UI's: `profile.camera_setup` / `profile.with_camera_setup(setup)`.
Old files load (a camera's "url" is its HD URL, a "sub" camera the main one's SD URL); the keys are written only when
set, so an older program still reads the file.

S9.2: `add robot1 HOST PORT` / `add robot1 serial` detect the connection (robot.autodetect) and save the concrete result
with "detected": true, "detected_at" (local time) and "typed" (what was typed, for `robot_profile detect`); the tools
use the saved connection (no detection on every start). A raw `HOST PORT` on a tool's command line is detected each run.

S17: a profile has a type (RobotProfile.type: auto, udp_client, udp_listen, tcp_client, tcp_listen, serial), the robot's IP and
one port. An old file loads by itself (_old_connection), nothing is written for it; the first write keeps one copy,
robot_profiles.json.before-s17. The old keys stay with the nearest old meaning, so the program before S17 reads the file:
"type" (and "method", "this_pc_port", "id") are the new ones. The sysid is only the identity expected behind the address.

File: {"version": 2, "types": 1, "profiles": {"robot1": {"type": "auto", "transport": "udp", "host": ..., "port": ..., "local_port": ...,
"sysid": 0, "notes": "", "cameras": [], ["detected": true, "detected_at": "2026-12-19 14:02", "typed": "100.64.0.10 14550"]}}}.
A missing file is an empty store; an unreadable one too, with a warning (and it is copied to
robot_profiles.json.bad-<time> before the next save, never silently overwritten).
"""
import dataclasses
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time

from robot import heard, privacy
from robot.cameras import LEGACY_ROLES, Camera, CameraSetup, Layout, cameras_from_json  # noqa: F401 (Camera re-exported)
from robot.known_board import KnownRobots, new_ident
from robot.privacy import connection_text
from robot.settings import (LISTEN_TRANSPORTS, METHODS, PYMAVLINK_PREFIXES, TRANSPORTS, LinkSettings, default_robot_settings_dir, is_loopback,
                            parse_connection, settings_for)

log = logging.getLogger(__name__)

PROFILES_FILE = 'robot_profiles.json'
FORMAT_VERSION = 2
TYPES = ('auto', *METHODS, 'serial')         # S17: the types of a profile
SIM = ('sim', 'udp_client', '127.0.0.1', 14560)
NEW_WORDS = ('auto', 'tcp_listen')           # ... of which a profile from before S17 may have the name
NAME_RE = re.compile(r'^[\w.-]{1,40}$')
CAMERA_ROLES = LEGACY_ROLES                  # sub (S7 V6) is read and merged into the main camera's SD URL
ADD_HINT = 'pixi run robot_profile add'


@dataclasses.dataclass(frozen=True)
class RobotProfile:
    name: str
    transport: str                    # a type, or 'udp' = with an address udp_client, without one udp_listen (LinkSettings)
    host: str                         # the robot
    port: int                         # of the robot (client types), of this PC (listen types), of both (auto); serial: baud
    sysid: int = 0                    # S17: the robot expected if several answer behind the address; it filters nothing else
    notes: str = ''
    cameras: tuple = ()               # robot.cameras.Camera (S10 U3)
    detected: bool = False            # S9.2: found by robot.autodetect (not typed as a transport)
    detected_at: str = ''             # S9.2: when ('2026-12-19 14:02', local time)
    typed: str = ''                   # S9.2: what the user typed ('HOST PORT', 'serial'): robot_profile detect reuses it
    layout: Layout = Layout()         # S10 U3: the camera layout saved for this robot
    detector_camera: str = ''         # S10 U3: the camera the detector runs on ('' = the main one)
    extra_paused: bool = False        # S10 U3: «пауза додаткових камер»
    control: tuple = ()               # S10 U5: teleop options of this robot ((dest, value), ...), the console keys
    macros: tuple = ()                # S10 U6: the window's macros for this robot (raw JSON dicts; ui.bindings reads)

    local_port: int = None            # None: what the type says (robot.settings.LinkSettings)
    bind_host: str = '0.0.0.0'
    stream_options: tuple = ()       # shared by every camera and both streams, never endpoints
    ident: str = dataclasses.field(default='', compare=False)     # S17: robot.known_board keeps what it learned under it
    method: str = ''                 # S17 auto: how the robot was reached (robot.known_board knows it better)

    def __post_init__(self):
        """The fields as LinkSettings has them; 'udp' without an address is the type udp_listen."""
        if self.transport not in TYPES + ('udp',):
            if self.local_port is None:
                object.__setattr__(self, 'local_port', 14550)
            return                       # «без робота»; an unknown one: validate() names it
        transport, host, port, local, bind = self.transport, self.host, self.port, self.local_port, self.bind_host
        if transport == 'udp' and not host:
            transport, port = 'udp_listen', local or 14550
        if transport == 'udp_listen' and is_loopback(bind) and not host:
            host = bind                  # only this PC itself can write to a loopback address (parse_connection)
        s = LinkSettings(transport, host, port, None if transport in LISTEN_TRANSPORTS else local, bind_host=bind)
        for field in ('transport', 'host', 'port', 'local_port'):
            object.__setattr__(self, field, getattr(s, field))
        if (self.name, transport, host, port) == SIM:
            object.__setattr__(self, 'transport', transport)         # the built-in simulator stays as it was

    @property
    def type(self):
        """One of TYPES."""
        return 'udp_client' if self.transport == 'udp' else self.transport          # (LinkSettings calls it 'udp')

    @property
    def old_local_port(self):
        """The port of this PC when it is not what the type says (an old profile with two ports, `udp PORT HOST PORT`), else 0."""
        usual = 0 if is_loopback(self.host) else self.port
        return self.local_port if self.type in ('auto', 'udp_client') and self.local_port != usual else 0

    def with_connection(self, kind, host, port):
        """The same profile with this type, address and port. Another connection is another robot: nothing that was known
        about the old one stays; the port of this PC of an old profile stays until the type or the port changes."""
        host, port = host.strip(), int(port)
        if (kind, host.lower(), port) == (self.type, self.host.lower(), self.port):
            return self
        same = (kind, port) == (self.type, self.port)
        return dataclasses.replace(self, transport=kind, host=host, port=port, sysid=0, method='', detected=False, detected_at='',
                                   typed='', bind_host=self.bind_host if same else '0.0.0.0',
                                   local_port=self.old_local_port or None if same else None)

    @property
    def camera_setup(self):
        return CameraSetup(tuple(self.cameras), self.layout, self.detector_camera, self.extra_paused)

    def with_camera_setup(self, setup):
        return dataclasses.replace(self, cameras=tuple(setup.cameras), layout=setup.layout,
                                   detector_camera=setup.detector_camera, extra_paused=setup.extra_paused)

    def settings(self, **overrides):
        """LinkSettings for this profile. Its sysid chooses only between several robots behind its address."""
        if not self.name:
            raise ValueError('профіль «без робота» не має підключення')
        overrides = dict(overrides)
        overrides.setdefault('expected_sysid', self.sysid)
        overrides.setdefault('first_method', self.method if self.type == 'auto' else '')
        if self.type not in ('tcp_client', 'serial'):
            overrides.setdefault('local_port', self.local_port)
            overrides.setdefault('bind_host', self.bind_host)
        return settings_for(self.transport, self.host, self.port, **overrides)

    @property
    def endpoint(self):
        """What makes it this robot: another type, IP or port is another robot (its board is learned anew)."""
        return self.type, self.host.lower(), self.port, self.local_port, self.bind_host

    def connection(self, show=False):
        """'tcp_client 100.64.*.* ****' (masked unless show)."""
        return connection_text(self.transport, self.host, self.port, show=show, local_port=self.local_port)

    def _connection_json(self):
        """The connection for the file: the old keys with the nearest old meaning, and the new ones."""
        kind, data = self.type, {}
        if not self.name or kind == 'serial':
            return dict(transport=self.transport, host=self.host, port=self.port)
        data['type'] = kind
        if self.method:
            data['method'] = self.method
        if self.old_local_port:
            data['this_pc_port'] = self.old_local_port
        if self.host and (kind.startswith('tcp') or self.method.startswith('tcp')):
            return dict(data, transport='tcp_client', host=self.host, port=self.port)
        if not self.host:                    # a listen type: the old program heard anybody on that port
            return dict(data, transport='udp', host='', port=0, local_port=self.port, bind_host=self.bind_host)
        if not self.local_port:              # this PC itself; the old built-in «sim» is this very entry
            return dict(data, transport='udp_client', host=self.host, port=self.port)
        return dict(data, transport='udp', host=self.host, port=self.port, local_port=self.local_port, bind_host=self.bind_host)

    def to_json(self):
        data = dict(self._connection_json(), sysid=self.sysid, notes=self.notes, cameras=[c.to_json() for c in self.cameras])
        if self.stream_options:
            data['stream_options'] = dict(self.stream_options)
        if self.ident:
            data['id'] = self.ident
        if self.layout != Layout():       # S10 U3 keys only when used
            data['layout'] = self.layout.to_json()
        if self.detector_camera:
            data['detector_camera'] = self.detector_camera
        if self.extra_paused:
            data['extra_paused'] = True
        if self.control:                  # S10 U5 key only when used
            data['control'] = dict(self.control)
        if self.macros:                   # S10 U6 key only when used
            data['macros'] = [dict(m) for m in self.macros]
        if self.detected:                 # S9.2 keys only when used: older programs read the file as before
            data.update(detected=True, detected_at=self.detected_at, typed=self.typed)
        return data

    def detected_text(self, show=False):
        """Mask the original input even when it differs from the stored endpoint."""
        if not self.detected:
            return ''
        typed = self.typed or '?'
        if self.transport != 'serial' and typed not in ('?', '14550'):
            if show:
                privacy.register_arguments(typed.split(), targets=True)       # mask() must find it again
            else:
                typed = privacy.PORT_MASK
        return 'визначено автоматично {} з «{}»'.format(self.detected_at or '(час невідомий)', typed)

    @classmethod
    def from_json(cls, name, data):
        cameras = cameras_from_json(data.get('cameras'))
        kind, host, port, local, bind, method = (_new_connection if data.get('type') in TYPES else _old_connection)(data)
        profile = cls(name, kind, host, port, int(data.get('sysid', 0)),
                      str(data.get('notes', '') or ''), cameras, bool(data.get('detected', False)),
                      str(data.get('detected_at', '') or ''), str(data.get('typed', '') or ''),
                      Layout.from_json(data.get('layout')), str(data.get('detector_camera', '') or ''),
                      bool(data.get('extra_paused', False)), _control_from_json(data.get('control')),
                      _macros_from_json(data.get('macros')), local, bind, tuple(data.get('stream_options', {}).items()),
                      str(data.get('id') or ''), method)
        if name and not profile.ident:    # an old file: the same id in every process, kept once it is written
            text = '|'.join(str(x) for x in (name, *profile.endpoint))
            profile = dataclasses.replace(profile, ident=hashlib.sha256(text.encode('utf-8')).hexdigest()[:32])
        profile.validate()
        return profile

    def validate(self):
        if self.name:
            check_name(self.name, new=False)
            self.settings()
        elif self.name != '' or self.transport or self.host or self.port or self.sysid:
            raise ValueError('профіль «без робота» не може мати підключення')


def _new_connection(data):
    """(transport, host, port, port of this PC, bind address, method) of an entry with a "type"."""
    method = str(data.get('method') or '')
    local = data.get('this_pc_port')
    return (data['type'], str(data['host']), int(data['port']) or int(data.get('local_port', 0)), int(local) if local else None,
            str(data.get('bind_host', '0.0.0.0')), method if method in METHODS else '')


def _old_connection(data):
    """The same of an entry from before S17: UDP with an address and one number on both sides is the type auto that knows its
    method; with two numbers it stays UDP client and keeps the port of this PC."""
    kind, host, port = str(data['transport']), str(data['host']), int(data['port'])
    bind = str(data.get('bind_host', '0.0.0.0'))
    if kind == 'udp_listen':                 # version 1: HOST was our own address
        return kind, '', port, None, host or bind, ''
    if kind not in ('udp', 'udp_client') or not host:
        return kind, host, port, int(data.get('local_port', 14550)) if kind == 'udp' else None, bind, ''
    if kind == 'udp_client' and is_loopback(host):       # a simulator on this PC (the built-in «sim»): a free port
        return kind, host, port, None, bind, ''
    local = int(data.get('local_port', 14550))
    if local == port:
        return 'auto', host, port, None, bind, 'udp_client'
    return kind, host, port, local, bind, ''


def _control_from_json(data):
    """S10 U5: {dest: value} of plain values; anything else is dropped with a warning (never a crash on load)."""
    if not isinstance(data, dict):
        if data is not None:
            log.warning('profile control options ignored: not an object')
        return ()
    pairs = []
    for key, value in sorted(data.items()):
        if isinstance(key, str) and isinstance(value, (bool, int, float, str)):
            pairs.append((key, value))
        else:
            log.warning('profile control option %r ignored', key)
    return tuple(pairs)


def _macros_from_json(data):
    """S10 U6: the macros as stored (dicts with name and steps); not a list = none, with a warning."""
    if data is None:
        return ()
    if not isinstance(data, list):
        log.warning('profile macros ignored: not a list')
        return ()
    return tuple(item for item in data if isinstance(item, dict))


def check_name(name, new=True):
    """ValueError (Ukrainian) for a name that cannot be a profile: it must not look like a connection. new=False: the name
    of a saved profile, which may be older than the words of S17."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError('назва профілю: 1–40 літер, цифр, «-», «_» або «.» без пробілів і «:», а не {!r}'.format(name))
    if (name in TRANSPORTS or name in PYMAVLINK_PREFIXES or name.startswith('-')) and (new or name not in NEW_WORDS):
        raise ValueError('назва профілю {!r} збігається з назвою транспорту: виберіть іншу'.format(name))
    return name


class ProfileStore:
    """robot_profiles.json in the robot settings folder; thread-safe; read errors give an empty store + warning."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), PROFILES_FILE)
        self.known = KnownRobots(os.path.dirname(self.path))
        self.warning = None               # the last read problem in words (for the tools to print), or None
        self._lock = threading.Lock()

    @property
    def known_directory(self):
        """The folder of the robot settings this store lives in (identities, wheel mappings)."""
        return os.path.dirname(self.path)

    # -- reading -----------------------------------------------------------------------------------
    def _read(self):
        """(profiles {name: RobotProfile}, ok): ok False when the file exists but cannot be used."""
        self.warning = None
        self._v1 = self._before_s17 = False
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
        self._v1 = version == 1
        self._before_s17 = 'types' not in data
        if version not in (1, FORMAT_VERSION):
            return self._bad('файл профілів {}: версія формату {!r}, програма знає {}: профілів немає'.format(
                self.path, version, FORMAT_VERSION))
        profiles, ok = {}, True
        for name, entry in data['profiles'].items():
            try:
                if not isinstance(entry, dict):
                    raise ValueError('запис має бути об’єктом JSON')
                profiles[name] = RobotProfile.from_json(name, entry)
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
        """Connection choices for robot tools. The empty name is reserved for cameras only."""
        with self._lock:
            profiles = self._read()[0]
            profiles.pop('', None)
            return profiles

    def names(self):
        return sorted(self.all())

    def stream_options(self, name):
        """Read-only checks must not trigger camera migration or any other writes."""
        with self._lock:
            profile = self._read()[0].get(name)
            return dict(profile.stream_options) if profile else {}

    def get(self, name):
        """The profile, or ValueError listing the known names (Ukrainian)."""
        if name == '':
            return self._camera_profile()
        profiles = self.all()
        if name in profiles:
            return profiles[name]
        known = ', '.join(sorted(profiles)) if profiles else 'профілів ще немає'
        problem = '; увага: ' + self.warning if self.warning else ''
        raise ValueError('профіль «{}» не знайдено (відомі: {}){}. Додати: {} {} <транспорт> <адреса> <порт>'.format(
            name, known, problem, ADD_HINT, name))

    def _camera_profile(self):
        """Import cameras.json once. An empty saved camera list still counts as migrated."""
        from robot.cameras import NoRobotCameras
        from robot.camera_secrets import CameraSecrets
        with self._lock:
            profiles, ok = self._read()
            if '' in profiles:
                return profiles['']
            if not ok:
                raise ValueError(self.warning)
            directory = os.path.dirname(self.path)
            legacy = NoRobotCameras(directory)
            profile = RobotProfile('', '', '', 0)
            if not os.path.exists(legacy.path):
                return profile
            setup = legacy.load()
            if legacy.warning:
                raise ValueError(legacy.warning)
            secrets = CameraSecrets(directory)
            cameras = tuple(dataclasses.replace(c, hd_url=secrets.save_url(c.hd_url), sd_url=secrets.save_url(c.sd_url))
                            for c in setup.cameras)
            profiles[''] = profile.with_camera_setup(dataclasses.replace(setup, cameras=cameras))
            self._write(profiles, ok)
            return profiles['']

    def find(self, transport, host, port, local_port=14550, bind_host='0.0.0.0'):
        """Names of the profiles with this connection (sorted); a profile of the type auto has every network one."""
        want = RobotProfile('', transport, host, int(port), local_port=local_port, bind_host=bind_host)

        def fits(p):
            if (p.host.lower(), p.port) != (want.host.lower(), want.port):
                return False
            if p.type == 'auto' and want.host and want.type in METHODS:
                return want.type != 'udp_client' or p.local_port == want.local_port
            return p.type == want.type and (want.type != 'udp_client' or (p.local_port, p.bind_host) == (local_port, bind_host))
        return sorted(n for n, p in self.all().items() if fits(p))

    def worked_before(self, profile):
        """Was a robot ever reached through this connection? An old profile: its board is in the identity memory."""
        from robot.mapping_transfer import known_keys          # lazy: it imports this module
        return self.known.get(profile.ident) is not None or bool(known_keys(profile.settings(), self.known_directory))

    def same_connection(self, kind, host, port, but=None):
        """Names of the other profiles with this type, address and port (sorted)."""
        return sorted(n for n, p in self.all().items()
                      if n != but and (p.type, p.host.lower(), p.port) == (kind, host.strip().lower(), int(port)))

    # -- writing -----------------------------------------------------------------------------------
    def _write(self, profiles, ok):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        for old, suffix in ((self._v1, '.v1-backup'), (self._before_s17, '.before-s17')):
            if not old:
                continue
            try:
                with open(self.path, 'rb') as src, open(self.path + suffix, 'xb') as backup:
                    backup.write(src.read())
            except FileExistsError:
                log.info('the existing copy of the profiles (%s) is kept', suffix)
        if not ok and os.path.exists(self.path):          # never lose a file we could not read
            backup = '{}.bad-{}'.format(self.path, time.strftime('%Y%m%d-%H%M%S'))
            os.replace(self.path, backup)
            log.warning('unreadable robot profiles file kept as %s', backup)
        data = {'version': FORMAT_VERSION, 'types': 1, 'profiles': {n: self._learned(profiles[n]).to_json() for n in sorted(profiles)}}
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)

    def _learned(self, profile):
        """The method the teleop process found, so that the program before S17 gets the transport that works."""
        known = self.known.get(profile.ident) if profile.type == 'auto' and profile.ident else None
        return dataclasses.replace(profile, method=known.method) if known is not None and known.method in METHODS else profile

    def add(self, profile, overwrite=False, previous=None):
        """Save a RobotProfile (validated); ValueError if the name exists and not overwrite."""
        profile.validate()
        with self._lock:
            profiles, ok = self._read()
            if profile.name and profile.name not in profiles:
                check_name(profile.name)
            if previous is not None:
                if profiles.get(previous.name) != previous:
                    raise ValueError('профіль змінився, відкрийте його ще раз')
                del profiles[previous.name]
            if profile.name in profiles and not overwrite:
                raise ValueError('профіль «{}» уже є; щоб замінити: --force'.format(profile.name))
            forget = None
            if profile.name:
                old = previous or profiles.get(profile.name)
                same = old is not None and old.endpoint == profile.endpoint
                profile = dataclasses.replace(profile, ident=old.ident if same else new_ident())
                if old is not None and not same:
                    forget = old.ident                # S17: another type, IP or port: from zero
            profiles[profile.name] = profile
            self._write(profiles, ok)
            if forget:                                # only now: a file that was not written keeps its robot
                self.known.forget(forget)
        return profile

    def rename(self, old, new):
        check_name(old, new=False)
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
        check_name(name, new=False)
        with self._lock:
            profiles, ok = self._read()
            if name not in profiles:
                raise ValueError('профіль «{}» не знайдено'.format(name))
            gone = profiles.pop(name)
            self._write(profiles, ok)
            self.known.forget(gone.ident)


def profile_from_words(name, words, sysid=0, notes=''):
    """RobotProfile from `add NAME TRANSPORT HOST PORT`, `add NAME tcp:HOST:PORT` or (S9.1) `add NAME serial COM5
    57600`."""
    check_name(name)
    settings = parse_connection(' '.join(words) if words else 'udp 14550')
    if settings.transport == 'serial' and not settings.baud:
        raise ValueError('serial: потрібна швидкість (бод), наприклад serial {} 57600'.format(settings.host))
    return RobotProfile(name, settings.transport, settings.host, settings.port, sysid, notes,
                        local_port=settings.local_port, bind_host=settings.bind_host)


def profile_from_detection(name, detection, typed, sysid=0, notes=''):
    """S9.2: the RobotProfile of a detection that found the robot (ValueError with the table if it did not)."""
    check_name(name)
    if not detection.found:
        raise DetectionFailed(detection)
    settings = detection.settings(target_sysid=sysid)
    return RobotProfile(name, settings.transport, settings.host, settings.port, sysid or detection.sysid, notes,
                        local_port=settings.local_port, bind_host=settings.bind_host,
                        detected=True, detected_at=time.strftime('%Y-%m-%d %H:%M'), typed=' '.join(typed))


class DetectionFailed(ValueError):
    """S9.2: nothing found (or several robots): the message is the reason and the detection table."""

    def __init__(self, detection):
        self.detection = detection
        super().__init__('{}\n{}'.format(detection.failure_text(), '\n'.join(detection.table())))


@dataclasses.dataclass(frozen=True)
class Resolved:
    settings: object                  # LinkSettings
    name: str = None                  # the profile name, None for a raw connection
    hint: str = None                  # raw connection that no profile has: how to save one
    detection: object = None          # S9.2: robot.autodetect.Detection when the words asked for one
    detected: bool = False            # S9.2: a profile whose connection was detected (ConnectWatch hint)
    ident: str = ''                   # S17: the profile's id for robot.known_board


def remembered(settings, known):
    """S17: what the program learned about this robot: its number if several answer behind the address, the method that
    worked last time (type Auto)."""
    if known is None:
        return settings
    return dataclasses.replace(settings, expected_sysid=settings.expected_sysid or known.sysid,
                               first_method=known.method if settings.transport == 'auto' and known.method else settings.first_method)


def _register_words(words):
    parts = words[0].split() if len(words) == 1 and len(words[0].split()) == 3 else words
    if parts and parts[0] == 'serial':
        return                        # S9.1: a COM port name is not secret
    if len(parts) == 4 and parts[0] == 'udp':
        privacy.register(parts[2])
    elif len(parts) == 3:
        privacy.register(parts[1])
    elif len(parts) == 1 and ':' in parts[0]:
        host = parts[0].partition(':')[2].rpartition(':')[0]
        if host:
            privacy.register(host)


def console_ask(prompt):
    """The answer typed on a console; '' where nobody can type (the window's robot process, a pipe)."""
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return ''
        return input(prompt)
    except (EOFError, KeyboardInterrupt, AttributeError, ValueError):
        return ''


def name_robot(resolved, listener=None, ask=None):
    """S17: a connection without an address never picks a robot by itself. Listen a little, name who is heard (masked)
    and stop with a ValueError; with exactly one robot a console may answer «так»."""
    s = resolved.settings
    if s.method not in LISTEN_TRANSPORTS or s.host:
        return resolved
    rows = (listener or heard.listen_port)(s)
    start = 'не вказано IP робота: програма сама нікого не вибирає. '
    if not rows:
        raise ValueError(start + 'За {:.0f} с на порту {} нікого не чути; впишіть IP робота'.format(
            heard.LISTEN_S, privacy.PORT_MASK if s.local_port != 14550 else s.local_port))
    names = '; '.join('{} — {}, {}{}'.format(
        privacy.mask_host(r.ip), r.robot, 'ARM' if r.armed else 'DISARM',
        ' (два роботи з однаковим номером)' if r.twins else '') for r in rows)
    if len(rows) == 1 and not rows[0].twins:
        answer = (ask or console_ask)('Не вказано IP робота. На цьому порту чути одного: {}. Керувати ним? («так»): '.format(
            names))
        if answer.strip().lower() == 'так':
            privacy.register(rows[0].ip)
            return dataclasses.replace(resolved, settings=dataclasses.replace(
                s, transport=s.method, host=rows[0].ip, port=s.local_port, target_sysid=rows[0].sysid))
    raise ValueError(start + 'На цьому порту чути: {}. Впишіть IP свого робота'.format(names))


def resolve(words, store=None, detector=None, listener=None, ask=None, **overrides):
    """The connection from a command line (_resolve); one without an address is settled here: name_robot."""
    return name_robot(_resolve(words, store, detector, **overrides), listener, ask)


def _resolve(words, store=None, detector=None, **overrides):
    """The connection from a command line: a profile name, TRANSPORT HOST PORT, or a pymavlink string; S9.2: HOST PORT,
    auto HOST PORT, serial, serial COM5 are detected (detector: robot.autodetect.detect). Raises ValueError (a profile
    name the store does not know: the known names listed; DetectionFailed: the detection table)."""
    words = list(words)
    from robot import autodetect
    # Numeric profile names predate port-only discovery ("auto PORT" remains unambiguous), some names the words of S17.
    old_name = False
    if len(words) == 1 and (words[0].isdigit() or words[0] in NEW_WORDS):
        store = store if store is not None else ProfileStore()
        old_name = words[0] in store.names()
    kind = None if old_name else autodetect.detection_words(words)
    if kind is not None:
        return _resolve_detected(words, kind, store, detector or autodetect.detect, overrides)
    _register_words(words)                # before parsing: an error message never shows the host (S6.10.2)
    if old_name or len(words) == 1 and len(words[0].split()) == 1 and ':' not in words[0] and words[0] not in TRANSPORTS:
        store = store if store is not None else ProfileStore()
        profile = store.get(words[0])
        if profile.transport != 'serial':
            privacy.register_link(profile.settings(), profile.name)    # S6.10.2: shown as «robot1»
        typed = profile.typed.split()
        if profile.detected and len(typed) >= 2 and typed[-1].isdigit() and typed[-2] != 'serial':
            privacy.register(typed[-2], typed[-1])       # S9.2: the typed server address is masked too
        return Resolved(remembered(profile.settings(**overrides), store.known.get(profile.ident)), profile.name,
                        detected=profile.detected and profile.type != 'auto', ident=profile.ident)
    settings = parse_connection(' '.join(words), **overrides)
    store = store if store is not None else ProfileStore()
    names = store.find(settings.transport, settings.host, settings.port, settings.local_port, settings.bind_host)
    if settings.transport != 'serial':
        privacy.register_link(settings, names[0] if names else None)
    if names:                         # the same connection as a saved profile: shown under its name
        return Resolved(settings, names[0])
    hint = 'збережіть профіль: {} <назва> {}  (потім: pixi run teleop <назва>)'.format(
        ADD_HINT, privacy.describe(settings))
    return Resolved(settings, None, hint)


def _resolve_detected(words, kind, store, detector, overrides):
    """S9.2: detect, then as a raw connection (a saved profile with that connection is shown by its name)."""
    if kind[0] == 'network':
        privacy.register(kind[1], kind[2])
    detection = detector(words, sysid=overrides.get('target_sysid', 0))
    if not detection.found:
        raise DetectionFailed(detection)
    settings = detection.settings(**overrides)
    if settings.transport != 'serial':
        privacy.register_link(settings)
    store = store if store is not None else ProfileStore()
    names = store.find(settings.transport, settings.host, settings.port, settings.local_port, settings.bind_host)
    typed = ' '.join(w for w in words if w != 'auto')
    lines = ['Визначення підключення «{}»:'.format(typed)] + detection.table()
    if names:
        lines.append('Це підключення профілю «{}»'.format(names[0]))
    else:
        lines.append('збережіть профіль: {} <назва> {}  (потім: pixi run teleop <назва>)'.format(ADD_HINT, typed))
    return Resolved(settings, names[0] if names else None, '\n'.join(lines), detection)
