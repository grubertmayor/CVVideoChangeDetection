"""S17 G: a journal file alone shows why a connection worked or not, and holds no address."""
import glob
import os
import tempfile
import time
from unittest import mock

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from robot import firewall
from robot.journal import Journal
from robot.settings import JournalSettings
from tools.sim.robot_net import Drive, Net


class JournalCase(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.net = self.enterContext(Net(seed=5))
        self.folder = self.enterContext(tempfile.TemporaryDirectory())

    def open(self, kind, typed, **values):
        self.settings = self.net.settings(kind, typed, **values)
        drive = Drive(self.settings)
        journal = Journal(drive.link, settings=JournalSettings(journal_file=os.path.join(self.folder, 'run.jsonl')))
        self.addCleanup(journal.close)
        self.addCleanup(drive.close)
        drive.start()
        return drive, journal

    def texts(self, journal):
        return [entry.text for entry in journal.entries()]

    def file(self, journal):
        journal.close()
        path, = glob.glob(os.path.join(self.folder, '*.jsonl'))
        with open(path, encoding='utf-8') as handle:
            return handle.read()


class ConnectedTest(JournalCase):
    def test_type_method_and_who_else_is_heard(self):
        self.net.others(4)
        robot = self.net.robot('udp_wait')
        drive, journal = self.open('auto', robot.typed)
        self.assertIsNotNone(drive.wait_connected(5), drive.hints)
        self.assertTrue(wait_for(lambda: any('чути ще' in t for t in self.texts(journal)), 4))
        self.assertIn('Відповідає введена адреса (Auto → UDP client)', self.texts(journal))
        self.assertIn('На цьому порту чути ще 4 роботи: програма їм нічого не надсилає', self.texts(journal))
        text = self.file(journal)
        self.assertIn('Відповідає введена адреса', text)
        self.assertNotIn(robot.typed[0], text)

    def test_an_explicit_type_is_named_once(self):
        robot = self.net.robot('udp_wait')
        drive, journal = self.open('udp', robot.typed)
        self.assertIsNotNone(drive.wait_connected(5), drive.hints)
        self.assertTrue(wait_for(lambda: 'Відповідає введена адреса (UDP client)' in self.texts(journal), 2), self.texts(journal))


class CausesTest(JournalCase):
    def setUp(self):
        super().setUp()

        def look(*_args):
            time.sleep(1.5)
            return 'blocked'
        for item in (mock.patch.object(firewall, 'look', look), mock.patch.object(firewall, 'matters', lambda _host: True),
                     mock.patch('robot.search.NOT_FOUND_S', 0.6), mock.patch('robot.link.NOT_FOUND_S', 0.6)):
            self.enterContext(item)

    def test_a_cause_that_is_found_later_is_written_too_and_once(self):
        for kind, first in (('auto', 'Робота не знайдено.'), ('udp', 'Робот мовчить')):
            with self.subTest(kind):
                _drive, journal = self.open(kind, (self.net.address(), self.net.port), no_heartbeat_hint_s=0.6)
                self.assertTrue(wait_for(lambda: any(first in t for t in self.texts(journal)), 4))
                self.assertFalse([t for t in self.texts(journal) if 'Брандмауер' in t])
                self.assertTrue(wait_for(lambda: any('Брандмауер' in t for t in self.texts(journal)), 4), self.texts(journal))
                time.sleep(2.5)
                _drive.close()
                told = [t for t in self.texts(journal) if first in t]
                self.assertEqual(sum('Брандмауер' in t for t in told), 1, told)
                self.assertLessEqual(len(told), 3, told)               # a refused TCP connection is known 2 s later on Windows
                text = self.file(journal)
                self.assertIn('Брандмауер', text)
                self.assertNotIn(self.settings.host, text)
                os.remove(glob.glob(os.path.join(self.folder, '*.jsonl'))[0])
