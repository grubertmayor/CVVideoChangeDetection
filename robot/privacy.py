"""Robot addresses are never shown in full (S6.10, the user's security requirement): IPv4 -> 100.64.*.*, IPv6 ->
fd7a:*, host names -> robot1.*, ports -> ****, credentials -> ***@. The settings files keep the real address (the
program needs it); only what is printed or written to a log / journal / record is masked.

    register('100.64.0.10', 15760, name='robot1')    # a connection in use (robot_profiles.resolve, MavLink)
    mask('TCP 100.64.0.10:15760: refused')            # 'TCP robot1: refused'
    mask('from 192.0.2.43:41641')                   # 'from 192.0.*.*:****'
    mask(text, show=True)                              # --show-addresses: the console of one run (credentials hidden)
    connection_text('tcp_client', '100.64.0.10', 15760)     # 'tcp_client 100.64.*.* ****'

One function for every sink: the teleop console, mav_probe / robot_setup / robot_profile / robot_audit output, the
journal (always masked, also its `related` texts), the --record CSV text columns, log records and the tracebacks the
tools print (install_masked_errors, MaskedHandler). Rules, in order: credentials; a registered host with a profile name -> the name (with
its port); registered host names; [IPv6]:port, IPv4[:port], bare IPv6 (checked with ipaddress, so 12:34:56 times
stay); host names with a common top-level domain; registered ports >= 1024 as whole numbers; `port N` / `порт N`.
"""
import ipaddress
import logging
import re
import sys
import threading
import traceback
from urllib.parse import urlsplit

from rtsp_secrets import mask_rtsp_text

PORT_MASK = '****'
_KINDS = ('udp', 'udp_client', 'udp_listen', 'tcp', 'tcp_client', 'tcp_listen', 'auto')     # words before HOST PORT
MIN_BARE_PORT = 1024              # registered ports below this are masked only next to an address or the word port

_lock = threading.Lock()
_named = {}                       # (host lower, port text or '') -> profile name
_hosts = set()                    # host names (not IP addresses) of the connections, lower case
_ports = set()                    # ports of the connections, as text

TLDS = ('com', 'net', 'org', 'io', 'dev', 'app', 'cloud', 'local', 'lan', 'home', 'internal', 'arpa', 'ua', 'eu',
        'de', 'uk', 'us', 'pl', 'info', 'biz', 'me', 'co')
_OCTET = r'(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)'
_PORT = r'(?::(\d{1,5})(?!\d))?'
IPV4 = re.compile(r'(?<![\w.])({0})\.({0})\.{0}\.{0}(?!\w|\.\d){1}'.format(_OCTET, _PORT))
IPV6_BRACKET = re.compile(r'\[([0-9A-Fa-f:.]+(?:%\w+)?)\]' + _PORT)
IPV6 = re.compile(r'(?<![\w:.])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?:%\w+)?)(?![\w:])')
HOSTNAME = re.compile(r'(?<![\w.@/\\*-])([A-Za-z0-9][A-Za-z0-9-]*)(?:\.[A-Za-z0-9-]+)*\.(?:' + '|'.join(TLDS) +
                      r')(?![\w.-])' + _PORT, re.IGNORECASE)
CREDENTIALS = re.compile(r'(\[\s*(?:WARN|ERROR|INFO|DEBUG|TRACE|FATAL):\d+@\d+(?:\.\d+)?\])'
                         r'|(?<![\w.-])[^\s@/:\'"(]+(?::[^\s@/]*)?@(?=[\w\[])')
# a password with a '/' in it (user:pa/ss@host): everything up to the last @ of the word; host:554/a@b looks the same
CREDENTIALS_SLASH = re.compile(r'(?i)(\b[a-z][a-z0-9+.-]*://)[^\s/:?#"]*:[^\s/"]*/[^\s"]*@(?=[\w\[])')
SECRETS = (re.compile(r'tskey-[\w-]+'),
           re.compile(r'(?i)((?:token|key|password|passphrase|passwd|pwd|secret)=)[^\s&]+'))
# S10 U3 review: the host of any URL (rtsp://cam.local, rtsp://mycam/1: no common TLD, single label); IPv6 in []
# is left to IPV6_BRACKET
URL_HOST = re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)((?:[^\s@/]*@)?)([^\s/:?#@\[\]*]+)(?::(\d{1,5}))?(?![\w.*-])')
TUPLE_PORT = re.compile(r"(\(['\"][^'\"\s]*\*[^'\"\s]*['\"],\s*)(\d{1,5})(?=\s*[,)])")
PORT_WORD = re.compile(r'(?i)(\b(?:port|порт|порту|порті)\s+)(\d{1,5})(?!\d)')


def _is_ip(host):
    try:
        ipaddress.ip_address(host.strip('[]'))
        return True
    except ValueError:
        return False


def register(host, port=None, name=None):
    """A connection in use: its host name and port are masked wherever they appear; with a name (a profile), the
    address is shown as that name."""
    host = str(host or '').strip().lower()
    with _lock:
        if host and host != 'localhost' and not _is_ip(host):
            _hosts.add(host)
        if host and name:
            _named[(host, str(int(port)) if port else '')] = str(name)
        if port:
            _ports.add(str(int(port)))


def register_arguments(words, targets=False):
    """Learn endpoints before a tool prints them without their URL or transport prefix."""
    previous = ''
    for word in map(str, words):
        option, sep, value = word.partition('=')
        if not sep or not option.startswith('--'):
            value, option = word, previous
        previous = word
        if option == '--password':
            continue
        if value.startswith(tuple(k + ' ' for k in _KINDS)):
            register_arguments(value.split())
        elif value.isdecimal() and len(value) <= 5 and (
                option in ('udp', '--listen', '--bind') or option.endswith('-port') or option == '--port'):
            register('', value)
        elif not value.startswith(('-', 'env:')) and (
                ':' in value or targets and not option.startswith('--')
                or option.endswith('-host') or option in ('--host', '--server', '--bind', '--upstream', '--remote')):
            endpoint = re.sub(r'^(?:udp|tcp):(?=[^/])', '', value)
            if endpoint.isdecimal() and endpoint != value:
                register('', endpoint)
                continue
            try:
                parts = urlsplit(endpoint if '://' in endpoint else '//' + endpoint)
                register(parts.hostname, parts.port)
            except ValueError:                     # malformed URL: the tool reports it
                continue
    if len(words) >= 3 and words[0] in _KINDS and str(words[-1]).isdigit():
        register(words[-2], words[-1])


def reset():
    """Forget the registered connections (tests)."""
    with _lock:
        _named.clear()
        _hosts.clear()
        _ports.clear()


def mask_host(host):
    """IPv4: the first two octets; IPv6: the first group; a host name: its first label. '' stays ''."""
    host = str(host or '').strip()
    if not host:
        return host
    if '@' in host:                       # user:password@host: the credentials never shown
        return '***@' + mask_host(host.rpartition('@')[2])
    bare = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    try:
        ip = ipaddress.ip_address(bare.split('%')[0])
    except ValueError:
        ip = None
    if ip is not None and ip.version == 4:
        a, b = str(ip).split('.')[:2]
        return '{}.{}.*.*'.format(a, b)
    if ip is not None:
        return '{}:*'.format(bare.split(':', 1)[0] or '')
    return host.split('.', 1)[0] + '.*' if '.' in host else '***'


def mask_port(_port):
    return PORT_MASK


def register_link(settings, name=None):
    register(settings.host, settings.port, name)
    if settings.transport in ('udp', 'udp_listen', 'tcp_listen'):
        register(settings.bind_host, settings.local_port if settings.local_port != 14550 else None)


def connection_text(transport, host, port, show=False, local_port=14550):
    """'tcp_client 100.64.*.* ****' (show=True: the real address, for the console of one run only; it is registered, so
    mask() finds it again whatever it looks like: S16 B3). S9.1: a serial port and its baud are not secret:
    'serial COM5 57600' (baud 0: 'serial COM5', the baud is detected)."""
    if show and transport != 'serial':
        register(host, port)
        if transport == 'udp' and local_port != 14550:
            register('', local_port)
    if transport == 'udp':
        local = str(local_port) if show or local_port == 14550 else PORT_MASK
        remote = (host, port) if show else (mask_host(host), PORT_MASK)
        return 'udp ' + local + (' {} {}'.format(*remote) if host else '')
    if transport in ('udp_listen', 'tcp_listen'):  # the port is ours: 14550 is no secret
        return '{} {} {}'.format(transport, (host if show else mask_host(host)) or '—',
                                         port if show or port == 14550 else PORT_MASK)
    if transport == 'serial':
        return 'serial {}{}'.format(host, ' {}'.format(port) if port else '')
    if show:
        return '{} {} {}'.format(transport, host, port)
    return '{} {} {}'.format(transport, mask_host(host), mask_port(port))


def describe(settings, name=None, show=False):
    """How a tool names its connection: 'robot1 (tcp_client)' for a profile, else the masked connection."""
    if name:
        return '{} ({})'.format(name, settings.transport)
    return connection_text(settings.transport, settings.host, settings.port, show=show, local_port=getattr(settings, 'local_port', 14550))


def for_window(text):
    """(masked, with its addresses) of a tool's line: the window shows the second one only while its eye is open (S16 B3).
    A password is in neither."""
    real = redact(mask_rtsp_text(text))
    return mask(real), real


def redact(text):
    """Credentials only: user:password@ in addresses, Tailscale keys, token= values."""
    text = CREDENTIALS_SLASH.sub(r'\1***@', str(text))
    text = CREDENTIALS.sub(lambda m: m.group(1) or '***@', text)
    text = SECRETS[0].sub('tskey-***', text)
    return SECRETS[1].sub(r'\1***', text)


def _port_suffix(port):
    return ':' + PORT_MASK if port else ''


def _ipv4(m):
    host, _, port = m.group(0).partition(':')
    if host == '127.0.0.1':
        return m.group(0)
    if host == '0.0.0.0':
        return m.group(0) if port in ('', '14550') else host + ':' + PORT_MASK
    return '{}.{}.*.*{}'.format(m.group(1), m.group(2), _port_suffix(m.group(3)))


def _ipv6(m, bracket):
    candidate = m.group(1)
    try:
        ipaddress.ip_address(candidate.split('%')[0])
    except ValueError:
        return m.group(0)
    if sum(c.isalnum() for c in candidate) < 2:
        return m.group(0)
    masked = '{}:*'.format(candidate.split(':', 1)[0])
    return '[{}]{}'.format(masked, _port_suffix(m.group(2))) if bracket else masked


def mask(text, show=False):
    """Text with every address masked (show=True: only the credentials, for --show-addresses on the console)."""
    text = redact(text)
    if show:
        return text
    with _lock:
        named, hosts, ports = dict(_named), set(_hosts), set(_ports)
    port_alt = '|'.join(sorted((re.escape(p) for p in ports), key=len, reverse=True))
    by_host = {}
    for (host, port), name in named.items():
        by_host.setdefault(host, {})[port] = name
    for host in sorted(by_host, key=len, reverse=True):
        names = by_host[host]
        only = next(iter(set(names.values()))) if len(set(names.values())) == 1 else None

        def swap(m, names=names, only=only, host=host):
            port = m.group(1) or m.group(2)
            if port and port in names:
                return names[port]
            if not port and only:          # one profile on this host: the bare host is that robot
                return only
            return mask_host(host) + (_port_suffix(port) if m.group(1) else (' ' + PORT_MASK if port else ''))
        text = re.sub(r'(?<![\w.])\[?' + re.escape(host) + r'\]?(?::(\d{1,5})(?!\d)|\s+(' + (port_alt or '(?!)') +
                      r')(?![\d.]))?(?![\w-]|\.\w)', swap, text, flags=re.IGNORECASE)
    for host in sorted(hosts - set(by_host), key=len, reverse=True):
        text = re.sub(r'(?<![\w.])' + re.escape(host) + _PORT + r'(?![\w-]|\.\w)',
                      lambda m: mask_host(host) + _port_suffix(m.group(1)), text, flags=re.IGNORECASE)
    names = set(named.values())
    text = URL_HOST.sub(lambda m: m.group(0) if m.group(3) in names else '{}{}{}{}'.format(
        m.group(1), m.group(2), mask_host(m.group(3)) if _is_ip(m.group(3)) or '.' in m.group(3) else '***',
        _port_suffix(m.group(4))), text)
    text = IPV6_BRACKET.sub(lambda m: _ipv6(m, True), text)
    text = IPV4.sub(_ipv4, text)
    text = IPV6.sub(lambda m: _ipv6(m, False), text)
    text = HOSTNAME.sub(lambda m: m.group(1) + '.*' + _port_suffix(m.group(2)), text)
    if port_alt:                          # 'tcp_client 100.64.*.* 15760': a port right after a masked address
        text = re.sub(r'(\*\]?)(\s+)(?:' + port_alt + r')(?![\w]|\.\d)', r'\1\2' + PORT_MASK, text)
    bare = [p for p in ports if p != '14550' and int(p) >= MIN_BARE_PORT]
    if bare:
        text = re.sub(r'(?<![\w.:])(?:' + '|'.join(re.escape(p) for p in bare) + r')(?![\w]|\.\d)', PORT_MASK, text)
    def local_port(m):
        return m.group(0) if m.group(2) == '14550' else m.group(1) + PORT_MASK

    text = re.sub(r'(?i)(\b(?:udp|tcp):)(\d{1,5})(?![\d.])', local_port, text)
    text = PORT_WORD.sub(local_port, text)
    return TUPLE_PORT.sub(lambda m: m.group(1) + PORT_MASK, text)     # ('100.64.*.*', 443): any port


class MaskedHandler(logging.Handler):
    """Log records (with their tracebacks) masked, written by write(text); its own errors are reported masked,
    once per kind of error, never with the record's raw arguments (logging's default handleError prints them)."""

    def __init__(self, write=None, show=False, fmt='%(levelname)s %(name)s: %(message)s'):
        super().__init__()
        self.write = write
        self.show = show
        self.failed = set()
        self.setFormatter(logging.Formatter(fmt))

    def emit(self, record):
        try:
            text = mask(self.format(record), show=self.show)
            if self.write is not None:
                self.write(text)
            else:
                sys.stderr.write(text + '\n')
        except Exception:                     # logging must never raise into the caller (a link thread)
            self.handleError(record)

    def handleError(self, record):
        kind = sys.exc_info()[0]
        if kind in self.failed:
            return
        self.failed.add(kind)
        try:
            sys.stderr.write(mask('log record from {} not shown: {}\n'.format(
                record.name, ''.join(traceback.format_exception_only(*sys.exc_info()[:2])).strip())))
        except Exception:                     # stderr itself is gone: nothing more to do
            pass


def install_masked_errors(write=None):
    """For a tool's whole process (its __main__): uncaught exceptions of any thread are printed masked (never a raw
    address in a traceback); SystemExit in a thread is ignored as by the default hook."""
    def show(exc_type, exc, tb, thread=None):
        if issubclass(exc_type, SystemExit):
            return
        text = ''.join(traceback.format_exception(exc_type, exc, tb))
        if thread is not None:
            text = 'Exception in thread {}:\n{}'.format(thread, text)
        try:
            (write or sys.stderr.write)(mask(text))
        except Exception:                     # stderr closed at shutdown
            pass

    sys.excepthook = lambda t, e, tb: show(t, e, tb)
    threading.excepthook = lambda args: show(args.exc_type, args.exc_value, args.exc_traceback,
                                             getattr(args.thread, 'name', None))
    return show
