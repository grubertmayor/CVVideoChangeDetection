"""S10 U8: the Журнал tab: level / source filters, search, «лише мої дії», repeats grouped; the runs list (journal +
CSV + video of one run), open / CSV / export, «Звіт поїздки» in a dialog (tools.ride_report in its own process)."""
import datetime
import os
import shutil
import tempfile
import time
import unittest

from tests import WatchdogTestCase
from tests.test_ride_report_c4 import ride

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.journal_model import ERROR, INFO, SOURCE_KEYBOARD, WARNING, UiJournal  # noqa: E402
from ui.journal_tab import JournalTab, RunsView, group_runs, visible_lines  # noqa: E402


def journal_with_lines():
    journal = UiJournal(clock=lambda: datetime.datetime(2026, 12, 19, 10, 0, 0))
    journal.add(INFO, 'відео', 'камера front: підключено')
    for n in (1, 2, 3):
        journal.add(WARNING, 'робот', "зв'язок нестабільний, перемикань {}".format(n))
    journal.operator(SOURCE_KEYBOARD, 'Пробіл → СТОП')
    journal.add(ERROR, 'камера rear', 'потік не відкрито')
    return journal


class FilterTests(WatchdogTestCase):
    def test_levels_sources_search_mine_and_grouped_repeats(self):
        entries = journal_with_lines().entries()
        all_lines = visible_lines(entries)
        self.assertEqual(len(all_lines), 4)                         # 3 flaps are one line
        self.assertIn("перемикань 3  (×3)", all_lines[1])
        self.assertEqual(len(visible_lines(entries, group=False)), 6)
        self.assertEqual([line.split('] ')[1].split(':')[0] for line in visible_lines(entries, level=(ERROR,))],
                         ['камера rear'])
        self.assertEqual(len(visible_lines(entries, level=(WARNING, ERROR))), 2)
        self.assertEqual(len(visible_lines(entries, source='відео')), 1)
        self.assertEqual(len(visible_lines(entries, search='СТОП')), 1)
        self.assertEqual(len(visible_lines(entries, search='стоп')), 1)            # case does not matter
        mine = visible_lines(entries, mine=True)
        self.assertEqual(len(mine), 1)
        self.assertIn('Клавіатура: Пробіл → СТОП', mine[0])

    def test_only_standalone_numbers_make_repeats(self):
        journal = UiJournal(clock=lambda: datetime.datetime(2026, 12, 19, 10, 0, 0))
        journal.add(WARNING, 'відео', 'камера cam1: з’єднання втрачено')
        journal.add(WARNING, 'відео', 'камера cam2: з’єднання втрачено')        # another camera: its own line
        journal.add(WARNING, 'відео', 'затримка 120 мс, спроба 3')
        journal.add(WARNING, 'відео', 'затримка 95.5 мс, спроба 4')             # a measurement: a repeat
        journal.add(INFO, 'робот', 'кнопка B3 → лампа')
        journal.add(INFO, 'робот', 'кнопка B4 → лампа')
        lines = visible_lines(journal.entries())
        self.assertEqual(len(lines), 5, lines)
        self.assertIn('cam1', lines[0])
        self.assertIn('cam2', lines[1])
        self.assertIn('95.5 мс, спроба 4  (×2)', lines[2])


class RunsTests(WatchdogTestCase):
    def test_journal_csv_and_video_of_one_run_are_grouped(self):
        files = ['2026-12-19_10-00-00_rob.jsonl', '2026-12-19_10-00-05_rob.csv', '2026-12-19_10-00-00_rob.mkv',
                 '2026-12-19_11-00-00_rob.jsonl', '2026-12-19_11-30-00_rob.csv',
                 '2026-12-19_10-30-00_other.mkv', 'notes.txt', '2026-12-19_12-00-00_rob-2.csv']
        runs = group_runs(files)
        by_start = {(r['start'].strftime('%H:%M:%S'), r['robot']): r for r in runs}
        first = by_start[('10:00:00', 'rob')]
        self.assertEqual((first['journal'], first['csv'], first['video']),
                         ('2026-12-19_10-00-00_rob.jsonl', '2026-12-19_10-00-05_rob.csv',
                          '2026-12-19_10-00-00_rob.mkv'))
        self.assertEqual(by_start[('11:00:00', 'rob')]['csv'], '2026-12-19_11-30-00_rob.csv')
        self.assertEqual(by_start[('10:30:00', 'other')]['journal'], None)        # a video without a robot run
        self.assertEqual(by_start[('12:00:00', 'rob')]['csv'], '2026-12-19_12-00-00_rob-2.csv')
        self.assertEqual(runs[0]['start'].hour, 12)                                # newest first

    def test_a_file_never_goes_to_an_older_ride(self):
        files = ['2026-12-19_10-00-00_rob.jsonl',                                  # J1: no CSV of its own
                 '2026-12-19_11-00-00_rob.jsonl', '2026-12-19_11-01-00_rob.csv',   # J2 with C1
                 '2026-12-19_11-30-00_rob.csv',                                   # a second record during J2
                 '2026-12-19_11-00-00_rob.mkv', '2026-12-19_11-00-00_rob-2.mkv']  # two recordings of J2
        by_start = {r['start'].strftime('%H:%M:%S'): r for r in group_runs(files)}
        self.assertIsNone(by_start['10:00:00']['csv'])                            # not C2
        self.assertEqual(by_start['11:30:00']['csv'], '2026-12-19_11-30-00_rob.csv')
        self.assertIsNone(by_start['11:30:00']['journal'])
        j2 = by_start['11:00:00']
        self.assertEqual((j2['csv'], j2['video'], j2['more']),
                         ('2026-12-19_11-01-00_rob.csv', '2026-12-19_11-00-00_rob.mkv',
                          ['2026-12-19_11-00-00_rob-2.mkv']))


class RunsViewTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp(prefix='runs_')
        self.addCleanup(shutil.rmtree, self.folder, True)
        ride(os.path.join(self.folder, '2026-12-19_10-00-05_rob.csv'))
        with open(os.path.join(self.folder, '2026-12-19_10-00-00_rob.jsonl'), 'w', encoding='utf-8') as f:
            f.write('{"time": "2026-12-19T10:00:01.000", "source": "command", "text": "ARM прийнято"}\n')
        self.opened = []
        self.view = RunsView(self.folder, open_url=self.opened.append)

    def test_open_csv_and_export(self):
        self.assertEqual(self.view.table.rowCount(), 1)
        self.assertEqual(self.view.table.item(0, 1).text(), 'rob')
        self.assertFalse(self.view.buttons['video'].isEnabled())                  # no video in this run
        self.view.buttons['csv'].click()
        self.assertEqual(self.opened, [os.path.join(self.folder, '2026-12-19_10-00-05_rob.csv')])
        target = os.path.join(self.folder, 'export')
        copied = self.view.export_to(self.view.selected(), target)
        self.assertEqual(sorted(os.path.basename(p) for p in copied),
                         ['2026-12-19_10-00-00_rob.jsonl', '2026-12-19_10-00-05_rob.csv'])

    def test_the_ride_report_runs_the_console_tool_in_a_dialog(self):
        dialog = self.view.report()
        self.addCleanup(dialog.done, 0)
        runner = dialog.runner
        deadline = time.monotonic() + 60
        while runner.running and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        text = runner.output.toPlainText()
        self.assertEqual(runner.exit_code, 0, text)
        self.assertIn('ride_report', text)
        self.assertIn('LOST (записано): 1 епізодів', text)

    def test_a_new_report_ends_the_previous_one(self):
        first = self.view.report()
        self.assertTrue(first.runner.running)
        second = self.view.report()
        self.addCleanup(self.view.shutdown)
        self.assertIsNot(first, second)
        self.assertFalse(first.runner.running)                       # stopped, not left to its QProcess destructor
        self.view.shutdown()
        self.assertFalse(second.runner.running)
        self.assertIsNone(self.view.dialog)


class JournalTabTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_tab_filters_live_entries(self):
        journal = journal_with_lines()
        folder = tempfile.mkdtemp(prefix='runs_empty_')
        self.addCleanup(shutil.rmtree, folder, True)
        tab = JournalTab(journal, runs_folder=folder)
        tab.show()
        QApplication.processEvents()
        events = tab.events
        self.assertIn('(×3)', tab.text())
        events.mine.setChecked(True)
        self.assertEqual(tab.text().count('\n'), 0)
        self.assertIn('Пробіл → СТОП', tab.text())
        journal.operator(SOURCE_KEYBOARD, 'R → готовність')
        QApplication.processEvents()
        self.assertIn('R → готовність', tab.text())                             # new entries pass the filter
        events.mine.setChecked(False)
        events.source.setCurrentIndex(events.source.findData('камера rear'))
        self.assertEqual(tab.text().count('\n'), 0)
        self.assertIn('потік не відкрито', tab.text())
        self.assertEqual([tab.tabs.tabText(i) for i in range(tab.tabs.count())], ['Події', 'Поїздки'])
        tab.close()

    def test_new_entries_are_appended_and_a_scrolled_back_view_stays(self):
        journal = UiJournal(clock=lambda: datetime.datetime(2026, 12, 19, 10, 0, 0))
        for n in range(300):
            journal.add(INFO, 'відео', 'рядок {} камери cam{}'.format(n, n))      # no repeats: 300 lines
        folder = tempfile.mkdtemp(prefix='runs_empty_')
        self.addCleanup(shutil.rmtree, folder, True)
        tab = JournalTab(journal, runs_folder=folder)
        tab.resize(600, 300)
        tab.show()
        QApplication.processEvents()
        events = tab.events
        bar = events.view.verticalScrollBar()
        self.assertEqual(bar.value(), bar.maximum())                             # starts at the newest
        bar.setValue(10)                                                         # the operator reads history
        rebuilt = []
        original = events.refresh
        events.refresh = lambda *a: (rebuilt.append(1), original(*a))
        journal.add(WARNING, 'робот', "зв'язок втрачено, спроба 1")
        journal.add(WARNING, 'робот', "зв'язок втрачено, спроба 2")             # a repeat: last line rewritten
        journal.add(INFO, 'відео', 'камера cam9: підключено')
        QApplication.processEvents()
        self.assertEqual(rebuilt, [])                                            # no rebuild per entry
        self.assertEqual(bar.value(), 10)                                        # not pulled to the end
        self.assertEqual(tab.text(), '\n'.join(visible_lines(journal.entries())))   # the same as a rebuild
        self.assertIn("спроба 2  (×2)", tab.text())
        bar.setValue(bar.maximum())
        journal.add(INFO, 'відео', 'камера cam8: підключено')
        QApplication.processEvents()
        self.assertEqual(bar.value(), bar.maximum())                             # at the end: follows
        tab.close()


if __name__ == '__main__':
    unittest.main()
