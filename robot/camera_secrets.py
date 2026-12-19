"""S10 U3: camera passwords outside the profile file, encrypted with Windows DPAPI (user decision 2026-12-19).

    url_saved, password = split_password('rtsp://admin:secret@10.0.0.5:554/Streaming/Channels/102')
    # url_saved == 'rtsp://admin@10.0.0.5:554/Streaming/Channels/102' (goes into robot_profiles.json)
    secrets = CameraSecrets()                    # camera_secrets.json next to the profiles
    secrets.put(url_saved, password)             # encrypted for the current Windows user
    secrets.full_url(url_saved)                  # the URL with the password again (only in memory)

The key is the URL without its password, so two profiles that use the same camera share the password. The file
holds base64 DPAPI blobs only: another Windows user or another PC cannot decrypt them (the password is typed there
again). Profile export never contains passwords. Not Windows: passwords stay in memory for the session only.
"""
import base64
import ctypes
import json
import logging
import os
import re
import sys
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from robot.settings import default_robot_settings_dir

log = logging.getLogger(__name__)

SECRETS_FILE = 'camera_secrets.json'
FORMAT_VERSION = 1
_ENTROPY = b'Frameguard camera password v1'


def split_password(url):
    """(url without the password, password or ''). The user name stays; a URL without credentials is as is.
    The password is kept exactly as typed (percent-escapes included), so join_password gives the same URL back."""
    url = str(url or '').strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url, ''
    if parts.scheme.lower() == 'srt':
        return _split_srt(parts, url)
    # from the raw text, not urlsplit's netloc: a typed password may hold '#', '?' or '/', which end the netloc
    scheme, sep, rest = url.partition('://')
    at = rest.rfind('@')
    if not sep or at < 0 or ':' not in rest[:at]:
        return url, ''
    user, _colon, password = rest[:at].partition(':')
    if any(c in user for c in '/?#') or '/' in password:
        return url, ''                       # an '@' in the path (or a '/' in the password: see save_url)
    return '{}://{}{}'.format(scheme, user + '@' if user else '', rest[at + 1:]), password


SRT_PASSPHRASE = 'passphrase='
_AMBIGUOUS = re.compile(r'^[a-z][a-z0-9+.-]*://[^/@?#]*:[^@]*/[^@]*@', re.I)


def _split_srt(parts, url):
    """srt://: the secret is the query's passphrase=...; it is kept as 'passphrase=VALUE'."""
    pairs = parts.query.split('&') if parts.query else []
    secret = [pair for pair in pairs if pair.lower().startswith(SRT_PASSPHRASE)]
    if not secret:
        return url, ''
    rest = '&'.join(pair for pair in pairs if pair not in secret)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, rest, parts.fragment)), secret[0]


def join_password(url, password):
    """Put `password` (as split_password returned it) into `url` (which has no password; a user name is kept)."""
    if not password:
        return url
    parts = urlsplit(url)
    if parts.scheme.lower() == 'srt':
        query = '&'.join(part for part in (parts.query, password) if part)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    scheme, _sep, rest = url.partition('://')
    user, at, host_and_path = rest.partition('@')
    if not at:                               # no user name: the password alone
        user, host_and_path = '', rest
    return '{}://{}:{}@{}'.format(scheme, user, password, host_and_path)


class _Blob(ctypes.Structure):
    _fields_ = [('cbData', ctypes.c_uint32), ('pbData', ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buffer = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def dpapi_protect(data):
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    source, _keep = _blob(data)
    entropy, _keep2 = _blob(_ENTROPY)
    out = _Blob()
    if not crypt32.CryptProtectData(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0x1,
                                    ctypes.byref(out)):
        raise OSError('CryptProtectData: код {}'.format(ctypes.GetLastError()))
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def dpapi_unprotect(data):
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    source, _keep = _blob(data)
    entropy, _keep2 = _blob(_ENTROPY)
    out = _Blob()
    if not crypt32.CryptUnprotectData(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0x1,
                                      ctypes.byref(out)):
        raise OSError('CryptUnprotectData: код {} (інший користувач Windows або інший ПК?)'.format(
            ctypes.GetLastError()))
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


class CameraSecrets:
    """camera_secrets.json: {"version": 1, "passwords": {url without password: base64 DPAPI blob}}."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), SECRETS_FILE)
        self.available = sys.platform == 'win32'
        self._lock = threading.Lock()
        self._memory = {}                 # not Windows, or the file failed: this session only
        self.warning = None

    def _read(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except OSError:
            raise                            # locked for a moment (antivirus, backup): never rewritten then
        except ValueError as error:
            self.warning = 'файл паролів камер {} не читається ({}): паролі треба ввести знову'.format(
                self.path, error)
            log.warning('%s', self.warning)
            return None
        if not isinstance(data, dict) or data.get('version') != FORMAT_VERSION:
            self.warning = 'файл паролів камер {} не того формату: паролі треба ввести знову'.format(self.path)
            log.warning('%s', self.warning)
            return None
        passwords = data.get('passwords')
        return dict(passwords) if isinstance(passwords, dict) else {}

    def _set_aside(self):
        """An unreadable file is moved to .bad-<time> before a write, never overwritten (its passwords may
        still be recoverable, e.g. a file of a newer version)."""
        backup = '{}.bad-{}'.format(self.path, time.strftime('%Y%m%d-%H%M%S'))
        os.replace(self.path, backup)
        log.warning('camera passwords file was unreadable: kept as %s', backup)

    def _write(self, passwords):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        temporary = self.path + '.tmp'
        with open(temporary, 'w', encoding='utf-8') as f:
            json.dump({'version': FORMAT_VERSION, 'passwords': passwords}, f, indent=1)
        os.replace(temporary, self.path)

    def put(self, url_saved, password):
        """Remember the password of `url_saved` (a URL without password); '' forgets it."""
        with self._lock:
            if not self.available:
                self._memory[url_saved] = password
                return
            try:
                passwords = self._read()
                if passwords is None:
                    self._set_aside()
                    passwords = {}
                if password:
                    passwords[url_saved] = base64.b64encode(
                        dpapi_protect(password.encode('utf-8'))).decode('ascii')
                else:
                    passwords.pop(url_saved, None)
                self._write(passwords)
            except OSError as error:
                self.warning = 'пароль камери не збережено у файл ({}): лише до кінця сеансу'.format(error)
                log.warning('%s', self.warning)
                self._memory[url_saved] = password
                return
            self._memory.pop(url_saved, None)        # the file has it now: an older session-only copy is stale

    def get(self, url_saved):
        """The password ('' when none is known)."""
        with self._lock:
            if url_saved in self._memory:
                return self._memory[url_saved]
            if not self.available:
                return ''
            try:
                blob = (self._read() or {}).get(url_saved)
            except OSError as error:
                self.warning = 'файл паролів камер не читається ({}): камера без пароля'.format(error)
                log.warning('%s', self.warning)
                return ''
        if not blob:
            return ''
        try:
            return dpapi_unprotect(base64.b64decode(blob)).decode('utf-8')
        except (OSError, ValueError) as error:
            self.warning = 'пароль камери не розшифровано: {}'.format(error)
            log.warning('%s', self.warning)
            return ''

    def full_url(self, url_saved):
        """The URL to open: `url_saved` with its stored password (as is when none is stored)."""
        return join_password(url_saved, self.get(url_saved)) if url_saved else url_saved

    def save_url(self, url):
        """Split a typed URL: store its password, return the URL to save in a profile."""
        saved, password = split_password(url)
        if not password and _AMBIGUOUS.match(saved):
            raise ValueError('у паролі камери «/» (або «@» у шляху URL): запишіть «/» у паролі як %2F')
        if password:
            self.put(saved, password)
        return saved
