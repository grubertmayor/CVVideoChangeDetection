"""S17 D: does the Windows firewall let robots reach this program? Read only, no administrator rights, nothing is changed.

    Look(settings, methods).verdict        # '' until a thread has the answer
    look('udp', 14550)        # 'allowed' | 'no_rule' | 'blocked' | None (not known); up to TIMEOUT_S, for a thread
    matters('100.64.0.12')    # False for addresses of this PC itself: the firewall does not see them

The rules come as numbers from HNetCfg.FwPolicy2 through PowerShell (the text of netsh is localised). It only matters for
what begins outside: a robot that sends by itself or dials us. Answers to our own packets pass anyway, so the verdict is a
hint next to the others, never a reason to stop. Qt-free.
"""
import collections
import logging
import ntpath
import os
import socket
import subprocess
import sys
import threading

from robot.settings import is_loopback

log = logging.getLogger(__name__)

TIMEOUT_S = 5.0
ALLOWED, NO_RULE, BLOCKED = 'allowed', 'no_rule', 'blocked'
PROTOCOLS = {'tcp': (6, 256), 'udp': (17, 256)}           # 256: any
UTF8 = '[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false\n'     # a pipe gets the OEM code page otherwise
SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$f = New-Object -ComObject HNetCfg.FwPolicy2
$active = $f.CurrentProfileTypes
foreach ($p in 1, 2, 4) { if ($active -band $p) {
  'P:{0}:{1}:{2}:{3}' -f $p, [int]$f.FirewallEnabled($p), $f.DefaultInboundAction($p), [int]$f.BlockAllInboundTraffic($p) } }
foreach ($r in $f.Rules) {
  $app = $r.ApplicationName
  if ($app -and $app -notlike '*python.exe' -and $app -notlike '*pythonw.exe') { continue }
  if ($r.Direction -ne 1 -or -not $r.Enabled -or $r.Protocol -notin 6, 17, 256) { continue }
  if ($r.serviceName -or (-not $app -and ($r.RemoteAddresses -ne '*' -or $r.LocalUserOwner))) { continue }    # an owner: a store app
  'R:{0}|{1}|{2}|{3}|{4}|{5}' -f $r.Action, $r.Profiles, $r.Protocol, $r.LocalPorts, $r.LocalAddresses, $app }
"""

Rule = collections.namedtuple('Rule', 'action profiles protocol ports address program')


def matters(host):
    return not is_loopback(host)


def our_address(host):
    """The address of this PC that packets to `host` leave from (nothing is sent), or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, 9))
            return sock.getsockname()[0]
    except (OSError, UnicodeError):
        return None


def look(proto, port, host='', program=None, started=None):
    """The verdict for this program (sys.executable) and a robot at `host`. Never raises."""
    if sys.platform != 'win32':
        return None
    lines = run(SCRIPT, started)
    return None if lines is None else judge(lines, program or sys.executable, proto, port, our_address(host) if host else None)


def run(script, started=None):
    """The lines a PowerShell script prints, or None. started: gets the process, to kill it."""
    try:
        with subprocess.Popen(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', UTF8 + script],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            if started is not None:
                started(process)
            try:
                out, _err = process.communicate(timeout=TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
    except (OSError, subprocess.SubprocessError) as exc:
        log.info('the Windows firewall was not read: %s', exc)
        return None
    if process.returncode:
        log.info('the Windows firewall was not read: code %s', process.returncode)
    return out.decode('utf-8-sig', 'replace').splitlines()


class Look:
    """look() for what these ways of connecting (robot.settings.METHODS) need, in a thread of its own. verdict: '' until
    it is known, and where nothing begins outside."""

    def __init__(self, settings, methods):
        self.verdict, self._process, self._cancelled = '', None, False
        proto = ('udp' if any(m.startswith('udp') for m in methods) else 'tcp' if 'tcp_listen' in methods else None)
        self.pending = proto is not None and bool(settings.local_port) and matters(settings.host)
        if self.pending:
            threading.Thread(target=self._look, args=(proto, settings.local_port, settings.host), name='robot-firewall',
                             daemon=True).start()

    def _look(self, proto, port, host):
        self.verdict = look(proto, port, host, None, self._started) or ''
        self.pending = False

    def _started(self, process):
        self._process = process
        if self._cancelled:
            process.kill()

    def cancel(self):
        """The search is closed: the answer is no longer wanted."""
        self._cancelled = True
        if self.pending and self._process is not None:
            self._process.kill()


def judge(lines, program, proto, port, ours=None):
    """The verdict from the lines of SCRIPT, or None when they say nothing. ours: our address on the way to the robot (a
    tunnel's own rule holds for its address only); None: not known, such a rule counts."""
    profiles, rules = {}, []
    for line in lines:
        kind, _colon, rest = line.strip().partition(':')
        try:
            if kind == 'P':
                number, enabled, default, block_all = (int(x) for x in rest.split(':'))
                profiles[number] = (bool(enabled), default == 1, bool(block_all))
            elif kind == 'R':
                action, where, protocol, ports, address, app = rest.split('|', 5)
                if address in ('', '*') or ours is None or ours == address.partition('/')[0]:
                    rules.append(Rule(int(action), int(where), int(protocol), ports, address, app))
        except ValueError:
            continue
    if not profiles:
        return None
    verdicts = {_judge_profile(number, *state, rules, _path(program), proto, port) for number, state in profiles.items()}
    return next(v for v in (BLOCKED, NO_RULE, ALLOWED) if v in verdicts)


def _judge_profile(number, enabled, open_by_default, block_all, rules, program, proto, port):
    if not enabled:
        return ALLOWED
    if block_all:
        return BLOCKED
    fitting = {r.action for r in rules if r.profiles & number and r.protocol in PROTOCOLS[proto]
               and (not r.program or _path(r.program) == program) and _has_port(r.ports, port)}
    if 0 in fitting:
        return BLOCKED
    return ALLOWED if 1 in fitting or open_by_default else NO_RULE


def _path(path):
    return ntpath.normcase(ntpath.normpath(os.path.expandvars(path)))


def _has_port(ports, port):
    if ports in ('', '*'):
        return True
    for part in ports.split(','):
        first, _dash, last = part.strip().partition('-')
        if first.isdigit() and int(first) <= port <= int(last if last.isdigit() else first):
            return True
    return False                                        # a name such as RPC
