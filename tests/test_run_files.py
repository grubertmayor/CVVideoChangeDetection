"""S6.10.9: a journal and a record file per run: {date}_{time}_{robot}, never appended to, _2 when taken."""
import datetime
import glob
import os
import shutil
import tempfile

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

START = datetime.datetime(2026, 12, 13, 21, 5, 33)


class NamesTest(WatchdogTestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_unique_path(self):
        from robot.run_files import unique_path
        path = os.path.join(self.folder, 'a.jsonl')
        self.assertEqual(unique_path(path), path)
        open(path, 'w').close()
        self.assertEqual(unique_path(path), os.path.join(self.folder, 'a_2.jsonl'))
        open(os.path.join(self.folder, 'a_2.jsonl'), 'w').close()
        self.assertEqual(unique_path(path), os.path.join(self.folder, 'a_3.jsonl'))

    def test_record_path_rules(self):
        from robot.run_files import DEFAULT_DIR, record_path, robot_label
        self.assertEqual(record_path('', 'robot1', START),
                         os.path.join(DEFAULT_DIR, '2026-12-13_21-05-33_robot1.csv'))
        self.assertEqual(record_path(self.folder, 'sysid1', START),
                         os.path.join(self.folder, '2026-12-13_21-05-33_sysid1.csv'))
        explicit = os.path.join(self.folder, 'ride.csv')
        open(explicit, 'w').close()
        self.assertEqual(record_path(explicit, 'robot1', START), explicit)            # an explicit file: as is
        self.assertEqual(record_path('new_dir/', 'robot1', START),
                         os.path.join('new_dir/', '2026-12-13_21-05-33_robot1.csv'))
        self.assertEqual((robot_label('robot1', 1), robot_label(None, 3), robot_label()), ('robot1', 'sysid3', 'robot'))
        self.assertEqual(robot_label('a b/c'), 'a_b_c')

    def test_open_new_is_exclusive(self):
        from robot.run_files import open_new
        path = os.path.join(self.folder, 'sub', 'r.csv')
        files = [open_new(path, encoding='utf-8') for _ in range(3)]       # three programs, the same second
        self.addCleanup(lambda: [f.close() for f, _ in files])
        self.assertEqual([os.path.basename(p) for _, p in files], ['r.csv', 'r_2.csv', 'r_3.csv'])

    def test_journal_per_run_never_appended(self):
        from robot.journal import INFO, Journal
        from robot.link import MavLink
        from robot.settings import DEFAULT_JOURNAL_FILE, JournalSettings, LinkSettings
        self.assertEqual(DEFAULT_JOURNAL_FILE, 'logs/robot/{date}_{time}_{robot}.jsonl')
        template = os.path.join(self.folder, '{date}_{time}_{robot}.jsonl')
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=14550))
        paths = []
        for run in range(3):
            journal = Journal(link, settings=JournalSettings(journal_file=template), robot_name='robot1',
                              clock=lambda: START)
            journal.add(INFO, 'test', 'run {}'.format(run))
            paths.append(journal.file_path)
            journal.close()
        self.assertEqual([os.path.basename(p) for p in paths],
                         ['2026-12-13_21-05-33_robot1.jsonl', '2026-12-13_21-05-33_robot1_2.jsonl',
                          '2026-12-13_21-05-33_robot1_3.jsonl'])
        for run, path in enumerate(paths):
            with open(path, encoding='utf-8') as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 1, path)                              # its own run only
            self.assertIn('run {}'.format(run), lines[0])
        explicit = os.path.join(self.folder, 'my.jsonl')
        for run in range(2):
            journal = Journal(link, settings=JournalSettings(journal_file=explicit), clock=lambda: START)
            journal.add(INFO, 'test', 'x')
            journal.close()
        self.assertTrue(os.path.exists(os.path.join(self.folder, 'my_2.jsonl')))   # also an explicit name

    def test_old_templates_still_load(self):
        from robot.settings import JournalSettings
        JournalSettings(journal_file='logs/{date}_{robot}.jsonl').validate()       # saved before S6.10.9
        with self.assertRaises(ValueError):
            JournalSettings(journal_file='logs/{when}.jsonl').validate()


class TeleopRunFilesTest(WatchdogTestCase):
    def test_raw_connection_names_and_record_dir(self):
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        rig = ToolRig(self)
        out = os.path.join(rig.folder, 'runs')
        template = os.path.join(out, '{date}_{time}_{robot}.jsonl')
        for _ in range(2):
            keys = ScriptedKeys([])
            thread, result = rig.run(keys, '--no-tailscale', '--journal', template, '--record', out + os.sep,
                                     '--seconds', '3')
            thread.join(30)
            self.assertFalse(thread.is_alive())
        journals = sorted(os.path.basename(p) for p in glob.glob(os.path.join(out, '*.jsonl')))
        records = sorted(os.path.basename(p) for p in glob.glob(os.path.join(out, '*.csv')))
        self.assertEqual(len(journals), 2, journals)
        self.assertEqual(len(records), 2, records)
        for name in journals + records:
            self.assertRegex(name, r'^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d_sysid1(_\d+)?\.(jsonl|csv)$')
        self.assertIn('запис: ', rig.text())
        for name in records:                                       # the rows from the very start are kept
            with open(os.path.join(out, name), encoding='utf-8') as f:
                rows = f.read().splitlines()
            self.assertGreater(len(rows), 40, name)                # 3 s at 20 Hz (with the wait for the robot)
            self.assertLess(float(rows[1].split(',')[0]), 0.5, rows[1])

    def test_explicit_record_starts_at_once(self):
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        rig = ToolRig(self)
        path = os.path.join(rig.folder, 'ride.csv')
        thread, result = rig.run(ScriptedKeys([]), '--no-tailscale', '--record', path, '--seconds', '2')
        thread.join(30)
        with open(path, encoding='utf-8') as f:
            rows = f.read().splitlines()
        self.assertLess(float(rows[1].split(',')[0]), 0.5, rows[1])
