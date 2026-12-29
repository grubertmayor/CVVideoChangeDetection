"""S17: why no robot was found, in short Ukrainian sentences with what to do. One place for the link, the check of the
profile form and the console. Nothing here is masked and nothing is changed: a hint, never an action.

    for reason in reasons(evidence): print(reason.text)

What is known for certain is said as a fact; a guess begins with «Можливо».
"""
import collections
import dataclasses
import errno

Reason = collections.namedtuple('Reason', 'code certain text')

NO_ROUTE = frozenset(getattr(errno, name, -1) for name in (
    'ENETUNREACH', 'EHOSTUNREACH', 'ENETDOWN', 'WSAENETUNREACH', 'WSAEHOSTUNREACH', 'WSAENETDOWN'))

FIREWALL = {'blocked': 'Брандмауер Windows блокує вхідні дані для цієї програми (python.exe)',
            'no_rule': 'У брандмауері Windows немає дозволу для цієї програми (python.exe)'}
ALLOW = ('. Дозвольте: Безпека Windows → Брандмауер → «Дозволити програмі доступ через брандмауер», python.exe, обидві '
         'мережі')


@dataclasses.dataclass
class Evidence:
    """What a search saw (robot.search.RobotSearch.evidence)."""
    host: str
    port: int
    local_port: int = 0
    methods: tuple = ()               # what was tried
    failures: dict = dataclasses.field(default_factory=dict)     # method or 'name' -> (code, fmt)
    received: int = 0                 # bytes from behind the typed address
    frames: int = 0                   # valid MAVLink messages in them
    stations: int = 0                 # HEARTBEATs of ground stations in them
    closed: bool = False              # ICMP «port unreachable» for our UDP packets
    others: int = 0                   # other robots heard on our port
    anything: bool = False            # anything at all arrived on our port or connection
    connected: bool = False           # TCP is connected now
    firewall: str = ''                # robot.firewall: 'blocked', 'no_rule', 'allowed'; '' not known
    waited: float = 0.0


def is_no_route(error):
    return getattr(error, 'winerror', None) in NO_ROUTE or getattr(error, 'errno', None) in NO_ROUTE \
        or str(error) in {errno.errorcode.get(code) for code in NO_ROUTE}


def reasons(e):
    """[Reason] of a failed search: the certain ones first, guesses only where nothing certain explains the silence."""
    out = collections.OrderedDict()

    def add(code, certain, text):
        out.setdefault(code, Reason(code, certain, text))

    codes = {method: code for method, (code, _fmt) in e.failures.items()}
    for method, (code, fmt) in e.failures.items():
        if code == 'resolve_failed':
            add('name', True, 'Адресу «{}» не знайдено: перевірте IP або ім’я (для імені Tailscale має бути запущено '
                              'Tailscale)'.format(e.host))
        elif code == 'listen_busy':
            add('busy_' + ('tcp' if method == 'tcp_listen' else 'udp'), True,
                '{}: {}; закрийте її або виберіть інший порт'.format(fmt.get('proto', 'UDP'), fmt.get('text', '')))
        elif code == 'listen_not_local':
            add('not_local', True, fmt.get('text', ''))
        elif code == 'socket_error' and is_no_route(fmt.get('error')):
            add('no_route', True, 'Немає шляху до адреси {}: перевірте інтернет і VPN (Tailscale, WireGuard)'.format(e.host))
        elif code == 'socket_error':
            add('socket_' + method, True, 'Помилка мережі: {}'.format(fmt.get('error')))
    if 'name' in out or 'not_local' in out:
        return list(out.values())
    if codes.get('tcp_client') == 'tcp_refused':
        add('tcp_closed', True, 'TCP: порт {} закритий: перевірте порт'.format(e.port))
    if e.closed:
        add('udp_closed', True, 'UDP: порт {} закритий: перевірте порт'.format(e.port))
    if e.received and not e.frames:
        add('no_mavlink', True, 'За цією адресою відповідає не робот (дані не MAVLink): перевірте порт')
    elif e.stations:
        add('station', True, 'За цією адресою лише наземна станція, робота немає: перевірте IP')
    elif e.frames:
        add('no_heartbeat', True, 'Дані MAVLink є, але без HEARTBEAT автопілота: перевірте, що автопілот увімкнено')
    elif e.connected:
        add('mute', True, 'TCP з’єднано, але ніхто нічого не надсилає: перевірте порт і чи ввімкнено автопілот')
    if codes.get('tcp_client') == 'tcp_reset' and not e.received:
        add('taken', False, 'Можливо, до робота вже під’єднана інша програма (з’єднання TCP одразу закрито)')
    if e.received or e.connected or 'no_route' in out:
        return list(out.values())
    begins_outside = any(m != 'tcp_client' for m in e.methods)
    if begins_outside and not e.others and e.firewall in FIREWALL:      # others are heard: it lets robots through
        add('firewall', True, FIREWALL[e.firewall] + ALLOW)
    refused = codes.get('tcp_client') == 'tcp_refused'
    if e.host and not (e.closed and refused):
        add('off', False, 'Можливо, робот вимкнений або не в мережі: перевірте живлення та IP')
        if begins_outside and not e.closed:
            add('port', False, 'Можливо, не той порт: перевірте його на роботі')
    if e.host and not (e.anything or e.closed or refused or 'firewall' in out or 'taken' in out):
        add('antivirus', False, 'Можливо, блокує антивірус: дозвольте в ньому python.exe цієї програми')
    if e.others:
        add('others', True, 'На порт {} пишуть інші роботи ({}), але не цей: перевірте IP або натисніть «Показати '
                            'роботів»'.format(e.local_port, e.others))
    return list(out.values())


def text(found):
    """The reasons as one text."""
    return ' '.join(reason.text + '.' for reason in found)
