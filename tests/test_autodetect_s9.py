"""S9.2: auto-detect the connection (robot.autodetect) and where it is used (robot_profiles, robot_profile).

fake_robot in each mode: TCP server, UDP server, pushing to our listen port (from another address than typed: the
bucefal / WireGuard case), two robots, a foreign GCS, a busy port, nothing found; serial through mocked ports (one
MAVLink port, one that is not MAVLink and must receive no bytes)."""
import os
import random
import socket
import tempfile
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

FAST = dict(timeout_s=4.0, settle_s=0.5, serial_listen_s=0.6)


def _settings():
    from robot.settings import AutodetectSettings
    return AutodetectSettings(**FAST)


def _free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(('0.0.0.0', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _closed_tcp_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _robot(*extra, listen=None):
    from tests.robot_helpers import start_robot
    return start_robot(*extra, listen=listen)


class GcsSender:
    """Another ground station: its HEARTBEAT (type GCS, sysid 200) to a port, twice a second."""

    def __init__(self, port, sysid=200):
        from robot.mavlink_v2 import mavlink
        self.mav = mavlink.MAVLink(None, srcSystem=sysid, srcComponent=190)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.stop = threading.Event()
        self.port = port
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        from robot.mavlink_v2 import mavlink
        while not self.stop.is_set():
            msg = mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 4, 3)
            self.sock.sendto(msg.pack(self.mav), ('127.0.0.1', self.port))
            self.stop.wait(0.3)

    def close(self):
        self.stop.set()
        self.thread.join(1)
        self.sock.close()


class WordsTest(WatchdogTestCase):
    def test_forms(self):
        from robot.autodetect import detection_words
        self.assertEqual(detection_words(['100.64.1.204', '14550']), ('network', '100.64.1.204', 14550))
        self.assertEqual(detection_words(['auto', 'robot.tailnet.ts.net', '5760']),
                         ('network', 'robot.tailnet.ts.net', 5760))
        self.assertEqual(detection_words(['serial']), ('serial', None))
        self.assertEqual(detection_words(['auto', 'serial']), ('serial', None))
        self.assertEqual(detection_words(['serial', 'COM5']), ('serial', 'COM5'))
        for explicit in (['tcp_client', 'h', '5760'], ['tcp:h:5760'], ['robot1'], ['serial', 'COM5', '57600'],
                         ['udp_listen', '0.0.0.0', '14550']):
            self.assertIsNone(detection_words(explicit), explicit)
        for bad in (['auto'], ['h', '70000']):
            with self.assertRaises(ValueError):
                detection_words(bad)


class NetworkTest(WatchdogTestCase):
    def _detect(self, host, port, listen_ports=(), **kw):
        from robot import autodetect
        det = autodetect.detect([host, str(port)], settings=_settings(), listen_ports=listen_ports, **kw)
        self.table = '\n'.join(det.table())
        return det

    def test_tcp_server(self):
        robot = _robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(robot.stop)
        det = self._detect('127.0.0.1', robot.port)
        self.assertTrue(det.found, self.table)
        self.assertEqual((det.chosen.method, det.sysid), ('tcp_client', 1))
        self.assertIsNotNone(det.chosen.rtt_s)
        s = det.settings()
        self.assertEqual((s.transport, s.host, s.port), ('tcp_client', '127.0.0.1', robot.port))
        self.assertLess(det.elapsed_s, FAST['timeout_s'] + 1.0)
        self.assertIn('GROUND_ROVER', self.table)

    def test_udp_server(self):
        robot = _robot(listen='udp:127.0.0.1:0')
        self.addCleanup(robot.stop)
        det = self._detect('127.0.0.1', robot.port)
        self.assertEqual(det.chosen.method, 'udp_client', self.table)
        tcp = next(p for p in det.probes if p.method == 'tcp_client')
        self.assertFalse(tcp.ok)
        self.assertTrue(tcp.why, self.table)                                   # why it failed is said

    def test_robot_pushing_from_another_address(self):
        # bucefal: the typed address answers nothing; the robot pushes to our port from another address
        lp = _free_udp_port()
        robot = _robot('--push', 'udp:127.0.0.1:{}'.format(lp))
        self.addCleanup(robot.stop)
        det = self._detect('127.0.0.2', _closed_tcp_port(), listen_ports=(lp,))
        self.assertTrue(det.found, self.table)
        self.assertEqual((det.chosen.method, det.chosen.host, det.chosen.port), ('udp_listen', '0.0.0.0', lp))
        self.assertTrue(det.chosen.other_source)
        self.assertIn('не з введеної адреси, а з іншої (127.0.0.1)', self.table)
        self.assertIn('WireGuard', self.table)
        self.assertIn('будь-яке джерело', self.table)

    def test_rule_prefers_udp_client_to_listen(self):
        lp = _free_udp_port()
        server = _robot(listen='udp:127.0.0.1:0')
        self.addCleanup(server.stop)
        pusher = _robot('--push', 'udp:127.0.0.1:{}'.format(lp))
        self.addCleanup(pusher.stop)
        from robot.settings import AutodetectSettings
        from robot import autodetect
        # the default settle (1.5 s): the pusher's HEARTBEAT (1 Hz) reaches the listen probe after udp_client answered
        det = autodetect.detect(['127.0.0.1', str(server.port)], listen_ports=(lp,),
                                settings=AutodetectSettings(timeout_s=4.0))
        self.table = '\n'.join(det.table())
        self.assertEqual(det.chosen.method, 'udp_client', self.table)
        self.assertTrue(any(p.method == 'udp_listen' and p.ok for p in det.probes), self.table)
        self.assertIn('правило: serial > udp_client > udp_listen > tcp_client', self.table)

    def test_busy_port_is_reported(self):
        lp = _free_udp_port()
        holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.bind(('0.0.0.0', lp))
        self.addCleanup(holder.close)
        det = self._detect('127.0.0.1', _closed_tcp_port(), listen_ports=(lp,))
        busy = next(p for p in det.probes if p.port == lp and p.method == 'udp_listen')
        self.assertEqual(busy.status, 'busy', self.table)
        self.assertIn('порт {} зайнятий'.format(lp), busy.why)
        self.assertIn('цей варіант не перевірено', self.table)

    def test_listen_address_not_on_this_pc_is_explained(self):
        from robot import autodetect
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        with self.assertRaises(OSError) as ctx:
            sock.bind(('203.0.113.7', 14550))                                 # TEST-NET-3: never on this PC
        self.assertTrue(autodetect.not_local_address(ctx.exception), ctx.exception)
        text = autodetect.not_local_text('203.0.113.7', 14550)
        self.assertIn('ЛОКАЛЬНУ адресу (0.0.0.0', text)
        self.assertIn('udp_listen 0.0.0.0 14550', text)

    def test_two_vehicles_ask_which(self):
        from robot import autodetect
        lp = _free_udp_port()
        for sysid in (1, 2):
            robot = _robot('--push', 'udp:127.0.0.1:{}'.format(lp), '--sysid', str(sysid))
            self.addCleanup(robot.stop)
        det = self._detect('127.0.0.2', _closed_tcp_port(), listen_ports=(lp,))
        self.assertTrue(det.needs_sysid, self.table)
        self.assertFalse(det.found)
        self.assertEqual({v.sysid for v in det.vehicles}, {1, 2})
        self.assertIn('вкажіть --sysid N', det.failure_text())
        picked = autodetect.choose(det, 2)
        self.assertTrue(picked.found)
        self.assertEqual(picked.settings().target_sysid, 2)

    def test_foreign_gcs_is_reported_not_picked(self):
        lp = _free_udp_port()
        gcs = GcsSender(lp)
        self.addCleanup(gcs.close)
        det = self._detect('127.0.0.2', _closed_tcp_port(), listen_ports=(lp,))
        self.assertFalse(det.found, self.table)
        self.assertIn('чути лише іншу наземну станцію (200/190)', self.table)
        robot = _robot('--push', 'udp:127.0.0.1:{}'.format(lp))
        self.addCleanup(robot.stop)
        det = self._detect('127.0.0.2', _closed_tcp_port(), listen_ports=(lp,))
        self.assertEqual(det.sysid, 1, self.table)
        self.assertIn('Інша наземна станція на лінії: sysid 200 comp 190', self.table)

    def test_nothing_found_says_what_failed(self):
        lp = _free_udp_port()
        det = self._detect('127.0.0.1', _closed_tcp_port(), listen_ports=(lp,))
        self.assertFalse(det.found)
        self.assertEqual({p.method for p in det.probes}, {'tcp_client', 'udp_client', 'udp_listen'})
        self.assertTrue(all(p.why for p in det.probes), self.table)
        self.assertIn('Не вибрано: робота не знайдено', self.table)
        self.assertLess(det.elapsed_s, FAST['timeout_s'] + 1.5)


class SerialDetectTest(WatchdogTestCase):
    """COM5: MAVLink at 115200 (a fake_robot pushing through a bridge; other bauds give noise); COM7: not MAVLink."""

    def test_scan_finds_the_mavlink_port_and_sends_nothing_to_the_other(self):
        from robot import autodetect
        from robot import link as link_mod
        bridge = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        bridge.bind(('127.0.0.1', 0))
        self.addCleanup(bridge.close)
        robot = _robot('--push', 'udp:127.0.0.1:{}'.format(bridge.getsockname()[1]))
        self.addCleanup(robot.stop)
        opened = []

        class Port:
            def __init__(self, device, baud):
                self.device, self.baud, self.written = device, baud, bytearray()
                self.rng = random.Random(baud)
                opened.append(self)

            def read(self, n):
                if self.device == 'COM5' and self.baud == 115200:
                    bridge.settimeout(0.05)
                    try:
                        return bridge.recv(65535)
                    except socket.timeout:
                        return b''
                time.sleep(0.02)
                return bytes(self.rng.randrange(256) for _ in range(32))      # noise, never a valid frame

            def write(self, data):
                self.written += data
                return len(data)

            def close(self):
                pass

        original = link_mod.open_serial_port
        link_mod.open_serial_port = Port
        self.addCleanup(setattr, link_mod, 'open_serial_port', original)
        ports = [autodetect.PortInfo('COM5', 'USB Serial Device', 0x1209, 0x5741),
                 autodetect.PortInfo('COM7', 'USB-SERIAL CH340', 0x1A86, 0x7523)]
        det = autodetect.detect(['serial'], settings=_settings(), serial_ports=ports)
        table = '\n'.join(det.table())
        self.assertTrue(det.found, table)
        self.assertEqual((det.chosen.host, det.chosen.port), ('COM5', 115200))
        self.assertEqual(det.settings().baud, 115200)
        self.assertEqual([p.baud for p in opened if p.device == 'COM5'], [57600, 115200])    # stops at the hit
        self.assertEqual(sum(len(p.written) for p in opened if p.device == 'COM7'), 0)     # not MAVLink: no bytes
        self.assertEqual([p.baud for p in opened if p.device == 'COM7'], list(autodetect.SERIAL_BAUDS))
        self.assertIn('1209:5741', table)
        self.assertIn('нічого не надсилалось', table)

    def test_no_ports(self):
        from robot import autodetect
        det = autodetect.detect(['serial'], settings=_settings(), serial_ports=[])
        self.assertFalse(det.found)
        self.assertIn('Послідовних портів (COM) не знайдено', '\n'.join(det.table()))


class ProfileTest(WatchdogTestCase):
    def setUp(self):
        from robot import privacy
        privacy.reset()
        self.folder = tempfile.mkdtemp()
        self.robot = _robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(self.robot.stop)

    def _main(self, *argv, answers=()):
        from tools import robot_profile
        out, answers = [], list(answers)
        code = robot_profile.main(['--mapping-dir', self.folder] + list(argv), say=out.append,
                                  ask=lambda q: (out.append(q), answers.pop(0))[1])
        return code, '\n'.join(out)

    def test_add_by_host_port_saves_the_detected_connection(self):
        from robot.robot_profiles import ProfileStore
        code, out = self._main('add', 'r1', '127.0.0.1', str(self.robot.port))
        self.assertEqual(code, 0, out)
        p = ProfileStore(self.folder).get('r1')
        self.assertEqual((p.transport, p.host, p.port, p.detected), ('tcp_client', '127.0.0.1', self.robot.port, True))
        self.assertEqual(p.typed, '127.0.0.1 {}'.format(self.robot.port))
        self.assertRegex(p.detected_at, r'^\d{4}-\d\d-\d\d \d\d:\d\d$')
        self.assertNotIn(str(self.robot.port), out)                           # masked (S6.10.2)
        code, out = self._main('show', 'r1')
        self.assertIn('визначено автоматично', out)

    def test_detect_again_asks_before_replacing(self):
        from robot.robot_profiles import ProfileStore, RobotProfile
        store = ProfileStore(self.folder)
        store.add(RobotProfile('r1', 'udp_client', '127.0.0.1', self.robot.port, detected=True,
                               detected_at='2026-12-01 10:00', typed='127.0.0.1 {}'.format(self.robot.port)))
        code, out = self._main('detect', 'r1', answers=['ні'])
        self.assertEqual(code, 1, out)
        self.assertEqual(store.get('r1').transport, 'udp_client')
        code, out = self._main('detect', 'r1', answers=['так'])
        self.assertEqual(code, 0, out)
        self.assertEqual(store.get('r1').transport, 'tcp_client')

    def test_old_profiles_file_still_loads(self):
        import json
        from robot.robot_profiles import ProfileStore, PROFILES_FILE
        with open(os.path.join(self.folder, PROFILES_FILE), 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'profiles': {'old': {'transport': 'tcp_client', 'host': 'h.example.com',
                                                          'port': 5760, 'sysid': 0, 'notes': '', 'cameras': []}}}, f)
        p = ProfileStore(self.folder).get('old')
        self.assertFalse(p.detected)
        self.assertNotIn('detected', p.to_json())                             # written back as before

    def test_resolve_raw_host_port_detects_each_run(self):
        from robot.robot_profiles import DetectionFailed, ProfileStore, resolve
        resolved = resolve(['127.0.0.1', str(self.robot.port)], ProfileStore(self.folder))
        self.assertEqual(resolved.settings.transport, 'tcp_client')
        self.assertIsNotNone(resolved.detection)
        self.assertIn('Вибрано: tcp_client', resolved.hint)
        self.assertIn('robot_profile add <назва> 127.0.0.1', resolved.hint)
        with self.assertRaises(DetectionFailed) as ctx:
            resolve(['127.0.0.1', str(_closed_tcp_port())], ProfileStore(self.folder),
                    detector=lambda words, sysid=0: __import__('robot.autodetect', fromlist=['x']).detect(
                        words, sysid, _settings(), listen_ports=()))
        self.assertIn('робота не знайдено', str(ctx.exception))
        self.assertIn('tcp_client', str(ctx.exception))                       # the table is in the error

    def test_a_saved_profile_is_not_detected_again(self):
        from robot.robot_profiles import ProfileStore, RobotProfile, resolve
        ProfileStore(self.folder).add(RobotProfile('r1', 'tcp_client', '127.0.0.1', self.robot.port, detected=True,
                                                   typed='127.0.0.1 1'))
        calls = []
        resolved = resolve(['r1'], ProfileStore(self.folder), detector=lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])
        self.assertTrue(resolved.detected)


class ConnectWatchTest(WatchdogTestCase):
    def test_hint_once_when_a_detected_profile_does_not_connect(self):
        import types
        from robot.autodetect import ConnectWatch
        from robot.link import LinkState

        class Link:
            state = LinkState.CONNECTING

            def subscribe(self, event, fn):
                self.fn = fn
                return lambda: None

            def status(self):
                return types.SimpleNamespace(state=self.state)
        said = []
        watch = ConnectWatch(Link(), 'r1', 0.3, said.append)
        self.addCleanup(watch.close)
        self.assertTrue(wait_for(lambda: said, 2))
        time.sleep(0.4)
        self.assertEqual(len(said), 1)
        self.assertIn('pixi run robot_profile detect r1', said[0])
        link = Link()
        ok = []
        watch2 = ConnectWatch(link, 'r2', 0.3, ok.append)
        self.addCleanup(watch2.close)
        link.fn(LinkState.WAITING_HEARTBEAT, LinkState.CONNECTED, None)
        time.sleep(0.6)
        self.assertEqual(ok, [])

    def test_closed_watch_says_nothing_and_unsubscribes(self):
        """Review S9.2: a tool that ends before the hint time closes its watch: no hint after the run."""
        import types
        from robot.autodetect import ConnectWatch
        from robot.link import LinkState
        removed = []

        class Link:
            def subscribe(self, event, fn):
                return lambda: removed.append(event)

            def status(self):
                return types.SimpleNamespace(state=LinkState.CONNECTING)
        said = []
        watch = ConnectWatch(Link(), 'r1', 0.2, said.append)
        watch.close()
        watch.close()
        time.sleep(0.5)
        self.assertEqual((said, removed), ([], ['state']))
        watch._check()                       # a timer that fired just before cancel()
        self.assertEqual(said, [])


class SmallerS96Test(WatchdogTestCase):
    def test_udp_listen_with_an_address_not_on_this_pc_explained_in_every_tool(self):
        from robot.link import MavLink
        from robot.settings import parse_connection
        link = MavLink(parse_connection('udp_listen 203.0.113.7 14550')).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().hint_code == 'listen_not_local', 3), link.status())
        self.assertIn('ЛОКАЛЬНУ адресу (0.0.0.0', link.status().hint)

    def test_udp_listen_on_a_busy_port_says_so(self):
        from robot.link import MavLink
        from robot.settings import parse_connection
        lp = _free_udp_port()
        holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.bind(('0.0.0.0', lp))
        self.addCleanup(holder.close)
        link = MavLink(parse_connection('udp_listen 0.0.0.0 {}'.format(lp))).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().hint_code == 'listen_busy', 3), link.status())
        self.assertIn('зайнятий', link.status().hint)

    def test_tunnel_shown_with_the_mtu_warning(self):
        from robot import autodetect
        from robot.tunnel import TunnelPath

        class Watch:
            available = True

            def __init__(self, host):
                self.host = host

            def check(self):
                return TunnelPath('wireguard', 'ok', handshake_age_s=35)
        notes = autodetect.tunnel_notes('10.8.0.2', Watch)
        self.assertEqual(notes[0], 'Тунель: WG 35 с')
        self.assertIn('pixi run path_mtu_check 10.8.0.2', notes[1])
        Watch.available = False
        self.assertEqual(autodetect.tunnel_notes('10.8.0.2', Watch), [])

    def test_a_reconnect_never_detects_again(self):
        """S9.6 / S7 C3: detection runs only when a tool resolves what was typed; MavLink reconnects on the same
        transport (no autodetect import in its reconnect path)."""
        import inspect
        from robot import link
        self.assertNotIn('autodetect.detect', inspect.getsource(link.MavLink))


class OwnFramesTest(WatchdogTestCase):
    def test_our_own_heartbeat_is_not_mavlink_from_the_robot(self):
        """SITL run (S9.4): the listen probe on the typed port heard the udp_client probe's own HEARTBEAT and said
        «MAVLink є (5 кадрів)»."""
        from robot import autodetect
        frames = autodetect._Frames()
        frames.feed(autodetect.gcs_heartbeat() * 3, time.perf_counter())
        self.assertEqual((frames.frames, frames.vehicles, frames.gcs), (0, {}, set()))
