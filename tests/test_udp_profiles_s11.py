import json
import tempfile
from pathlib import Path

from tests import WatchdogTestCase
from robot.autodetect import detection_words
from robot.robot_profiles import ProfileStore, resolve
from robot.settings import parse_connection
from tools import robot_profile


class UdpProfiles(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.store = ProfileStore(self.folder)

    def command(self, *args):
        self.assertEqual(robot_profile.main(['--mapping-dir', self.folder, *args], say=lambda line: None), 0)

    def test_forms(self):
        for spec, kind, local, host, port, bind in (
                ('udp 15001', 'udp', 15001, '', 0, '0.0.0.0'),
                ('udp 15001 base 15002', 'udp', 15001, 'base', 15002, '0.0.0.0'),
                ('udp_listen base 15001', 'udp_listen', 15001, 'base', 15001, '0.0.0.0'),
                ('udpin:15001', 'udp_listen', 15001, '', 15001, '0.0.0.0'),
                ('udp:10.0.0.7:15001', 'udp_listen', 15001, '', 15001, '10.0.0.7'),
                ('udp:15001', 'udp_listen', 15001, '', 15001, '0.0.0.0'),
                ('udp_client base 15002', 'udp', 15002, 'base', 15002, '0.0.0.0'),
                ('udp_client 127.0.0.1 15002', 'udp', 0, '127.0.0.1', 15002, '0.0.0.0'),
                ('udpout:base:15002', 'udp', 15002, 'base', 15002, '0.0.0.0')):
            with self.subTest(spec=spec):
                s = parse_connection(spec)
                self.assertEqual((s.transport, s.local_port, s.host, s.port, s.bind_host),
                                 (kind, local, host, port, bind))
                self.assertEqual(s.method, 'udp_client' if kind == 'udp' and host else 'udp_listen')
        self.assertEqual(detection_words(['base:15002']), ('network', 'base', 15002))

    def test_numeric_profile_is_not_a_port_probe(self):
        self.command('add', '007', 'udp', '15001', 'base', '15002')
        resolved = resolve(['007'], self.store, detector=lambda *a, **kw: self.fail('unexpected probe'))
        self.assertEqual(resolved.settings.local_port, 15001)

    def test_migrate_and_export(self):
        path = Path(self.store.path)
        backup = Path(str(path) + '.v1-backup')
        entries = {name: dict(transport=name, host=host, port=port, sysid=4, notes='test',
                              cameras=[dict(name='front', url='rtsp://localhost/a', role='main')],
                              control={'speed': 2}, macros=[dict(name='a', steps=[])])
                   for name, host, port in [('udp_client', 'base', 16001), ('udp_listen', '127.0.0.1', 16002),
                                           ('tcp_client', 'base', 16003), ('serial', 'COM7', 57600)]}
        path.write_text(json.dumps(dict(version=1, profiles={'p'+n: v for n, v in entries.items()})), encoding='utf8')
        original = path.read_bytes()
        first = self.store.all()
        self.assertEqual(len(first), 4)
        self.assertFalse(backup.exists())
        self.assertEqual(first['pudp_client'].local_port, 14550)
        self.assertEqual(first['pudp_listen'].bind_host, '127.0.0.1')
        self.assertEqual(first['pudp_listen'].local_port, 16002)
        for p in first.values():
            self.assertEqual((p.sysid, p.notes, p.cameras[0].name, dict(p.control), p.macros[0]['name']),
                             (4, 'test', 'front', {'speed': 2}, 'a'))
        self.command('add', 'plain')
        self.assertEqual(self.store.get('plain').local_port, 14550)
        self.assertEqual(json.loads(path.read_bytes())['version'], 2)
        self.assertEqual(backup.read_bytes(), original)
        self.store.remove('plain')
        self.assertEqual(self.store.all(), first)
        backup.write_bytes(b'keep')
        path.write_bytes(original)
        self.command('rename', 'pudp_client', 'new')
        self.assertEqual(backup.read_bytes(), b'keep')
        self.command('add', 'next', 'udp', '16000', 'base', '16001')
        self.assertEqual(self.store.find('udp', 'base', 16001, 16000), ['next'])
        export = str(path.with_suffix('.export'))
        self.command('export', export, '--with-addresses')
        saved = self.store.all()
        path.unlink()
        self.command('import', export)
        self.assertEqual(self.store.all(), saved)
