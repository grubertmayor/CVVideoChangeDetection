"""S6.10.2: robot addresses and ports are never shown or logged (console, stderr, journal, --record)."""
import contextlib
import io
import os
import socket
import tempfile
import threading
import time
from unittest import mock

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

HOST = '127.0.0.2'  # simulate a private remote, distinct from the public localhost endpoint


def free_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


class MaskTest(WatchdogTestCase):
    def setUp(self):
        from robot import privacy
        privacy.reset()
        self.addCleanup(privacy.reset)
        self.p = privacy

    def test_public_local_endpoints_and_remote_ports_are_distinct(self):
        self.p.register('localhost', 14560)
        self.p.register('203.0.113.7', 14550)
        for text in ('[ WARN:0@8.0]', '16:20:14', '0.0.0.0:14550', '127.0.0.1:14560', 'localhost', 'порт 14550'):
            with self.subTest(text=text):
                self.assertEqual(self.p.mask(text), text)
        for text, expected in (
                ('порт 14551', 'порт ****'), ('порт 15000', 'порт ****'),
                ('203.0.113.7:14550', '203.0.*.*:****'), ('203.0.113.7 14550', '203.0.*.* ****'),
                ('rtsp://203.0.113.7:554/x', 'rtsp://203.0.*.*:****/x'),
                ('rtsp://user:pass@203.0.113.7/x', 'rtsp://***@203.0.*.*/x')):
            with self.subTest(text=text):
                self.assertEqual(self.p.mask(text), expected)
                self.assertEqual(self.p.mask(expected), expected)
        self.assertEqual(self.p.mask('rtsp://user:pass@203.0.113.7/x', show=True), 'rtsp://***@203.0.113.7/x')

    def test_detect_registers_listen_ports_before_progress(self):
        from robot.autodetect import detect_network
        from robot.settings import AutodetectSettings
        seen = []
        with mock.patch('robot.autodetect._probe_udp'):
            detect_network('', 15000, settings=AutodetectSettings(listen_ports=(14550, 14551, 15001)),
                           on_progress=lambda *args: seen.append(self.p.mask('14550 14551 15000 15001')))
        self.assertTrue(seen)
        self.assertEqual(set(seen), {'14550 **** **** ****'})

    def test_local_transport_and_listen_syntax(self):
        words = ['--listen', 'udp:15000', '--public-host', 'standcam', '--rtsp-port=18554']
        self.p.register_arguments(words)
        self.assertEqual(self.p.mask(' '.join(words)), '--listen udp:**** --public-host *** --rtsp-port=****')
        self.assertEqual(self.p.mask('udp:14550'), 'udp:14550')

    def test_rules(self):
        self.p.register('100.64.0.10', 15760, 'robot1')
        self.p.register('robot-pi.tail1234.ts.net', 5760)
        cases = {
            'TCP 100.64.0.10:15760: refused': 'TCP robot1: refused',
            'tcp_client 100.64.0.10 15760': 'tcp_client robot1',
            "[WinError 10054] ('100.64.0.10', 15760)": "[WinError 10054] ('robot1', ****)",
            'direct (192.0.2.43:41641)': 'direct (192.0.*.*:****)',
            'peer [fd7a:115c:a1e0::1]:41641 / fd7a:115c:a1e0::5': 'peer [fd7a:*]:**** / fd7a:*',
            'robot-pi.tail1234.ts.net:5760 via derp1f.tailscale.com': 'robot-pi.*:**** via derp1f.*',
            'udp_client admin:hunter2@10.0.0.5:14550': 'udp_client ***@10.0.*.*:****',
            'to port 15760, порт 5760': 'to port ****, порт ****',
            'sysid1-100.64.0.10:15760': 'sysid1-robot1',
            '10.1.2.3 15760': '10.1.*.* ****',
        }
        for raw, want in cases.items():
            self.assertEqual(self.p.mask(raw), want, raw)

    def test_what_is_not_an_address_stays(self):
        for text in ('12:05:33.120 [ІНФО] link: ok', 'ArduPilot 4.7.3', 'docs/robot_sim.md, robot.link',
                     'RC3 1500 / 1900 мкс', 'sysid1-0000000000abcdef', 'BAD_DATA [msgid 0]'):
            self.assertEqual(self.p.mask(text), text)

    def test_two_profiles_on_one_host(self):
        self.p.register('100.64.0.10', 15760, 'robot1')
        self.p.register('100.64.0.10', 15761, 'robot2')
        self.assertEqual(self.p.mask('100.64.0.10:15761 / 100.64.0.10:15760 / 100.64.0.10'),
                         'robot2 / robot1 / 100.64.*.*')

    def test_show_keeps_addresses_but_not_credentials(self):
        self.assertEqual(self.p.mask('a:b@10.0.0.5:14550', show=True), '***@10.0.0.5:14550')

    def test_masked_errors_hook(self):
        import sys
        import threading
        out = []
        old = sys.excepthook, threading.excepthook
        self.addCleanup(lambda: (setattr(sys, 'excepthook', old[0]), setattr(threading, 'excepthook', old[1])))
        self.p.install_masked_errors(out.append)
        try:
            raise OSError('[WinError 10061] 10.20.30.40:5760 refused')
        except OSError:
            sys.excepthook(*sys.exc_info())
        sys.excepthook(SystemExit, SystemExit(0), None)            # ignored, as by the default hook
        self.assertEqual(len(out), 1)
        self.assertIn('10.20.*.*:****', out[0])
        self.assertNotIn('10.20.30.40', out[0])


class ScanTest(WatchdogTestCase):
    """The scan: teleop, mav_probe, robot_setup and robot_audit against a fake_robot at a known address; the address and port
    appear nowhere (console, stderr, journal, record), also on reconnect, timeout, remote close and BAD_DATA."""

    def setUp(self):
        from robot import privacy
        from tests.robot_helpers import start_robot
        privacy.reset()
        self.addCleanup(privacy.reset)
        self.folder = tempfile.mkdtemp()
        self.port = free_port()
        self.robot = start_robot('--prearm-seconds', '0', '--outputs', 'passthrough',
                                 listen='tcp:{}:{}'.format(HOST, self.port))
        self.addCleanup(self.robot.stop)
        patcher = mock.patch.dict(os.environ, {'FRAMEGUARD_ROBOT_SETTINGS_DIR': self.folder})
        patcher.start()
        self.addCleanup(patcher.stop)

    def secrets(self, *ports):
        return [HOST] + [str(p) for p in (self.port,) + ports]

    def assert_clean(self, name, text, *ports):
        for secret in self.secrets(*ports):
            self.assertNotIn(secret, text, '{} shows {}:\n{}'.format(name, secret, text[-3000:]))

    def read(self, path):
        with open(path, encoding='utf-8') as f:
            return f.read()

    def run_teleop(self, *extra, events=None):
        from robot.control_input import MappingStore
        from robot.joystick import FakeJoystickSource
        from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping
        from tests.test_teleop_tool import ScriptedKeys
        from tools import teleop
        MappingStore(self.folder).save(mapping())
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            fake.set_axis(GUID, index, value)
        out = []
        journal, record = os.path.join(self.folder, 'j.jsonl'), os.path.join(self.folder, 'r.csv')
        stderr = io.StringIO()
        result = {}

        def run():
            with contextlib.redirect_stderr(stderr):
                result['code'] = teleop.main(
                    ['tcp_client', HOST, str(self.port), '--mapping-dir', self.folder, '--journal', journal,
                     '--record', record, '--tcp-stale-reconnect', '1.5', '--no-tailscale'] + list(extra),
                    write=out.append, keys=ScriptedKeys([(14.0, 'q')]), joystick_factory=lambda: fake,
                    in_place=False)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        if events:
            events()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        return ''.join(out), stderr.getvalue(), self.read(journal), self.read(record)

    def test_teleop_reconnect_stale_and_bad_data(self):
        def events():
            self.assertTrue(wait_for(lambda: self.robot.transport.connected, 5))
            time.sleep(2.0)
            self.robot.transport.send(b'\xfd\x09\x00\x00\x07\x01\x01\x00\x00\x00junk-bytes-' * 3)    # BAD_DATA
            time.sleep(1.0)
            self.robot.drop_client(reset=True)                       # remote close -> reconnect
            time.sleep(3.0)
            self.robot.mute = True                                   # silent server -> stale reconnect ("timeout")
            time.sleep(3.0)
            self.robot.mute = False
        console, stderr, journal, record = self.run_teleop(events=events)
        for name, text in (('console', console), ('stderr', stderr), ('journal', journal), ('record', record)):
            self.assert_clean(name, text)
        self.assertIn('tcp_client 127.0.*.* ****', console)
        self.assertIn('перепідключ', journal.lower() + console.lower())          # the paths were taken

    def test_show_addresses_is_console_only(self):
        console, _stderr, journal, _record = self.run_teleop('--show-addresses', events=lambda: (
            self.assertTrue(wait_for(lambda: self.robot.transport.connected, 5)), time.sleep(1.0),
            self.robot.drop_client(reset=True)))
        self.assertIn('{} {}'.format(HOST, self.port), console)
        self.assert_clean('journal', journal)

    def test_mav_probe_refused_and_robot_setup(self):
        from tools import mav_probe, robot_setup
        closed = free_port()
        lines, journal = [], os.path.join(self.folder, 'p.jsonl')
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            mav_probe.main(['tcp_client', HOST, str(closed), '--seconds', '2', '--journal', journal],
                           out=lines.append)
        text = '\n'.join(lines)
        self.assertIn('127.0.*.*', text)
        self.assert_clean('mav_probe', text + stderr.getvalue() + self.read(journal), closed)
        said = []
        with contextlib.redirect_stderr(stderr):
            robot_setup.main(['tcp_client', HOST, str(self.port), '--mapping-dir', self.folder, '--show'],
                             ask=lambda q: '', say=said.append)
        self.assertTrue(any(t.startswith('Ключ робота') for t in said), said)
        self.assert_clean('robot_setup', '\n'.join(said) + stderr.getvalue())

    def test_robot_audit(self):
        # S6.10.3: the audit, the question and the writes: masked; --show-addresses shows them in the console only
        from tools import robot_audit
        stderr = io.StringIO()
        said, asked = [], []
        with contextlib.redirect_stderr(stderr):
            code = robot_audit.main(['tcp_client', HOST, str(self.port), '--mapping-dir', self.folder],
                                    ask=lambda q: asked.append(q) or 'так', say=said.append)
        self.assertEqual(code, robot_audit.EXIT_OK, said)
        self.assertTrue(any('записано й прочитано назад' in t for t in said), said)
        self.assert_clean('robot_audit', '\n'.join(said + asked) + stderr.getvalue())
        said = []
        robot_audit.main(['tcp_client', HOST, str(self.port), '--mapping-dir', self.folder, '--check',
                          '--show-addresses'], say=said.append)
        self.assertIn('{} {}'.format(HOST, self.port), '\n'.join(said))

    def test_profile_name_instead_of_the_address(self):
        from robot.robot_profiles import ProfileStore, RobotProfile
        from tools import mav_probe
        ProfileStore(self.folder).add(RobotProfile('robot1', 'tcp_client', HOST, self.port))
        lines = []
        mav_probe.main(['robot1', '--seconds', '2'], out=lines.append)
        text = '\n'.join(lines)
        self.assertIn('robot1 (tcp_client)', text)
        self.assert_clean('mav_probe', text)


class ReviewFixesTest(WatchdogTestCase):
    peer = '203.0.113.7:18554'

    def test_window_journal(self):
        from ui.journal_model import UiJournal
        journal = UiJournal()
        journal.operator('test', self.peer)
        self.assertIn('203.0.*.*:****', journal.entries()[0].text)

    def test_csv(self):
        import csv
        from tools.teleop import MaskedCsv
        output = io.StringIO()
        MaskedCsv(csv.writer(output)).writerow([self.peer])
        self.assertEqual(output.getvalue().strip(), '203.0.*.*:****')

    def test_journal_log_file(self):
        from robot.journal import Journal
        from robot.settings import JournalSettings
        from tests.test_telemetry import FakeLink
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'test.jsonl')
            journal = Journal(FakeLink('ArduPilot'), settings=JournalSettings(journal_file=path))
            try:
                journal.operator(self.peer)
            finally:
                journal.close()
            with open(path, encoding='utf-8') as stream:
                text = stream.read()
            self.assertIn('203.0.*.*:****', text)
            self.assertNotIn(self.peer, text)

    def test_log_record(self):
        import logging
        lines = []
        handler = self.p.MaskedHandler(write=lines.append)
        handler.emit(logging.LogRecord('test', logging.WARNING, __file__, 1, '%s', (self.peer,), None))
        self.assertIn('203.0.*.*:****', lines[0])

    def setUp(self):
        from robot import privacy
        privacy.reset()
        self.addCleanup(privacy.reset)
        self.p = privacy

    def test_paired_statustext_is_masked_in_related(self):
        from robot.journal import Journal
        from tests.test_journal import statustext
        from tests.test_telemetry import FakeLink
        link = FakeLink('ArduPilot')
        journal = Journal(link)
        self.addCleanup(journal.close)
        entry = journal.command('ARM', 'DENIED')
        link.feed(statustext('PreArm: GCS 100.64.0.10:15760 lost', 4))
        self.assertTrue(entry.related, entry)
        self.assertNotIn('100.64.0.10', entry.line())
        self.assertIn('100.64.*.*:****', entry.line())

    def test_a_short_host_name_in_a_bad_connection_is_masked(self):
        from robot.robot_profiles import resolve
        with self.assertRaises(ValueError) as caught:
            resolve(['tcp:robot-pi:abc'], store=None)
        self.assertNotIn('robot-pi', self.p.mask(str(caught.exception)))
        with self.assertRaises(ValueError) as caught:
            resolve(['tcp_client', 'robot-pi', 'x'])
        self.assertNotIn('robot-pi', self.p.mask(str(caught.exception)))

    def test_tuple_ports_and_handler_errors(self):
        import logging
        self.assertEqual(self.p.mask("('100.64.0.10', 443)"), "('100.64.*.*', ****)")
        out = []
        handler = self.p.MaskedHandler(write=out.append)
        record = logging.LogRecord('robot.x', logging.WARNING, __file__, 1, 'peer %s:%d', ('100.64.0.10',), None)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            handler.emit(record)
        self.assertNotIn('100.64.0.10', stderr.getvalue())
        self.assertIn('not shown', stderr.getvalue())

    def test_status_block_is_masked_before_the_cut(self):
        from tools.teleop import Console
        out = []
        console = Console(out.append, in_place=True, width=30)
        console.block(['x' * 14 + ' ping 100.64.0.10 more'])
        self.assertNotIn('100.64.1', ''.join(out))
