"""S7 C5: the MAVLink socket may be marked DSCP EF (only helps when the router honours DSCP)."""
import socket

from tests import WatchdogTestCase


class DscpTest(WatchdogTestCase):
    def test_udp_socket_marked_only_when_asked(self):
        from robot import link
        from robot.settings import LinkSettings
        on = link._Udp(LinkSettings(transport='udp_client', host='127.0.0.1', port=9, dscp_ef=True), False)
        self.addCleanup(on.close)
        off = link._Udp(LinkSettings(transport='udp_client', host='127.0.0.1', port=9), False)
        self.addCleanup(off.close)
        self.assertEqual(on.sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC, link.DSCP_EF_TOS)
        self.assertEqual(off.sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC, 0)
        self.assertFalse(LinkSettings().dscp_ef)

    def test_cli(self):
        from tools import teleop
        args = teleop.parse_args(['udp_client', '127.0.0.1', '14550', '--dscp-ef'])
        self.assertTrue(args.settings.dscp_ef)
        self.assertFalse(teleop.parse_args(['udp_client', '127.0.0.1', '14550']).settings.dscp_ef)
