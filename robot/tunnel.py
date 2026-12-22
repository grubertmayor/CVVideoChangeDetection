"""Which tunnel carries the robot's / camera's traffic, read without any config (S7 V1). Read only.

    watch = TunnelWatch('robot1.tail1234.ts.net', on_change=lambda old, new: ...).start()
    watch.path()            # TunnelPath: kind tailscale / wireguard / none, state, short(), journal_text()
    watch.close()

Every interval_s (30 s) on its own thread:
1. Tailscale (the `tailscale` CLI): `tailscale status --json` names the peer by address, host name or MagicDNS
   name; then `tailscale ping --c 1` tells direct / DERP relay (robot/tailscale.py).
2. WireGuard (`wg`): `wg show all dump`; the peer whose AllowedIPs cover the host's address; the latest handshake
   age (stale above STALE_HANDSHAKE_S: the tunnel is not being renewed) and the transfer counters. On Windows
   `wg` needs an administrator console: then «не перевіряється (потрібні права адміністратора)».
3. Neither: «тунель не визначено / не перевіряється» (LAN, a public address, a VPN we cannot read).
A change of kind / state / relay region / endpoint calls on_change(old, new) (the journal). Nothing is written
anywhere; a slow or missing CLI never blocks the caller.
"""
import dataclasses
import ipaddress
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time

from robot import tailscale as ts

log = logging.getLogger(__name__)

INTERVAL_S = 30.0
TIMEOUT_S = 5.0
STALE_HANDSHAKE_S = 180.0                 # WireGuard re-handshakes every 2 min while traffic flows
WG_WINDOWS = r'C:\Program Files\WireGuard\wg.exe'
GUIDE = 'docs/weak_link_setup.md, розділ 3'
KEEP = object()                           # a check could not read its CLI this time: keep the last state


@dataclasses.dataclass(frozen=True)
class TunnelPath:
    kind: str                             # tailscale / wireguard / none
    state: str                            # tailscale: direct / relay / local / no_reply / unknown;
    # wireguard: ok / stale / no_handshake / no_access / unknown; none: not_checked
    latency_ms: float = None
    region: str = None
    endpoint: str = None
    handshake_age_s: float = None
    rx_bytes: int = None
    tx_bytes: int = None
    detail: str = None
    checked_at: float = None

    @classmethod
    def from_tailscale(cls, path):
        return cls('tailscale', path.kind, latency_ms=path.latency_ms, region=path.region, endpoint=path.endpoint,
                   detail=path.detail, checked_at=path.checked_at)

    def _ts(self):
        return ts.TailscalePath(self.state, self.latency_ms, self.endpoint, self.region, detail=self.detail)

    def short(self):
        """For the status line: 'TS direct 35 ms', 'TS relay fra 120 ms', 'WG 35 с', None when there is none."""
        if self.kind == 'tailscale':
            return self._ts().short()
        if self.kind == 'wireguard':
            if self.state == 'ok':
                return 'WG {:.0f} с'.format(self.handshake_age_s or 0)
            if self.state == 'stale':
                return 'WG застарів {:.0f} хв'.format((self.handshake_age_s or 0) / 60)
            if self.state == 'no_handshake':
                return 'WG без handshake'
            return None
        return None

    def journal_text(self):
        if self.kind == 'tailscale':
            text = self._ts().journal_text()
            if self.state == 'relay':
                text += "; відео по UDP поводиться як TCP — {}".format(GUIDE)
            return text
        if self.kind == 'wireguard':
            traffic = ''
            if self.rx_bytes is not None:
                traffic = ', прийнято {} / надіслано {}'.format(_bytes(self.rx_bytes), _bytes(self.tx_bytes))
            if self.state == 'ok':
                return 'WireGuard: handshake {:.0f} с тому{}'.format(self.handshake_age_s, traffic)
            if self.state == 'stale':
                return ('WireGuard: останній handshake {:.0f} хв тому — тунель не оновлюється (PersistentKeepalive на '
                        'боці робота?) — {}{}'.format(self.handshake_age_s / 60, GUIDE, traffic))
            if self.state == 'no_handshake':
                return 'WireGuard: handshake ще не було — тунель не встановлено — {}'.format(GUIDE)
            if self.state == 'no_access':
                return 'WireGuard: не перевіряється (wg show потребує прав адміністратора)'
            return 'WireGuard: стан невідомий ({})'.format(self.detail or '')
        return 'тунель не визначено / не перевіряється'

    def readiness(self):
        """(mark, text) for the readiness block (marks as robot.readiness)."""
        ok, warn, bad = '✓', '⚠', '✗'
        if self.kind == 'tailscale':
            if self.state in ('direct', 'local'):
                return ok, 'Tailscale, ' + (self.short() or '')
            if self.state == 'relay':
                return warn, '{}: через ретранслятор DERP, більша затримка — {}'.format(self.short(), GUIDE)
            if self.state == 'no_reply':
                return bad, self.short()
            return warn, 'Tailscale: шлях ще невідомий'
        if self.kind == 'wireguard':
            if self.state == 'ok':
                return ok, 'WireGuard, handshake {:.0f} с тому'.format(self.handshake_age_s)
            if self.state in ('stale', 'no_handshake'):
                return warn, self.journal_text()
            return ok, self.journal_text()
        return ok, 'не визначено / не перевіряється'


def _bytes(n):
    if n is None:
        return '?'
    for unit, size in (('ГБ', 1 << 30), ('МБ', 1 << 20), ('КБ', 1 << 10)):
        if n >= size:
            return '{:.1f} {}'.format(n / size, unit)
    return '{} Б'.format(n)


def find_wg():
    found = shutil.which('wg')
    if found:
        return found
    return WG_WINDOWS if os.name == 'nt' and os.path.isfile(WG_WINDOWS) else None


def find_peer(status_text, host):
    """(tailscale IP, host name, online) of the peer named by `host` (an address, a host name or a MagicDNS name)
    in `tailscale status --json`, else None."""
    data = json.loads(status_text)
    if not isinstance(data, dict):
        raise ValueError('tailscale status: not a JSON object')
    wanted = str(host).strip().rstrip('.').lower()
    if not wanted:
        return None
    peers = data.get('Peer') or {}
    nodes = [(n, bool(n.get('Online'))) for n in (peers.values() if isinstance(peers, dict) else ())
             if isinstance(n, dict)]
    self_node = data.get('Self')
    if isinstance(self_node, dict):
        nodes.append((self_node, True))
    best = None
    for node, online in nodes:
        ips = list(node.get('TailscaleIPs') or ())
        dns = str(node.get('DNSName') or '').rstrip('.').lower()
        if wanted in ips or wanted == dns:
            rank = 0                                   # an address or the full MagicDNS name: exact
        elif dns and wanted == dns.split('.', 1)[0]:
            rank = 1                                   # the MagicDNS label
        elif wanted == str(node.get('HostName') or '').lower():
            rank = 2                                   # the host name (an old re-registered node may share it)
        else:
            continue
        key = (rank, not online)                       # within a rank an online node wins
        if best is None or key < best[0]:
            best = (key, ((ips[0] if ips else wanted), node.get('HostName'), online))
    return best[1] if best else None


def parse_wg_dump(text, address, now_epoch):
    """TunnelPath for the WireGuard peer whose AllowedIPs cover `address` in `wg show all dump`, else None.

    The longest matching prefix wins, as in routing; a catch-all (/0, a full-tunnel VPN) alone does not tell that
    this host goes through the tunnel, so it gives None. Malformed lines are skipped."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    best = None
    for line in str(text).splitlines():
        fields = line.split('\t')
        if len(fields) != 9:
            continue                              # an interface line (5 fields) or noise
        _iface, _key, _psk, endpoint, allowed, handshake, rx, tx, _keepalive = fields
        try:
            handshake, rx, tx = int(handshake or 0), int(rx), int(tx)
        except ValueError:
            continue
        for item in allowed.split(','):
            try:
                network = ipaddress.ip_network(item.strip(), strict=False)
            except ValueError:
                continue
            if network.prefixlen == 0 or ip.version != network.version or ip not in network:
                continue
            if best is None or network.prefixlen > best[0]:
                best = (network.prefixlen, endpoint, handshake, rx, tx)
    if best is None:
        return None
    _prefix, endpoint, handshake, rx, tx = best
    endpoint = None if endpoint in ('(none)', '') else endpoint
    if handshake <= 0:
        return TunnelPath('wireguard', 'no_handshake', endpoint=endpoint, rx_bytes=rx, tx_bytes=tx)
    age = max(0.0, now_epoch - handshake)
    return TunnelPath('wireguard', 'stale' if age > STALE_HANDSHAKE_S else 'ok', endpoint=endpoint,
                      handshake_age_s=age, rx_bytes=rx, tx_bytes=tx)


def _is_local(host):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return str(host).lower() == 'localhost'
    return ip.is_loopback


def _resolve(host):
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        return socket.getaddrinfo(host, None)[0][4][0]
    except (OSError, IndexError, UnicodeError):
        return None


class TunnelWatch:
    def __init__(self, host, on_change=None, interval_s=INTERVAL_S, timeout_s=TIMEOUT_S, ts_cli='auto', wg_cli='auto',
                 runner=ts.run_cli, clock=time.time):
        self.host = host
        self.on_change = on_change
        self.interval_s, self.timeout_s = interval_s, timeout_s
        self.ts_cli = ts.find_cli() if ts_cli == 'auto' else ts_cli
        self.wg_cli = find_wg() if wg_cli == 'auto' else wg_cli
        self._runner, self._clock = runner, clock
        self._lock = threading.Lock()
        self._path = None
        self._stop = threading.Event()
        self._thread = None
        self.errors = 0

    @property
    def available(self):
        """A CLI to read and a host that can be behind a tunnel (not this PC)."""
        return bool(self.host) and not _is_local(self.host) and (self.ts_cli is not None or self.wg_cli is not None)

    def start(self):
        if self.available and self._thread is None:
            self._thread = threading.Thread(target=self._run, name='tunnel-watch', daemon=True)
            self._thread.start()
        return self

    def close(self):
        self._stop.set()

    def path(self):
        with self._lock:
            return self._path

    def _tailscale(self, now):
        if self.ts_cli is None:
            return None
        try:
            _code, out = self._runner([self.ts_cli, 'status', '--json'], self.timeout_s)
            peer = find_peer(out, self.host)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self._error('tailscale status', exc)
            return KEEP                 # one failed read is not a change of tunnel
        if peer is None:
            return None
        try:
            _code, out = self._runner([self.ts_cli, 'ping', '--c', '1', '--timeout', '{:g}s'.format(self.timeout_s),
                                       peer[0]], self.timeout_s + 2)
            return TunnelPath.from_tailscale(ts.parse_ping(out, now))
        except subprocess.TimeoutExpired:
            return TunnelPath('tailscale', 'no_reply', detail='tailscale ping: тайм-аут', checked_at=now)
        except (OSError, subprocess.SubprocessError) as exc:
            self._error('tailscale ping', exc)
            return TunnelPath('tailscale', 'unknown', detail=str(exc)[:120], checked_at=now)

    def _wireguard(self, now):
        if self.wg_cli is None:
            return None
        address = _resolve(self.host)
        if address is None:
            return None
        try:
            code, out = self._runner([self.wg_cli, 'show', 'all', 'dump'], self.timeout_s)
        except (OSError, subprocess.SubprocessError) as exc:
            self._error('wg show', exc)
            return KEEP
        lowered = out.lower()
        if code != 0 and ('denied' in lowered or 'permission' in lowered or 'administrator' in lowered
                          or 'operation not permitted' in lowered or 'доступ' in lowered):
            return TunnelPath('wireguard', 'no_access', checked_at=now)
        found = parse_wg_dump(out, address, self._clock())
        return dataclasses.replace(found, checked_at=now) if found is not None else None

    def check(self):
        now = time.perf_counter()
        path = self._tailscale(now)
        if path is None:
            path = self._wireguard(now)
        with self._lock:
            if path is KEEP:
                path = self._path       # a CLI failed this time: the last known state stays (no journal entry)
            if path is None:
                path = TunnelPath('none', 'not_checked', checked_at=now)
            old, self._path = self._path, path
        if self.on_change is not None and (old is None or _key(old) != _key(path)):
            try:
                self.on_change(old, path)
            except Exception as exc:          # a consumer's bug must not stop the watch
                self._error('listener', exc)
        return path

    def _error(self, kind, exc):
        self.errors += 1
        if self.errors in (1, 10, 100) or self.errors % 1000 == 0:
            log.warning('tunnel %s failed (%d so far): %s', kind, self.errors, exc)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as exc:      # a parser bug must not end the watch with a stale state on screen
                self._error('check', exc)
                with self._lock:
                    self._path = TunnelPath('none', 'not_checked', detail=str(exc)[:120])
            self._stop.wait(self.interval_s)


def _key(path):
    """What makes a change worth a journal entry (not the latency or the handshake age)."""
    return path.kind, path.state, path.region, path.endpoint
