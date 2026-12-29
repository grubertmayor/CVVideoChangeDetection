"""S17 E: the types of a robot profile, old files, the console words."""
import dataclasses
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from robot import mapping_transfer
from robot.aux_outputs import AuxOutputStore, parse_output
from robot.robot_profiles import ProfileStore, RobotProfile, resolve
from tests import WatchdogTestCase
from tools import robot_aux, robot_profile

OLD_PROGRAM = '199c703'            # what `git revert` of S17 brings back
CAMERAS = [dict(name='front', url='rtsp://localhost/a', role='main')]
KEPT = dict(sysid=4, notes='note', cameras=CAMERAS, control={'speed': 2}, macros=[dict(name='a', steps=[])],
            extra_paused=True, detector_camera='front')


def entry(transport, host, port, **more):
    return dict(KEPT, transport=transport, host=host, port=port, **more)


class Folder(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.folder) / 'robot_profiles.json'
        self.store = ProfileStore(self.folder)

    def write(self, version=2, **profiles):
        self.path.write_text(json.dumps(dict(version=version, profiles=profiles)), encoding='utf-8')
        return self.path.read_bytes()

    def command(self, *args, code=0, answer='так'):
        lines = []
        result = robot_profile.main(['--mapping-dir', self.folder, *args], say=lines.append, ask=lambda _q: answer)
        self.assertEqual(result, code, '\n'.join(lines))
        return '\n'.join(lines)

    def shape(self, name):
        """(type, host, port, our port, the method known) as the link gets them."""
        profile = self.store.get(name)
        s = profile.settings()
        return profile.type, s.host, s.port, s.local_port, profile.method


class OldFileTest(Folder):
    def test_every_old_form_gets_its_type(self):
        before = self.write(
            same=entry('udp', 'base', 14550, local_port=14550, bind_host='0.0.0.0'),
            other=entry('udp', 'base', 15002, local_port=15001, bind_host='0.0.0.0'),
            nobody=entry('udp', '', 0, local_port=14560, bind_host='0.0.0.0'),
            dial=entry('tcp_client', 'base', 5760),
            com=entry('serial', 'COM7', 57600),
            here=entry('udp', '127.0.0.1', 14550, local_port=14550, bind_host='0.0.0.0'),
            sim=entry('udp_client', '127.0.0.1', 14560))
        self.assertEqual(self.shape('same'), ('auto', 'base', 14550, 14550, 'udp_client'))
        self.assertEqual(self.shape('other'), ('udp_client', 'base', 15002, 15001, ''))
        self.assertEqual(self.shape('nobody'), ('udp_listen', '', 14560, 14560, ''))
        self.assertEqual(self.shape('dial')[:3], ('tcp_client', 'base', 5760))
        self.assertEqual(self.shape('com')[:3], ('serial', 'COM7', 57600))
        self.assertEqual(self.shape('here'), ('auto', '127.0.0.1', 14550, 0, 'udp_client'))
        self.assertEqual(self.shape('sim')[1:4], ('127.0.0.1', 14560, 0))
        self.assertEqual(self.store.warning, None)
        self.assertEqual(self.path.read_bytes(), before)                       # reading changes nothing

    def test_only_a_profile_with_two_ports_names_the_port_of_this_pc(self):
        self.write(same=entry('udp', 'base', 14550, local_port=14550), other=entry('udp', 'base', 15002, local_port=15001),
                   here=entry('udp', '127.0.0.1', 14550, local_port=14550), nobody=entry('udp', '', 0, local_port=14560))
        self.assertEqual({n: self.store.get(n).old_local_port for n in self.store.names()},
                         dict(same=0, other=15001, here=0, nobody=0))

    def test_version_one(self):
        self.write(1, client=entry('udp_client', 'base', 16001), equal=entry('udp_client', 'base', 14550),
                   listen=entry('udp_listen', '0.0.0.0', 16002))
        self.assertEqual(self.shape('client'), ('udp_client', 'base', 16001, 14550, ''))
        self.assertEqual(self.shape('equal'), ('auto', 'base', 14550, 14550, 'udp_client'))
        self.assertEqual(self.shape('listen'), ('udp_listen', '', 16002, 16002, ''))

    def test_everything_else_is_kept(self):
        self.write(a=entry('udp', 'base', 14550, local_port=14550), b=entry('udp', '', 0, local_port=14550),
                   c=entry('tcp_client', 'base', 5760))
        self.store.add(RobotProfile('new', 'auto', 'base', 5761))              # the first write turns the whole file
        for name in 'abc':
            p = self.store.get(name)
            self.assertEqual((p.notes, p.cameras[0].name, dict(p.control), p.macros[0]['name'], p.extra_paused,
                              p.detector_camera), ('note', 'front', {'speed': 2}, 'a', True, 'front'))

    def test_the_old_number_is_only_expected(self):
        self.write(a=entry('udp', 'base', 14550, local_port=14550))
        s = resolve(['a'], self.store).settings
        self.assertEqual((s.target_sysid, s.expected_sysid), (0, 4))
        self.assertEqual(resolve(['a'], self.store, target_sysid=7).settings.target_sysid, 7)      # typed: --sysid

    def test_the_method_of_an_old_profile_is_tried_first(self):
        self.write(a=entry('udp', 'base', 14550, local_port=14550))
        self.assertEqual(resolve(['a'], self.store).settings.first_method, 'udp_client')
        self.store.known.update(self.store.get('a').ident, uid='1' * 16, sysid=4, mav_type=10, method='tcp_client')
        self.assertEqual(resolve(['a'], self.store).settings.first_method, 'tcp_client')

    def test_an_old_name_that_is_a_type_now(self):
        self.write(auto=entry('tcp_client', 'base', 5760), tcp_listen=entry('tcp_client', 'base', 5761))
        self.assertEqual(self.store.names(), ['auto', 'tcp_listen'])
        self.assertEqual(resolve(['auto'], self.store).settings.port, 5760)
        self.assertEqual(resolve(['tcp_listen'], self.store).settings.port, 5761)
        p = self.store.get('auto')
        self.store.add(dataclasses.replace(p, notes='x'), previous=p)
        self.store.rename('auto', 'robot1')
        self.store.remove('tcp_listen')
        self.assertEqual(self.store.names(), ['robot1'])
        with self.assertRaisesRegex(ValueError, 'назвою транспорту'):
            self.store.add(RobotProfile('auto', 'tcp_client', 'base', 5760))

    def test_one_copy_before_the_first_write(self):
        before = self.write(a=entry('udp', 'base', 14550, local_port=14550))
        copy = Path(str(self.path) + '.before-s17')
        self.store.names()
        self.assertFalse(copy.exists())
        self.store.rename('a', 'b')
        self.assertEqual(copy.read_bytes(), before)
        self.store.rename('b', 'c')
        self.write(z=entry('tcp_client', 'base', 1))                           # the old program wrote in between
        self.store.rename('z', 'y')
        self.assertEqual(copy.read_bytes(), before)

    def test_no_copy_of_a_new_file(self):
        self.store.add(RobotProfile('a', 'auto', 'base', 5760))
        self.store.rename('a', 'b')
        self.assertEqual(os.listdir(self.folder), ['robot_profiles.json'])


class NewTypesTest(Folder):
    def test_types_survive_the_file(self):
        for number, kind in enumerate(('auto', 'udp_client', 'udp_listen', 'tcp_client', 'tcp_listen')):
            self.store.add(RobotProfile(kind[:3] + str(number), kind, 'base', 5760))
        self.store.add(RobotProfile('empty_udp', 'udp_listen', '', 5762))
        self.store.add(RobotProfile('empty_tcp', 'tcp_listen', '', 5763))
        self.store.add(RobotProfile('here', 'auto', '127.0.0.1', 5760, method='tcp_client'))
        again = ProfileStore(self.folder)
        for name, profile in self.store.all().items():
            self.assertEqual(again.get(name), profile)
        self.assertEqual(self.shape('aut0')[:4], ('auto', 'base', 5760, 5760))
        self.assertEqual(self.shape('udp1')[:4], ('udp_client', 'base', 5760, 5760))
        self.assertEqual(self.shape('udp2')[:4], ('udp_listen', 'base', 5760, 5760))
        self.assertEqual(self.shape('tcp4')[:4], ('tcp_listen', 'base', 5760, 5760))
        self.assertEqual(self.shape('empty_udp')[:4], ('udp_listen', '', 5762, 5762))
        self.assertEqual(self.shape('empty_tcp')[:4], ('tcp_listen', '', 5763, 5763))
        self.assertEqual(self.shape('here'), ('auto', '127.0.0.1', 5760, 0, 'tcp_client'))

    def test_the_old_port_of_this_pc_stays_until_type_or_port_change(self):
        self.write(a=entry('udp', 'base', 15002, local_port=15001))
        p = self.store.get('a')
        self.store.add(dataclasses.replace(p, notes='edited'), previous=p)
        self.assertEqual(self.shape('a')[:4], ('udp_client', 'base', 15002, 15001))
        self.assertEqual(self.store.get('a').with_connection('udp_client', 'other', 15002).settings().local_port, 15001)
        self.assertEqual(self.store.get('a').with_connection('udp_client', 'base', 15003).settings().local_port, 15003)
        self.assertEqual(self.store.get('a').with_connection('auto', 'base', 15002).settings().local_port, 15002)

    def test_another_connection_keeps_everything_but_the_connection(self):
        self.write(a=entry('udp', 'base', 14550, local_port=14550))
        p = self.store.get('a')
        q = p.with_connection('tcp_client', 'other', 5760)
        self.assertEqual((q.type, q.host, q.port, q.method, q.sysid), ('tcp_client', 'other', 5760, '', 0))
        self.assertEqual((q.cameras, q.control, q.macros, q.notes), (p.cameras, p.control, p.macros, p.notes))
        self.assertEqual(p.with_connection('auto', 'base', 14550), p)

    def test_twins_are_named(self):
        self.store.add(RobotProfile('one', 'auto', 'Base', 5760))
        self.store.add(RobotProfile('two', 'tcp_client', 'base', 5760))
        self.assertEqual(self.store.same_connection('auto', 'base', 5760), ['one'])
        self.assertEqual(self.store.same_connection('auto', 'base', 5760, but='one'), [])
        self.assertEqual(self.store.same_connection('auto', 'base', 5761), [])

    def test_a_typed_connection_is_shown_by_the_name_of_an_auto_profile(self):
        self.store.add(RobotProfile('one', 'auto', 'base', 5760))
        for words in (['tcp_client', 'base', '5760'], ['udp_client', 'base', '5760'], ['tcp_listen', 'base', '5760']):
            self.assertEqual(resolve(words, self.store).name, 'one', words)
        self.assertIsNone(resolve(['tcp_client', 'base', '5761'], self.store).name)

    def test_old_file_names_stay_readable_for_another_store(self):
        """Two processes: the id of an old profile does not depend on who reads it."""
        self.write(a=entry('udp', 'base', 14550, local_port=14550))
        ident = self.store.get('a').ident
        self.assertEqual(ProfileStore(self.folder).get('a').ident, ident)
        self.store.rename('a', 'b')
        self.assertEqual(self.store.get('b').ident, ident)

    def test_copy_mapping_from_a_profile_of_a_new_type(self):
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        self.store.add(RobotProfile('one', 'auto', 'base', 5760, sysid=3))
        self.store.add(RobotProfile('two', 'tcp_listen', 'base', 5761))
        mapping = RcMapping('direct', (ChannelMap(1, 'steering'), ChannelMap(3, 'throttle')))
        RcMappingStore(self.folder).save('sysid3-base:5760', mapping)
        RcMappingStore(self.folder).save('sysid1-base:5761', mapping)
        self.assertEqual(mapping_transfer.find_source('one', self.folder).key, 'sysid3-base:5760')
        self.assertEqual(mapping_transfer.find_source('two', self.folder).key, 'sysid1-base:5761')


class FunctionsTest(Folder):
    def test_copying_functions_keeps_to_the_robot_of_the_profile(self):
        """Two robots were behind one address once; the profile knows which one is ours."""
        store = AuxOutputStore(self.folder)
        for sysid, name in ((1, 'лампа'), (2, 'гудок')):
            store.save('sysid{}-100.64.0.10:14550'.format(sysid), parse_output(name, ['relay', '1']))
        ProfileStore(self.folder).add(RobotProfile('robot1', 'auto', '100.64.0.10', 14550, sysid=1))
        _label, outputs = robot_aux._source('robot1', self.folder)
        self.assertEqual(list(outputs), ['лампа'])


class ConsoleTest(Folder):
    def test_add_with_every_type(self):
        for words, shape in (
                ('auto base 5760', ('auto', 'base', 5760, 5760)),
                ('base 5760', ('auto', 'base', 5760, 5760)),
                ('base:5760', ('auto', 'base', 5760, 5760)),
                ('udp_client base 5760', ('udp_client', 'base', 5760, 5760)),
                ('udp_listen base 5760', ('udp_listen', 'base', 5760, 5760)),
                ('tcp_client base 5760', ('tcp_client', 'base', 5760)),
                ('tcp_listen base 5760', ('tcp_listen', 'base', 5760, 5760)),
                ('udp 15001', ('udp_listen', '', 15001, 15001)),
                ('udp 15001 base 15002', ('udp_client', 'base', 15002, 15001)),
                ('udpin:15001', ('udp_listen', '', 15001, 15001)),
                ('udpout:base:15001', ('udp_client', 'base', 15001, 15001)),
                ('tcp:base:5760', ('tcp_client', 'base', 5760)),
                ('serial COM7 57600', ('serial', 'COM7', 57600))):
            with self.subTest(words=words):
                self.command('add', 'r1', *words.split(), '--force', '--sysid', '3')
                self.assertEqual(self.shape('r1')[:len(shape)], shape)
                self.assertEqual(self.store.get('r1').sysid, 3)

    def test_list_and_show_hide_the_address(self):
        self.command('add', 'r1', 'auto', 'station.secret.net', '15760')
        for words in (['list'], ['show', 'r1']):
            text = self.command(*words)
            self.assertIn('auto', text)
            self.assertNotIn('secret', text)
            self.assertNotIn('15760', text)

    def test_the_window_hands_over_what_its_check_found(self):
        env = dict(FRAMEGUARD_TOOL_SECRET_1='auto base 5760',
                   FRAMEGUARD_PROFILE_DETAILS=json.dumps(dict(notes='n', cameras=CAMERAS, method='tcp_client')))
        from unittest import mock
        with mock.patch.dict(os.environ, env):
            self.command('add', 'r1', 'env:FRAMEGUARD_TOOL_SECRET_1')
        self.assertEqual(self.shape('r1'), ('auto', 'base', 5760, 5760, 'tcp_client'))
        self.assertEqual(self.store.get('r1').notes, 'n')

    def test_export_and_import(self):
        self.write(old=entry('udp', 'base', 15002, local_port=15001))
        for number, kind in enumerate(('auto', 'udp_client', 'udp_listen', 'tcp_client', 'tcp_listen')):
            self.store.add(RobotProfile('r{}'.format(number), kind, 'secret{}'.format(number), 5760, method='tcp_client' if not number else ''))
        self.store.add(RobotProfile('empty', 'tcp_listen', '', 5763))
        saved = self.store.all()
        full, bare = str(Path(self.folder) / 'full.json'), str(Path(self.folder) / 'bare.json')
        self.command('export', full, '--with-addresses')
        self.command('export', bare)
        self.assertNotIn('"id"', Path(full).read_text(encoding='utf-8'))
        text = Path(bare).read_text(encoding='utf-8')
        for secret in ('secret', 'base', '5760', '5763', '15001', '15002', '"id"'):
            self.assertNotIn(secret, text)
        self.path.unlink()
        self.command('import', full)
        self.assertEqual(self.store.all(), saved)
        self.path.unlink()
        said = self.command('import', bare, code=1)
        self.assertIn('robot_profile add r0 auto <адреса> <порт>', said)
        self.assertIn('robot_profile add r4 tcp_listen <адреса> <порт>', said)


class OldProgramTest(Folder):
    """`git revert` of S17 brings back the program of 199c703: it must read what the new one wrote."""

    def old(self, words):
        """Run code in the old program; its answer as JSON."""
        try:
            tree = subprocess.run(['git', 'archive', OLD_PROGRAM, 'robot', 'mkl_compat.py', 'rtsp_secrets.py'], check=True, timeout=30,
                                  capture_output=True, cwd=Path(__file__).parent.parent).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest('the old program is not in this copy of the repository: {}'.format(exc))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        with tarfile.open(fileobj=io.BytesIO(tree)) as archive:
            archive.extractall(folder, filter='data')
        done = subprocess.run([sys.executable, '-c', words, self.folder], cwd=folder, capture_output=True, timeout=60,
                              env=dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONPATH=''))
        self.assertEqual(done.returncode, 0, done.stderr.decode('utf-8', 'replace'))
        return json.loads(done.stdout.decode('utf-8'))

    def test_profiles_come_back_usable(self):
        self.write(sim=entry('udp_client', '127.0.0.1', 14560), old_two=entry('udp', 'base', 15002, local_port=15001),
                   old_equal=entry('udp', 'base', 14550, local_port=14550), old_nobody=entry('udp', '', 0, local_port=14552),
                   old_com=entry('serial', 'COM7', 57600))
        cameras = self.store.get('old_two').cameras
        for name, kind, host, method in (
                ('auto_new', 'auto', 'base', ''), ('auto_tcp', 'auto', 'base', 'tcp_client'), ('udp_c', 'udp_client', 'base', ''),
                ('udp_l', 'udp_listen', 'base', ''), ('tcp_c', 'tcp_client', 'base', ''), ('tcp_l', 'tcp_listen', 'base', ''),
                ('udp_e', 'udp_listen', '', ''), ('tcp_e', 'tcp_listen', '', ''), ('local', 'auto', '127.0.0.1', '')):
            self.store.add(RobotProfile(name, kind, host, 5760, notes='note', cameras=cameras, method=method))
        learned = self.store.add(RobotProfile('auto_known', 'auto', 'base', 5761, notes='note', cameras=cameras))
        self.store.known.update(learned.ident, uid='1' * 16, sysid=1, mav_type=10, method='tcp_client')
        p = self.store.get('sim')
        self.store.add(dataclasses.replace(p, notes='note'), previous=p)              # any write of the window
        rows = self.old(
            'import json, sys, mkl_compat\n'
            'from robot.robot_profiles import ProfileStore\n'
            'store = ProfileStore(sys.argv[1])\n'
            'rows = {}\n'
            'for n, p in store.all().items():\n'
            '    s = p.settings()\n'
            '    rows[n] = [s.transport, s.host, s.port, s.local_port, p.notes, [c.name for c in p.cameras]]\n'
            'print(json.dumps([store.warning, rows]))\n')
        warning, rows = rows
        self.assertIsNone(warning)
        self.assertEqual({n: r[4:] for n, r in rows.items()}, {n: ['note', ['front']] for n in self.store.names()})
        udp = {n: tuple(r[:4]) for n, r in rows.items() if r[0] == 'udp'}
        self.assertEqual(udp, dict(
            auto_new=('udp', 'base', 5760, 5760), udp_c=('udp', 'base', 5760, 5760), udp_l=('udp', 'base', 5760, 5760),
            udp_e=('udp', '', 0, 5760), tcp_e=('udp', '', 0, 5760), local=('udp', '127.0.0.1', 5760, 14550),
            old_two=('udp', 'base', 15002, 15001), old_equal=('udp', 'base', 14550, 14550), old_nobody=('udp', '', 0, 14552)))
        self.assertEqual(rows['sim'][:3], ['udp_client', '127.0.0.1', 14560])
        self.assertEqual({n: tuple(r[:3]) for n, r in rows.items() if r[0] in ('tcp_client', 'serial')}, dict(
            tcp_c=('tcp_client', 'base', 5760), tcp_l=('tcp_client', 'base', 5760), auto_tcp=('tcp_client', 'base', 5760),
            auto_known=('tcp_client', 'base', 5761), old_com=('serial', 'COM7', 57600)))
