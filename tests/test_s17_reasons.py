"""S17 D: why no robot was found (robot.reasons), the Windows firewall (robot.firewall, read only) and the hints of a link
with an explicit type."""
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from robot import firewall
from robot.reasons import Evidence, reasons, text
from robot.search import AUTO_METHODS, RobotSearch
from tests.test_robot_link import wait_for
from tests.test_s17_link import LinkCase

BUSY = {'proto': 'UDP', 'port': 14550, 'text': 'порт 14550 зайнятий програмою X.exe (PID 7)'}


def seen(**values):
    return Evidence(**{**dict(host='100.64.0.12', port=14550, local_port=14550, methods=AUTO_METHODS, waited=6.0),
                       **values})


class ReasonTest(unittest.TestCase):
    """Each cause of the table: its code, whether it is certain, and what it says to do."""

    def check(self, evidence, expected, *words):
        found = reasons(evidence)
        self.assertEqual({r.code: r.certain for r in found}, expected)
        for word in words:
            self.assertIn(word, text(found))
        for r in found:                              # a guess says so, a fact does not
            self.assertEqual(r.text.startswith('Можливо'), not r.certain, r.text)
            self.assertLessEqual(len(r.text), 230, r.text)

    def test_certain_causes(self):
        refused = {'tcp_client': ('tcp_refused', {})}
        self.check(seen(failures={'udp_client': ('listen_busy', BUSY)}, received=9, frames=0),
                   {'busy_udp': True, 'no_mavlink': True}, 'X.exe', 'виберіть інший порт')
        self.check(seen(failures=refused, closed=True, anything=True), {'tcp_closed': True, 'udp_closed': True},
                   'TCP: порт 14550 закритий: перевірте порт', 'UDP: порт 14550 закритий: перевірте порт')
        self.check(seen(received=100, anything=True), {'no_mavlink': True}, 'не робот')
        self.check(seen(received=100, frames=5, stations=1, anything=True), {'station': True}, 'наземна станція')
        self.check(seen(received=100, frames=5, anything=True), {'no_heartbeat': True}, 'HEARTBEAT')
        self.check(seen(connected=True, methods=('tcp_client',), anything=True), {'mute': True}, 'нічого не надсилає')
        self.check(seen(host='rover', failures={'name': ('resolve_failed', {'error': 'x'})}), {'name': True}, 'rover')
        self.check(seen(failures={'udp_client': ('listen_not_local', {'text': 'адреса не цього ПК'})}),
                   {'not_local': True}, 'адреса не цього ПК')
        self.check(seen(failures={'udp_client': ('socket_error', {'error': OSError(10065, 'x', None, 10065)})}),
                   {'no_route': True}, 'VPN')

    def test_guesses(self):
        self.check(seen(), {'off': False, 'port': False, 'antivirus': False}, 'антивірус')
        self.check(seen(methods=('tcp_client',)), {'off': False, 'antivirus': False})
        # something arrived: the antivirus lets it through; other robots are heard: so does the firewall
        self.check(seen(others=2, anything=True, firewall='no_rule'), {'off': False, 'port': False, 'others': True})
        self.check(seen(failures={'tcp_client': ('tcp_refused', {})}), {'tcp_closed': True, 'off': False, 'port': False})
        self.check(seen(failures={'tcp_client': ('tcp_reset', {})}, anything=True),
                   {'taken': False, 'off': False, 'port': False})

    def test_the_firewall(self):
        self.check(seen(firewall='blocked'), {'firewall': True, 'off': False, 'port': False}, 'блокує', 'python.exe')
        self.check(seen(firewall='no_rule'), {'firewall': True, 'off': False, 'port': False}, 'немає дозволу')
        self.check(seen(firewall='allowed'), {'off': False, 'port': False, 'antivirus': False})
        # it only matters where the robot begins: TCP client is our own connection
        self.check(seen(firewall='blocked', methods=('tcp_client',)), {'off': False, 'antivirus': False})
        self.check(seen(firewall='blocked', received=5, frames=0, anything=True), {'no_mavlink': True})

    def test_listening_without_an_address(self):
        self.check(seen(host='', port=0, methods=('udp_listen',), firewall='no_rule'), {'firewall': True})
        self.check(seen(host='', port=0, methods=('udp_listen',), others=2, anything=True), {'others': True})


ME = r'C:\Apps\env\python.exe'


def rules(*lines, active='1:1:0:0'):
    return ['P:' + part for part in active.split()] + ['R:' + line for line in lines]


class FirewallTest(unittest.TestCase):
    """judge() on what PowerShell prints: P:profile:enabled:default inbound action:block all, R:action|profiles|protocol|
    ports|local addresses|program. Numbers, never localised words."""

    def judge(self, lines, proto='udp', port=14550, ours='192.168.0.5'):
        return firewall.judge(lines, ME, proto, port, ours)

    def test_rules_for_our_program(self):
        allow_udp = '1|7|17|*|*|' + ME.upper()
        self.assertEqual(self.judge(rules(allow_udp)), 'allowed')
        self.assertEqual(self.judge(rules(allow_udp), 'tcp'), 'no_rule')
        self.assertEqual(self.judge(rules()), 'no_rule')
        self.assertEqual(self.judge(rules(r'1|7|17|*|*|C:\other\python.exe')), 'no_rule')
        self.assertEqual(self.judge(rules(allow_udp, '0|7|17|*|*|' + ME)), 'blocked')          # a block rule wins
        self.assertEqual(self.judge(rules('0|7|6|*|*|' + ME, allow_udp)), 'allowed')           # ... of the same protocol
        self.assertEqual(self.judge(rules('1|7|256|*|*|' + ME)), 'allowed')                    # any protocol

    def test_ports_and_rules_without_a_program(self):
        for ports, verdict in (('14550', 'allowed'), ('80,14000-14600', 'allowed'), ('80,443', 'no_rule'), ('', 'allowed')):
            with self.subTest(ports=ports):
                self.assertEqual(self.judge(rules('1|7|17|{}|*|{}'.format(ports, ME))), verdict)
                self.assertEqual(self.judge(rules('1|7|17|{}|*|'.format(ports))), verdict)
        self.assertEqual(self.judge(rules('1|7|17|RPC|*|')), 'no_rule')

    def test_the_rule_of_a_tunnel_holds_for_its_own_address(self):
        tunnel = rules('1|7|256||100.64.0.5/255.255.255.255|')
        self.assertEqual(self.judge(tunnel, ours='100.64.0.5'), 'allowed')
        self.assertEqual(self.judge(tunnel), 'no_rule')
        self.assertEqual(self.judge(tunnel, ours=None), 'allowed')         # not known: no false alarm

    def test_profiles(self):
        private = '1|2|17|*|*|' + ME
        self.assertEqual(self.judge(rules(private, active='2:1:0:0')), 'allowed')
        self.assertEqual(self.judge(rules(private, active='2:1:0:0 4:1:0:0')), 'no_rule')    # the tunnel may be public
        self.assertEqual(self.judge(rules(private, active='2:1:0:0 4:0:0:0')), 'allowed')    # the firewall is off there
        self.assertEqual(self.judge(rules(active='2:1:1:0')), 'allowed')                     # everything is let in
        self.assertEqual(self.judge(rules(private, active='2:1:0:1')), 'blocked')            # «block all incoming»
        self.assertIsNone(self.judge([]))
        self.assertIsNone(self.judge(['щось не те']))

    def test_a_slow_or_broken_powershell_is_no_answer(self):
        for problem in (subprocess.TimeoutExpired('powershell', 5), OSError('none'), ):
            with mock.patch.object(firewall.subprocess, 'Popen', side_effect=problem):
                self.assertIsNone(firewall.look('udp', 14550))

    def test_the_command_only_reads(self):
        for word in ('Add(', 'Remove(', 'Set-', 'New-NetFirewallRule', 'netsh', '.Enabled =', 'RunAs', '$p.Rules.Add'):
            self.assertNotIn(word, firewall.SCRIPT)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows')
    def test_this_pc_answers_within_five_seconds(self):
        started = time.perf_counter()
        verdict = firewall.look('udp', 14550)
        self.assertLess(time.perf_counter() - started, firewall.TIMEOUT_S + 1.0)
        self.assertIn(verdict, ('allowed', 'no_rule', 'blocked', None))      # None: the PC was too busy to answer in time


@unittest.skipUnless(sys.platform == 'win32', 'PowerShell')
class PowerShellTest(unittest.TestCase):
    def test_a_program_in_a_folder_with_cyrillic_letters_is_read_right(self):
        """PowerShell writes cp866 to a pipe: such a path never matched and a rule that exists was «missing»."""
        path = r'C:\Users\Їжак Олег\python.exe'
        with mock.patch.object(firewall, 'TIMEOUT_S', 40.0):             # the first start on a busy PC takes over 5 s
            self.assertEqual(firewall.run("'R:{}'".format(path)), ['R:' + path])


class SearchTest(LinkCase):
    def search(self, methods=AUTO_METHODS, typed=None):
        typed = typed or (self.net.address(), self.net.port)
        search = RobotSearch(self.net.settings('auto', typed), methods)
        self.addCleanup(search.close)
        return search

    def step(self, search, seconds):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            search.step(0.05)

    def test_the_firewall_is_looked_at_once_and_only_after_a_failed_search(self):
        asked, go_on = [], threading.Event()

        def look(proto, port, _host, *_rest):
            asked.append((proto, port))
            go_on.wait(5)
            return 'blocked'
        with mock.patch.object(firewall, 'look', look), mock.patch.object(firewall, 'matters', lambda _host: True), \
                mock.patch('robot.search.NOT_FOUND_S', 0.6):
            search = self.search(('udp_client',))
            self.step(search, 0.3)
            search.evidence(time.perf_counter())
            self.assertEqual(asked, [])
            self.step(search, 0.5)
            started = time.perf_counter()
            for _i in range(5):                                  # never waited for
                self.assertEqual(search.evidence(time.perf_counter()).firewall, '')
            self.assertLess(time.perf_counter() - started, 0.2)
            go_on.set()
            self.assertTrue(wait_for(lambda: search.evidence(time.perf_counter()).firewall == 'blocked', 2))
            self.assertEqual(asked, [('udp', self.net.port)])

    def test_the_check_of_a_connection_waits_for_the_answer_but_can_be_stopped(self):
        from robot.autodetect import check_connection
        from robot.settings import AutodetectSettings
        link = self.net.settings('auto', (self.net.address(), self.net.port))
        silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(silent.close)
        silent.bind((link.host, link.port))
        for seconds, stopped in ((0.7, False), (4.0, True)):
            with self.subTest(stopped=stopped), mock.patch.object(firewall, 'matters', lambda _host: True), \
                    mock.patch.object(firewall, 'look', lambda *_a: time.sleep(seconds) or 'no_rule'):
                stop = threading.Event()
                if stopped:
                    threading.Timer(3.0, stop.set).start()
                started = time.perf_counter()
                det = check_connection(link, AutodetectSettings(timeout_s=2.0), stop=stop)
                took = time.perf_counter() - started
                codes = [r.code for r in det.reasons]
                self.assertEqual('firewall' in codes, not stopped, codes)
                self.assertLess(took, 3.5)

    def test_loopback_has_no_firewall(self):
        self.assertFalse(firewall.matters('127.0.0.1'))
        self.assertFalse(firewall.matters('localhost'))
        self.assertTrue(firewall.matters('100.64.0.1'))
        self.assertTrue(firewall.matters(''))

    def test_a_connection_that_says_nothing_or_nonsense(self):
        server = socket.socket()
        self.addCleanup(server.close)
        address = (self.net.address(), self.net.port)
        server.bind(address)
        server.listen(1)
        search = self.search(('tcp_client',), address)
        self.step(search, 0.4)
        peer, _addr = server.accept()
        self.addCleanup(peer.close)
        self.step(search, 0.2)
        self.assertEqual([r.code for r in reasons(search.evidence(time.perf_counter()))], ['mute'])
        peer.sendall(b'HTTP/1.1 400 Bad Request\r\n\r\n')
        self.step(search, 0.3)
        self.assertEqual([r.code for r in reasons(search.evidence(time.perf_counter()))], ['no_mavlink'])


class ExplicitTypeTest(LinkCase):
    """A link with an explicit type gives the same reasons in its hint."""

    def hint(self, kind, typed, code, **values):
        drive = self.drive(kind, typed, no_heartbeat_hint_s=1.0, **values)
        self.assertTrue(wait_for(lambda: drive.link.status().hint_code == code, 6), drive.hints)
        return drive.link.status().hint

    def test_udp_with_a_closed_port(self):
        hint = self.hint('udp', (self.net.address(), self.net.port), 'udp_no_heartbeat')
        self.assertIn('UDP: порт {} закритий: перевірте порт'.format(self.net.port), hint)

    def test_udp_with_a_silent_port(self):
        address = (self.net.address(), self.net.port)
        silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)       # it takes our packets and says nothing
        self.addCleanup(silent.close)
        silent.bind(address)
        hint = self.hint('udp', address, 'udp_no_heartbeat')
        self.assertIn('Можливо, робот вимкнений', hint)
        self.assertIn('Можливо, не той порт', hint)
        silent.setblocking(False)
        silent.sendto(b'not mavlink at all', ('127.0.0.1', self.net.port))
        # nothing of the control socket changed: it stays open and hears whoever begins
        self.assertTrue(silent.recv(2000))

    def test_tcp_refused(self):
        hint = self.hint('tcp_client', (self.net.address(), self.net.port), 'tcp_refused')
        self.assertIn('порт {} закритий: перевірте порт'.format(self.net.port), hint)

    def test_a_slow_name_server_does_not_hold_the_stop(self):
        real = socket.getaddrinfo

        def slow(host, *args, **kwargs):
            if host == 'rover.test':
                time.sleep(3.0)
                raise socket.gaierror(11001, 'no such host')
            return real(host, *args, **kwargs)
        with mock.patch.object(socket, 'getaddrinfo', slow):
            for kind in ('udp', 'tcp_client', 'auto', 'tcp_listen'):
                with self.subTest(kind=kind):
                    drive = self.drive(kind, ('rover.test', self.net.port))
                    time.sleep(0.3)
                    started = time.perf_counter()
                    drive.link.close()
                    self.assertLess(time.perf_counter() - started, 0.5)
                    self.assertFalse(drive.link._thread is not None and drive.link._thread.is_alive())

    def test_the_program_is_named_that_holds_the_port(self):
        busy = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(busy.close)
        busy.bind(('127.0.0.1', self.net.port))
        hint = self.hint('udp', (self.net.address(), self.net.port), 'listen_busy')
        self.assertIn('python.exe', hint)


if __name__ == '__main__':
    unittest.main()
