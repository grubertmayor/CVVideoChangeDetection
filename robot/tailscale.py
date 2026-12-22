"""Tailscale path to the robot (S6.6), optional: nothing here is needed when the `tailscale` CLI is missing.

    watch = TailscaleWatch('100.64.0.218', on_change=lambda old, new: ...).start()
    watch.path()            # TailscalePath snapshot: kind direct / relay / local / not_tailnet / unknown
    watch.path().short()    # 'TS direct 35 ms', 'TS relay fra 120 ms'
    watch.close()

A background thread runs `tailscale ping --c 1 --timeout T <host>` every interval_s (30 s) with a timeout,
never on the link's or the teleop's threads, so a slow or missing CLI never blocks control. The first check
also reads `tailscale status --json` to tell whether the host is a peer of this tailnet. Direct = the pong
came over a direct UDP endpoint (shown); relay = via a DERP region (Tailscale's TCP relay: adds latency,
less steady; docs/robot_sim.md, "Tailscale"). Errors are logged rate-limited and shown as kind 'unknown'.
"""
import dataclasses
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time

log = logging.getLogger(__name__)

CGNAT = ipaddress.ip_network('100.64.0.0/10')                     # Tailscale IPv4 addresses
TS_V6 = ipaddress.ip_network('fd7a:115c:a1e0::/48')
WINDOWS_CLI = r'C:\Program Files\Tailscale\tailscale.exe'
PONG = re.compile(r'pong from (?P<name>\S+) \((?P<ip>[^)]+)\) via (?P<via>\S+) in (?P<ms>[\d.]+)\s*ms')
DERP = re.compile(r'DERP\((?P<region>[^)]+)\)')
INTERVAL_S = 30.0
TIMEOUT_S = 5.0


@dataclasses.dataclass(frozen=True)
class TailscalePath:
    kind: str                         # direct / relay / local / not_tailnet / no_reply / unknown
    latency_ms: float = None
    endpoint: str = None              # direct: the peer's ip:port
    region: str = None                # relay: the DERP region code (fra, waw, ...)
    peer: str = None                  # its tailnet host name
    online: bool = None               # from tailscale status
    detail: str = None                # the CLI's text when it is not a pong
    checked_at: float = None          # time.perf_counter()

    def short(self):
        """For a status line: 'TS direct 35 ms', 'TS relay fra 120 ms', 'TS немає відповіді'."""
        ms = '' if self.latency_ms is None else ' {:.0f} ms'.format(self.latency_ms)
        if self.kind == 'direct':
            return 'TS direct' + ms
        if self.kind == 'relay':
            return 'TS relay {}{}'.format(self.region or '?', ms)
        if self.kind == 'local':
            return 'TS local'
        if self.kind == 'no_reply':
            return 'TS немає відповіді'
        if self.kind == 'not_tailnet':
            return None
        return 'TS ?'

    def journal_text(self):
        """«Tailscale: шлях до робота — напряму 35 мс (203.0.113.5:41641)» for a path change."""
        if self.kind == 'direct':
            return 'Tailscale: шлях до робота — напряму{} ({})'.format(
                '' if self.latency_ms is None else ' {:.0f} мс'.format(self.latency_ms), self.endpoint)
        if self.kind == 'relay':
            return ('Tailscale: шлях до робота — через ретранслятор DERP {}{} (більша затримка; UDP між вузлами '
                    'заблоковано? tailscale netcheck)'.format(
                        self.region, '' if self.latency_ms is None else ', {:.0f} мс'.format(self.latency_ms)))
        if self.kind == 'no_reply':
            return 'Tailscale: робот не відповідає на tailscale ping ({})'.format(self.detail or 'тайм-аут')
        if self.kind == 'local':
            return 'Tailscale: адреса робота — цей комп’ютер'
        return 'Tailscale: шлях невідомий ({})'.format(self.detail or '')


def is_tailnet_ip(host):
    """A Tailscale address (100.64.0.0/10 or fd7a:115c:a1e0::/48); False for names and other addresses."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip in CGNAT if ip.version == 4 else ip in TS_V6


def find_cli():
    """The tailscale executable, or None."""
    found = shutil.which('tailscale')
    if found:
        return found
    return WINDOWS_CLI if os.name == 'nt' and os.path.isfile(WINDOWS_CLI) else None


def parse_status(text, host):
    """(peer host name, online) of the peer with this address in `tailscale status --json`, else None."""
    data = json.loads(text)
    for peer in (data.get('Peer') or {}).values():
        if host in (peer.get('TailscaleIPs') or ()):
            return peer.get('HostName'), bool(peer.get('Online'))
    if host in ((data.get('Self') or {}).get('TailscaleIPs') or ()):
        return (data.get('Self') or {}).get('HostName'), True
    return None


def parse_ping(text, now=None):
    """TailscalePath from `tailscale ping --c 1` output."""
    pong = PONG.search(text)
    if pong:
        via, ms = pong.group('via'), float(pong.group('ms'))
        derp = DERP.fullmatch(via)
        if derp:
            return TailscalePath('relay', ms, region=derp.group('region'), peer=pong.group('name'), checked_at=now)
        return TailscalePath('direct', ms, endpoint=via, peer=pong.group('name'), checked_at=now)
    stripped = ' '.join(text.split())
    if 'is local Tailscale IP' in stripped:
        return TailscalePath('local', checked_at=now)
    if 'no matching peer' in stripped:
        return TailscalePath('not_tailnet', detail=stripped, checked_at=now)
    if 'timed out' in stripped or 'timeout' in stripped or 'no reply' in stripped:
        return TailscalePath('no_reply', detail=stripped[:120], checked_at=now)
    return TailscalePath('unknown', detail=stripped[:120] or 'порожня відповідь', checked_at=now)


def run_cli(args, timeout_s):
    """(exit code, stdout + stderr) of the CLI; raises OSError / TimeoutExpired."""
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s, creationflags=flags,
                          encoding='utf-8', errors='replace')
    return done.returncode, (done.stdout or '') + (done.stderr or '')


class TailscaleWatch:
    """Checks the Tailscale path to `host` every interval_s in a daemon thread; on_change(old, new) is
    called from that thread when the kind or the DERP region / endpoint changes."""

    def __init__(self, host, on_change=None, interval_s=INTERVAL_S, timeout_s=TIMEOUT_S, cli='auto', runner=run_cli):
        self.host = host
        self.on_change = on_change
        self.interval_s, self.timeout_s = interval_s, timeout_s
        self.cli = find_cli() if cli == 'auto' else cli       # None: no CLI
        self._runner = runner
        self._lock = threading.Lock()
        self._path = None
        self._peer = None
        self._stop = threading.Event()
        self._thread = None
        self.errors = 0

    @property
    def available(self):
        """The CLI is there and the host is a Tailscale address (else nothing to watch)."""
        return self.cli is not None and is_tailnet_ip(self.host)

    def start(self):
        if self.available and self._thread is None:
            self._thread = threading.Thread(target=self._run, name='tailscale-watch', daemon=True)
            self._thread.start()
        return self

    def close(self):
        self._stop.set()

    def path(self):
        with self._lock:
            return self._path

    def check(self):
        """One check (the thread calls it; tests too): returns the new TailscalePath."""
        now = time.perf_counter()
        if self._peer is None:
            try:
                _code, out = self._runner([self.cli, 'status', '--json'], self.timeout_s)
                self._peer = parse_status(out, self.host) or (None, None)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                self._error('status', exc)
        try:
            _code, out = self._runner([self.cli, 'ping', '--c', '1', '--timeout', '{:g}s'.format(self.timeout_s),
                                       self.host], self.timeout_s + 2)
            path = parse_ping(out, now)
        except subprocess.TimeoutExpired:
            path = TailscalePath('no_reply', detail='tailscale ping: тайм-аут {:g} с'.format(self.timeout_s),
                                 checked_at=now)
        except (OSError, subprocess.SubprocessError) as exc:
            self._error('ping', exc)
            path = TailscalePath('unknown', detail=str(exc)[:120], checked_at=now)
        if self._peer and self._peer[0]:
            path = dataclasses.replace(path, peer=path.peer or self._peer[0], online=self._peer[1])
        with self._lock:
            old, self._path = self._path, path
        if self.on_change is not None and (old is None or _key(old) != _key(path)):
            try:
                self.on_change(old, path)
            except Exception as exc:        # a consumer's bug must not stop the watch
                self._error('listener', exc)
        return path

    def _error(self, kind, exc):
        self.errors += 1
        if self.errors in (1, 10, 100) or self.errors % 1000 == 0:
            log.warning('tailscale %s failed (%d so far): %s', kind, self.errors, exc)

    def _run(self):
        while not self._stop.is_set():
            self.check()
            self._stop.wait(self.interval_s)


def _key(path):
    """What makes a path change worth a journal entry (not the latency)."""
    return path.kind, path.region, path.endpoint
