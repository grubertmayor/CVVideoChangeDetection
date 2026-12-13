"""Robot addresses are never shown in full (S6.10): IPv4 -> 100.64.*.*, IPv6 -> fd7a:*, host names -> robot1.*,
ports -> ****. The settings files keep the real address: only what is printed or written to a log is masked.

    mask_host('100.64.1.204')            # '100.64.*.*'
    mask_port(15760)                      # '****'
    connection_text('tcp_client', '100.64.1.204', 15760)     # 'tcp_client 100.64.*.* ****'
"""
import ipaddress

PORT_MASK = '****'


def mask_host(host):
    """IPv4: the first two octets; IPv6: the first group; a host name: its first label. '' stays ''."""
    host = str(host or '').strip()
    if not host:
        return host
    if '@' in host:                       # user:password@host: the credentials never shown
        return '***@' + mask_host(host.rpartition('@')[2])
    bare = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    try:
        ip = ipaddress.ip_address(bare)
    except ValueError:
        ip = None
    if ip is not None and ip.version == 4:
        a, b = str(ip).split('.')[:2]
        return '{}.{}.*.*'.format(a, b)
    if ip is not None:
        return '{}:*'.format(bare.split(':', 1)[0] or '')
    return host.split('.', 1)[0] + '.*'


def mask_port(_port):
    return PORT_MASK


def connection_text(transport, host, port, show=False):
    """'tcp_client 100.64.*.* ****' (show=True: the real address, for the console of one run only)."""
    if show:
        return '{} {} {}'.format(transport, host, port)
    return '{} {} {}'.format(transport, mask_host(host), mask_port(port))
