"""MTU шляху до камери або робота: найбільший пакет, що проходить без фрагментації (S7 V1).

    pixi run path_mtu_check rtsp://user:pass@camera/stream          # the camera's host
    pixi run path_mtu_check robot1                                  # a robot profile: its host and its cameras
    pixi run path_mtu_check 10.0.0.5 100.64.1.2

Pings with the don't-fragment bit (Windows `ping -f -l N`, Linux `ping -M do -s N`, macOS `ping -D -s N`) and
searches the largest payload that gets a reply; MTU = payload + 28 (IPv4 + ICMP headers). A reply is a line with
'TTL=' in any language. Each size gets up to TRIES pings (a lossy link loses replies). Prints one line per target:
«MTU шляху N; виставте MTU камери ≤ N / MSS clamping на маршрутизаторі» with the section of
docs/weak_link_setup.md. Addresses are masked. Read-only: nothing is changed anywhere.
"""
import argparse
import dataclasses
import subprocess
import sys
from urllib.parse import urlsplit

MAX_MTU = 1500
HEADERS = 28                         # IPv4 20 + ICMP 8
TRIES = 3
GUIDE = 'docs/weak_link_setup.md, розділ 2 «MTU шляху і MSS clamping»'


def ping_command(host, payload, platform=sys.platform):
    if platform.startswith('win'):
        return ['ping', '-n', '1', '-w', '1500', '-f', '-l', str(payload), host]
    if platform == 'darwin':
        return ['ping', '-c', '1', '-W', '2000', '-D', '-s', str(payload), host]
    return ['ping', '-c', '1', '-W', '2', '-M', 'do', '-s', str(payload), host]


def reply_ok(output):
    """A ping reply came back (a 'TTL=' line: the same in every Windows language and on Linux)."""
    return 'ttl=' in str(output).lower()


def run_ping(command, timeout):
    try:
        return subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace', timeout=timeout,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 1, '', 'timeout')
    except OSError as exc:                       # no ping on this system: no reply, with the reason
        return subprocess.CompletedProcess(command, 1, '', 'ping недоступний: {}'.format(exc))


@dataclasses.dataclass
class Result:
    name: str
    mtu: int = None
    error: str = None

    def text(self):
        if self.mtu is None:
            return ('{}: ping не проходить навіть з малим пакетом ({}) — MTU не виміряно (ICMP заблоковано або '
                    'адреса недоступна).'.format(self.name, self.error or 'немає відповіді'))
        if self.mtu >= MAX_MTU:
            return '{}: MTU шляху {} — повний розмір, фрагментації немає.'.format(self.name, self.mtu)
        return ('{0}: MTU шляху {1}; виставте MTU камери ≤ {1} (якщо є такий пункт) / MSS clamping на маршрутизаторі '
                'робота (MSS ≤ {2}) — {3}.'.format(self.name, self.mtu, self.mtu - 40, GUIDE))


def _passes(host, payload, runner, platform):
    for _ in range(TRIES):
        completed = runner(ping_command(host, payload, platform), 5)
        if reply_ok(completed.stdout) or reply_ok(completed.stderr):
            return True
        text = '{} {}'.format(completed.stdout, completed.stderr).lower()
        if 'fragment' in text or 'too long' in text or 'df set' in text or 'фрагмент' in text:
            return False                 # a definite "too big": no point retrying
    return False


def measure(host, name=None, runner=run_ping, platform=sys.platform):
    """Binary search of the largest payload that passes with DF set."""
    name = name or host
    if not _passes(host, 0, runner, platform):
        return Result(name, None, 'немає відповіді на ping')
    low, high = 0, MAX_MTU - HEADERS            # low passes; search (low, high]
    if _passes(host, high, runner, platform):
        return Result(name, MAX_MTU)
    while high - low > 1:
        mid = (low + high) // 2
        if _passes(host, mid, runner, platform):
            low = mid
        else:
            high = mid
    return Result(name, low + HEADERS)


def target_host(word):
    """(host, masked display name) for a URL, a host or an address. Robot profile names: see targets()."""
    from robot import privacy
    from rtsp_secrets import mask_rtsp_url
    if '://' in word:
        parts = urlsplit(word)
        privacy.register(parts.hostname, parts.port or 554)
        return parts.hostname, privacy.mask(mask_rtsp_url('{}://{}'.format(parts.scheme, parts.netloc)))
    privacy.register(word)
    return word, privacy.mask(word)


def targets(words, store=None):
    """[(host, name)] for the command line: a robot profile name gives its host and its cameras' hosts."""
    from robot import privacy
    out = []
    for word in words:
        profile = None
        if '://' not in word and '.' not in word and ':' not in word:
            from robot.robot_profiles import ProfileStore
            try:
                profile = (store or ProfileStore()).get(word)
            except (KeyError, ValueError):
                profile = None
        if profile is None:
            out.append(target_host(word))
            continue
        privacy.register(profile.host, profile.port, profile.name)
        out.append((profile.host, 'робот {}'.format(profile.name)))
        for camera in profile.cameras:
            for url in dict.fromkeys(u for u in (camera.hd_url, camera.sd_url) if u):   # S10 U3: HD and SD
                host = urlsplit(url).hostname
                if host and (host, 'камера {}/{}'.format(profile.name, camera.name)) not in out:
                    privacy.register(host, urlsplit(url).port or 554, '{}/{}'.format(profile.name, camera.name))
                    out.append((host, 'камера {}/{}'.format(profile.name, camera.name)))
    return out


def shown_name(host, name):
    """The name of a target with its address (--show-addresses): instead of the masked one, or after a profile's name."""
    from robot.privacy import mask_host
    masked = mask_host(host)
    return name.replace(masked, host) if masked in name else '{} ({})'.format(name, host)


def main(argv=None):
    parser = argparse.ArgumentParser(description='MTU шляху до камери або робота (лише читання).')
    parser.add_argument('targets', nargs='+', help='rtsp:// URL камери, адреса або назва профілю робота '
                                                   '(або env:ЗМІННА: адреса з цієї змінної оточення)')
    parser.add_argument('--show-addresses', action='store_true', help='показати адреси в цій консолі')
    args = parser.parse_args(argv)
    from robot.secret_arg import from_env
    try:
        args.targets = [from_env(word) for word in args.targets]     # S10 U8: a URL with a password by env
    except ValueError as error:
        print('path_mtu_check: {}'.format(error), file=sys.stderr, flush=True)
        return 2
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    worst = 0
    for host, name in targets(args.targets):
        result = measure(host, shown_name(host, name) if args.show_addresses else name)
        print(result.text(), flush=True)
        worst = max(worst, 0 if result.mtu else 1)
    return worst


if __name__ == '__main__':
    sys.exit(main())
