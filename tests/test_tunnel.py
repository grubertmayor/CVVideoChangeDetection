"""robot/tunnel.py: the tunnel to the robot / camera, read without config (S7 V1)."""
import json
import subprocess
import time

from tests import WatchdogTestCase

STATUS = json.dumps({
    'Self': {'HostName': 'gcs-pc', 'DNSName': 'gcs-pc.tail1234.ts.net.', 'TailscaleIPs': ['100.64.1.73']},
    'Peer': {'nodekey:1': {'HostName': 'bucefal2', 'DNSName': 'bucefal2.tail1234.ts.net.',
                           'TailscaleIPs': ['100.64.0.218', 'fd7a:115c:a1e0::1'], 'Online': True}}})
PONG_DIRECT = 'pong from bucefal2 (100.64.0.218) via 203.0.113.5:41641 in 35ms\n'
PONG_RELAY = 'pong from bucefal2 (100.64.0.218) via DERP(fra) in 120ms\n'
NOW = 1_765_800_000
WG_DUMP = ('wg0\tPRIVATE\tPUBLIC\t51820\toff\n'
           'wg0\tPEERKEY\t(none)\t198.51.100.7:51820\t10.8.0.2/32,192.168.88.0/24\t{}\t1288490188\t41943040\t25\n')


def runner(outputs):
    calls = []

    def run(args, timeout_s):
        calls.append(args)
        key = args[1]
        value = outputs[key]
        if isinstance(value, Exception):
            raise value
        return value
    run.calls = calls
    return run


class FindPeerTest(WatchdogTestCase):
    def test_by_address_host_name_and_magicdns(self):
        from robot.tunnel import find_peer
        for host in ('100.64.0.218', 'bucefal2', 'BUCEFAL2', 'bucefal2.tail1234.ts.net', 'bucefal2.tail1234.ts.net.'):
            self.assertEqual(find_peer(STATUS, host), ('100.64.0.218', 'bucefal2', True), host)
        self.assertIsNone(find_peer(STATUS, '192.168.1.64'))


class WireGuardTest(WatchdogTestCase):
    def test_the_peer_covering_the_address(self):
        from robot.tunnel import parse_wg_dump
        path = parse_wg_dump(WG_DUMP.format(NOW - 35), '192.168.88.10', NOW)
        self.assertEqual((path.kind, path.state, path.handshake_age_s), ('wireguard', 'ok', 35))
        self.assertEqual(path.short(), 'WG 35 с')
        self.assertIn('handshake 35 с тому, прийнято 1.2 ГБ / надіслано 40.0 МБ', path.journal_text())
        self.assertIsNone(parse_wg_dump(WG_DUMP.format(NOW - 35), '10.9.0.1', NOW))

    def test_a_stale_and_a_missing_handshake(self):
        from robot.tunnel import parse_wg_dump
        stale = parse_wg_dump(WG_DUMP.format(NOW - 400), '10.8.0.2', NOW)
        self.assertEqual(stale.state, 'stale')
        self.assertIn('тунель не оновлюється', stale.journal_text())
        self.assertIn('docs/weak_link_setup.md, розділ 3', stale.journal_text())
        self.assertEqual(stale.readiness()[0], '⚠')
        self.assertEqual(parse_wg_dump(WG_DUMP.format(0), '10.8.0.2', NOW).state, 'no_handshake')


class WatchTest(WatchdogTestCase):
    def test_tailscale_by_magicdns_name_direct_then_relay(self):
        from robot.tunnel import TunnelWatch
        changes = []
        outputs = {'status': (0, STATUS), 'ping': (0, PONG_DIRECT)}
        w = TunnelWatch('bucefal2', on_change=lambda old, new: changes.append(new.state), ts_cli='ts', wg_cli=None,
                        runner=runner(outputs))
        self.assertTrue(w.available)
        self.assertEqual(w.check().short(), 'TS direct 35 ms')
        outputs['ping'] = (0, PONG_RELAY)
        relay = w.check()
        self.assertEqual(relay.state, 'relay')
        self.assertIn('відео по UDP поводиться як TCP', relay.journal_text())
        self.assertEqual(changes, ['direct', 'relay'])

    def test_wireguard_when_not_a_tailnet_peer(self):
        from robot.tunnel import TunnelWatch
        outputs = {'status': (0, STATUS), 'show': (0, WG_DUMP.format(NOW - 20))}
        w = TunnelWatch('192.168.88.10', ts_cli='ts', wg_cli='wg', runner=runner(outputs), clock=lambda: NOW)
        self.assertEqual(w.check().short(), 'WG 20 с')

    def test_wg_without_admin_rights(self):
        from robot.tunnel import TunnelWatch
        outputs = {'show': (1, 'Unable to access interface: Access is denied.\n')}
        path = TunnelWatch('192.168.88.10', ts_cli=None, wg_cli='wg', runner=runner(outputs)).check()
        self.assertEqual(path.state, 'no_access')
        self.assertIn('прав адміністратора', path.journal_text())

    def test_nothing_known_is_not_checked(self):
        from robot.tunnel import TunnelWatch
        outputs = {'status': (0, STATUS), 'show': (0, WG_DUMP.format(NOW))}
        path = TunnelWatch('203.0.113.9', ts_cli='ts', wg_cli='wg', runner=runner(outputs)).check()
        self.assertEqual(path.kind, 'none')
        self.assertEqual(path.readiness(), ('✓', 'не визначено / не перевіряється'))
        self.assertIsNone(path.short())

    def test_a_failing_cli_is_logged_not_raised(self):
        from robot.tunnel import TunnelWatch
        outputs = {'status': OSError('no cli'), 'show': subprocess.TimeoutExpired('wg', 5)}
        with self.assertLogs('robot.tunnel', 'WARNING'):
            path = TunnelWatch('10.8.0.2', ts_cli='ts', wg_cli='wg', runner=runner(outputs)).check()
        self.assertEqual(path.kind, 'none')

    def test_this_pc_is_never_watched(self):
        from robot.tunnel import TunnelWatch
        self.assertFalse(TunnelWatch('127.0.0.1', ts_cli='ts', wg_cli='wg').available)
        self.assertFalse(TunnelWatch('10.0.0.5', ts_cli=None, wg_cli=None).available)


class ReviewFixesTest(WatchdogTestCase):
    def test_a_failed_status_read_keeps_the_last_state(self):
        from robot.tunnel import TunnelWatch
        changes = []
        outputs = {'status': (0, STATUS), 'ping': (0, PONG_RELAY)}
        w = TunnelWatch('bucefal2', on_change=lambda old, new: changes.append(new.state), ts_cli='ts', wg_cli=None,
                        runner=runner(outputs))
        w.check()
        outputs['status'] = subprocess.TimeoutExpired('tailscale', 5)
        with self.assertLogs('robot.tunnel', 'WARNING'):
            self.assertEqual(w.check().state, 'relay')
        self.assertEqual(changes, ['relay'])

    def test_a_check_that_raises_does_not_end_the_watch(self):
        from robot.tunnel import TunnelWatch
        w = TunnelWatch('10.8.0.2', ts_cli=None, wg_cli='wg', runner=runner({}), interval_s=0.01)
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError('parser bug')
        w.check = boom
        with self.assertLogs('robot.tunnel', 'WARNING'):
            w.start()
            deadline = time.perf_counter() + 5
            while len(calls) < 3 and time.perf_counter() < deadline:
                time.sleep(0.01)
            w.close()
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(w.path().kind, 'none')

    def test_longest_prefix_wins_and_a_catch_all_alone_is_not_a_tunnel(self):
        from robot.tunnel import parse_wg_dump
        dump = ('wg0\tFULL\t(none)\t198.51.100.1:51820\t0.0.0.0/0\t{}\t1\t2\t0\n'
                'wg1\tSITE\t(none)\t198.51.100.7:51820\t10.8.0.0/24\t{}\t3\t4\t25\n'
                'wg1\tBAD\t(none)\t198.51.100.9:51820\t10.8.0.0/16\tnot-a-number\t5\t6\t0\n').format(NOW - 500, NOW - 9)
        path = parse_wg_dump(dump, '10.8.0.5', NOW)
        self.assertEqual((path.state, path.endpoint), ('ok', '198.51.100.7:51820'))
        self.assertIsNone(parse_wg_dump(dump, '192.168.1.50', NOW))

    def test_the_live_node_wins_over_an_old_one_with_the_same_host_name(self):
        from robot.tunnel import find_peer
        status = json.dumps({'Peer': {
            'old': {'HostName': 'bucefal', 'DNSName': 'bucefal.tailX.ts.net.', 'TailscaleIPs': ['100.64.0.1'],
                    'Online': False},
            'new': {'HostName': 'bucefal', 'DNSName': 'bucefal-1.tailX.ts.net.', 'TailscaleIPs': ['100.64.0.2'],
                    'Online': True}}})
        self.assertEqual(find_peer(status, 'bucefal-1')[0], '100.64.0.2')
        self.assertEqual(find_peer(status, 'bucefal.tailX.ts.net')[0], '100.64.0.1')    # named exactly
        with self.assertRaises(ValueError):
            find_peer('[1, 2]', 'bucefal')
