"""S6.6: robot/tailscale.py reads the Tailscale path to the robot from recorded CLI outputs (no CLI needed).

The `local` and `no matching peer` texts were recorded from tailscale 1.102.4 on Windows; the pong lines follow
its `pong from NAME (IP) via ENDPOINT in N ms` format (addresses here are documentation examples)."""
import json
import types
import subprocess
import threading

from tests import WatchdogTestCase

PONG_DIRECT = 'pong from robot-1 (100.64.0.218) via 203.0.113.5:41641 in 35ms\n'
PONG_RELAY = 'pong from robot-1 (100.64.0.218) via DERP(fra) in 120ms\n'
LOCAL = '100.64.1.73 is local Tailscale IP\n'
NO_PEER = 'no matching peer\n'
TIMEOUT = 'ping "100.64.0.218" timed out\n'
STATUS = json.dumps({
    'Self': {'HostName': 'gcs-pc', 'TailscaleIPs': ['100.64.1.73'], 'Online': True},
    'Peer': {'nodekey:1': {'HostName': 'robot-1', 'TailscaleIPs': ['100.64.0.218', 'fd7a:115c:a1e0::1'],
                           'Online': True, 'Relay': 'fra', 'CurAddr': ''},
             'nodekey:2': {'HostName': 'other', 'TailscaleIPs': ['100.64.1.13'], 'Online': False}}})


class ParseTest(WatchdogTestCase):
    def test_pong_direct_and_relay(self):
        from robot.tailscale import parse_ping
        p = parse_ping(PONG_DIRECT)
        self.assertEqual((p.kind, p.endpoint, p.latency_ms, p.peer), ('direct', '203.0.113.5:41641', 35.0, 'robot-1'))
        self.assertEqual(p.short(), 'TS direct 35 ms')
        p = parse_ping(PONG_RELAY)
        self.assertEqual((p.kind, p.region, p.latency_ms), ('relay', 'fra', 120.0))
        self.assertEqual(p.short(), 'TS relay fra 120 ms')
        self.assertIn('DERP fra', p.journal_text())
        self.assertIn('tailscale netcheck', p.journal_text())

    def test_other_answers(self):
        from robot.tailscale import parse_ping
        self.assertEqual(parse_ping(LOCAL).kind, 'local')
        self.assertEqual(parse_ping(NO_PEER).kind, 'not_tailnet')
        self.assertIsNone(parse_ping(NO_PEER).short())
        self.assertEqual(parse_ping(TIMEOUT).kind, 'no_reply')
        self.assertEqual(parse_ping('').kind, 'unknown')

    def test_tailnet_addresses_and_status(self):
        from robot.tailscale import is_tailnet_ip, parse_status
        self.assertTrue(is_tailnet_ip('100.64.0.218'))
        self.assertTrue(is_tailnet_ip('100.127.255.1'))
        self.assertTrue(is_tailnet_ip('fd7a:115c:a1e0::1'))
        for host in ('100.128.0.1', '192.168.1.5', '127.0.0.1', 'robot.local'):
            self.assertFalse(is_tailnet_ip(host), host)
        self.assertEqual(parse_status(STATUS, '100.64.0.218'), ('robot-1', True))
        self.assertEqual(parse_status(STATUS, '100.64.1.73'), ('gcs-pc', True))
        self.assertIsNone(parse_status(STATUS, '100.64.9.9'))


class WatchTest(WatchdogTestCase):
    def runner(self, answers):
        calls = []

        def run(args, timeout_s):
            calls.append((args, timeout_s))
            if args[1] == 'status':
                return 0, STATUS
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return 0, answer
        return run, calls

    def test_path_changes_reported_not_latency(self):
        from robot.tailscale import TailscaleWatch
        changes = []
        run, calls = self.runner([PONG_RELAY, PONG_RELAY.replace('120ms', '140ms'), PONG_DIRECT,
                                  subprocess.TimeoutExpired('tailscale', 7), OSError('no cli')])
        w = TailscaleWatch('100.64.0.218', on_change=lambda old, new: changes.append(new.kind), cli='ts',
                           runner=run, timeout_s=5)
        self.assertTrue(w.available)
        for _ in range(5):
            w.check()
        self.assertEqual(changes, ['relay', 'direct', 'no_reply', 'unknown'])      # 120 -> 140 ms is not a change
        self.assertEqual(w.path().peer, 'robot-1')
        self.assertEqual(calls[0][0], ['ts', 'status', '--json'])                 # once
        self.assertEqual(calls[1][0], ['ts', 'ping', '--c', '1', '--timeout', '5s', '100.64.0.218'])
        self.assertEqual(sum(1 for c in calls if c[0][1] == 'status'), 1)
        self.assertTrue(all(c[1] <= 7 for c in calls))                          # always with a timeout
        self.assertEqual(w.errors, 1)

    def test_not_available_without_cli_or_for_a_lan_address(self):
        from robot.tailscale import TailscaleWatch
        self.assertFalse(TailscaleWatch('100.64.0.218', cli=None, runner=None).available)
        w = TailscaleWatch('192.168.1.5', cli='ts', runner=None).start()      # no thread, nothing to watch
        self.assertIsNone(w._thread)
        self.assertIsNone(w.path())

    def test_runs_in_a_background_thread_and_never_blocks_the_caller(self):
        from robot.tailscale import TailscaleWatch
        release = threading.Event()
        started = threading.Event()

        def slow(args, timeout_s):
            started.set()
            release.wait(5)
            return 0, STATUS if args[1] == 'status' else PONG_DIRECT
        w = TailscaleWatch('100.64.0.218', cli='ts', runner=slow, interval_s=30).start()
        self.addCleanup(w.close)
        self.assertTrue(started.wait(2))
        self.assertIsNone(w.path())                                              # the caller is not blocked
        release.set()
        for _ in range(100):
            if w.path() is not None:
                break
            threading.Event().wait(0.02)
        self.assertEqual(w.path().kind, 'direct')
        self.assertEqual(w._thread.name, 'tailscale-watch')
        self.assertTrue(w._thread.daemon)


class TeleopToolTailscaleTest(WatchdogTestCase):
    """tools/teleop.py: the status line shows the path; the journal gets path changes; --no-tailscale."""

    def test_status_and_journal(self):
        from robot.tailscale import parse_ping
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        args = teleop.parse_args(rig.argv())
        self.assertTrue(args.tailscale)
        self.assertFalse(teleop.parse_args(rig.argv('--no-tailscale')).tailscale)
        tool = teleop.TeleopTool(args, write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.journal.close)
        self.assertIsNone(tool.tailscale)                      # 127.0.0.1 is not a tailnet address
        tool.tailscale = types.SimpleNamespace(path=lambda: parse_ping(PONG_RELAY), close=lambda: None)
        self.assertIn('| TS relay fra 120 ms', tool.status_lines()[0])
        tool._on_tailscale(None, parse_ping(PONG_RELAY))
        tool._on_tailscale(parse_ping(PONG_RELAY), parse_ping(PONG_DIRECT))
        texts = [e.text for e in tool.journal.entries() if e.source == 'link']
        self.assertEqual(len(texts), 2)
        self.assertIn('DERP fra', texts[0])
        self.assertIn('напряму 35 мс (203.0.*.*:****)', texts[1])          # S6.10.2: the endpoint masked

    def test_watch_made_for_a_tailnet_host(self):
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        argv = ['udp_client', '100.64.0.218', '14550', '--mapping-dir', rig.folder]
        tool = teleop.TeleopTool(teleop.parse_args(argv), write=rig.write, joystick_factory=lambda: rig.fake,
                                 tailscale_cli='ts')
        self.addCleanup(tool.journal.close)
        self.assertEqual(tool.tailscale.host, '100.64.0.218')
        tool = teleop.TeleopTool(teleop.parse_args(argv + ['--no-tailscale']), write=rig.write,
                                 joystick_factory=lambda: rig.fake, tailscale_cli='ts')
        self.addCleanup(tool.journal.close)
        self.assertIsNone(tool.tailscale)
