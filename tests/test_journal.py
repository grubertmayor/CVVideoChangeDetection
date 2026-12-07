"""S2.4: robot.journal, the event journal (STATUSTEXT, link, vehicle, streams, commands)."""
import datetime
import json
import os
import shutil
import tempfile
import time
import unittest

from tests import WatchdogTestCase
from tests.test_robot_link import LinkCase, wait_for
from tests.test_telemetry import FakeLink, mav


def statustext(text, severity=6, text_id=0, seq=0):
    raw = text.encode('utf-8') if isinstance(text, str) else text
    return mav().MAVLink_statustext_message(severity, raw, text_id, seq)


def heartbeat(armed=False, mode=0):
    m = mav()
    base = m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (m.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0)
    return m.MAVLink_heartbeat_message(10, 0, base, mode, 3, 3)


class JournalCase(WatchdogTestCase):
    def journal(self, profile='ArduPilot', clock=datetime.datetime.now, **settings):
        from robot.journal import Journal
        from robot.settings import JournalSettings
        link = FakeLink(profile)
        journal = Journal(link, settings=JournalSettings(**settings), clock=clock)
        self.addCleanup(journal.close)
        return link, journal

    def texts(self, journal, source=None):
        return [e.text for e in journal.entries() if source is None or e.source == source]

    def emit(self, link, event, *args):
        for fn in list(link.listeners.get(event, [])):
            fn(*args)


class StatustextTest(JournalCase):
    def test_severity_levels(self):
        link, journal = self.journal()
        for severity in range(8):
            link.feed(statustext('text {}'.format(severity), severity))
        levels = [e.level for e in journal.entries()]
        self.assertEqual(levels, ['АВАРІЯ', 'АВАРІЯ', 'АВАРІЯ', 'ПОМИЛКА', 'ПОПЕРЕДЖЕННЯ', 'ІНФО', 'ІНФО',
                                  'НАЛАГОДЖЕННЯ'])
        self.assertEqual(journal.entries()[4].source, 'autopilot')

    def test_chunked_statustext_is_reassembled(self):
        link, journal = self.journal()
        text = 'PreArm: ' + 'Ж' * 30 + ' end of a long reason text'      # > 50 bytes, Cyrillic split
        raw = text.encode('utf-8')
        chunks = [raw[i:i + 50] for i in range(0, len(raw), 50)]
        self.assertGreater(len(chunks), 1)
        for seq in reversed(range(len(chunks))):                            # out of order
            link.feed(statustext(chunks[seq], 4, text_id=7, seq=seq))
        self.assertEqual(self.texts(journal), [text])
        self.assertEqual(journal.entries()[0].level, 'ПОПЕРЕДЖЕННЯ')

    def test_chunk_lost_is_flushed_with_a_mark(self):
        link, journal = self.journal()
        link.feed(statustext(b'A' * 50, 4, text_id=3, seq=0), age_s=3.0)      # its last chunk never comes
        link.feed(statustext('next', 6))
        self.assertEqual(self.texts(journal), ['A' * 50 + ' […частину втрачено]', 'next'])

    def test_bad_bytes_and_control_chars(self):
        link, journal = self.journal()
        link.feed(statustext(b'Bad \xff\xfe byte\x07 ok'))
        self.assertEqual(self.texts(journal), ['Bad �� byte ok'])

    def test_only_the_target_system(self):
        link, journal = self.journal()
        link.feed(statustext('from MP'), src=(255, 190))
        link.feed(statustext('from a camera'), src=(1, 100))
        self.assertEqual([(e.source, e.text) for e in journal.entries()], [('компонент 1/100', 'from a camera')])


class VehicleTest(JournalCase):
    def test_arm_and_mode_changes_marked_external(self):
        link, journal = self.journal()
        link.feed(heartbeat(False, 0))
        link.feed(heartbeat(False, 0))
        link.feed(heartbeat(True, 0))
        link.feed(heartbeat(True, 4))
        link.feed(heartbeat(False, 4))
        self.assertEqual(self.texts(journal, 'vehicle'), [
            'Стан: не озброєно, режим MANUAL', 'Озброєно', 'Режим MANUAL → HOLD (змінено автопілотом)',
            'Роззброєно'])

    def test_expected_mode_change_is_not_external(self):
        link, journal = self.journal()
        link.feed(heartbeat(False, 0))
        journal.expect_mode(15)
        link.feed(heartbeat(False, 15))
        link.feed(heartbeat(False, 4))
        self.assertEqual(self.texts(journal, 'vehicle')[1:], [
            'Режим MANUAL → GUIDED', 'Режим GUIDED → HOLD (змінено автопілотом)'])


class CommandTest(JournalCase):
    def test_denied_command_pairs_with_statustext_around_it(self):
        link, journal = self.journal()
        link.feed(statustext('PreArm: Gyros inconsistent', 4), age_s=0.3)   # ArduPilot: before the ACK
        link.feed(statustext('old text', 6), age_s=2.5)
        entry = journal.command('ARM', 'DENIED')
        link.feed(statustext('PreArm: Accels inconsistent', 4))
        self.assertEqual(entry.level, 'ПОМИЛКА')
        self.assertEqual(entry.related, ['PreArm: Gyros inconsistent', 'PreArm: Accels inconsistent'])
        self.assertIn('Команда ARM: DENIED', entry.line())
        self.assertIn('PreArm: Accels inconsistent', entry.line())

    def test_accepted_command_is_not_paired(self):
        link, journal = self.journal()
        link.feed(statustext('Throttle armed', 6), age_s=0.1)
        entry = journal.command('ARM', 'ACCEPTED')
        self.assertEqual((entry.level, entry.related), ('ІНФО', []))


class LinkEventsTest(JournalCase):
    def test_state_hint_and_reconnect_rate_limit(self):
        from robot.link import LinkState
        link, journal = self.journal()
        status = link.status()
        self.emit(link, 'state', LinkState.CONNECTED, LinkState.LOST, status)
        self.emit(link, 'hint', 'tcp_refused', 'TCP: відхилено')
        for attempt in range(1, 11):
            self.emit(link, 'reconnect', attempt, 'WSAECONNREFUSED')
        texts = self.texts(journal, 'link')
        self.assertEqual(texts[:2], ["Зв'язок: CONNECTED → LOST", 'TCP: відхилено'])
        self.assertEqual(sum(1 for t in texts if t.startswith('Повторне підключення')), 3)
        self.assertEqual(journal.entries()[0].level, 'ПОМИЛКА')

    def test_streams_report(self):
        from robot.streams import StreamReport
        link, journal = self.journal()
        callbacks = []

        class Streams:
            def subscribe(self, event, fn):
                callbacks.append(fn)
        from robot.journal import Journal
        journal = Journal(link, streams=Streams())
        self.addCleanup(journal.close)
        report = StreamReport('connected', method='REQUEST_DATA_STREAM', fallback_reason='SET_MESSAGE_INTERVAL '
                              'SYS_STATUS: UNSUPPORTED', requested={'SYS_STATUS': 1.0}, checked=True,
                              problems=['BATTERY_STATUS: requested 1 Hz, none or one arrived in 3 s (DENIED)'])
        callbacks[0](report)
        texts = self.texts(journal, 'streams')
        self.assertIn('REQUEST_DATA_STREAM', texts[0])
        self.assertIn('UNSUPPORTED', texts[0])
        self.assertIn('BATTERY_STATUS', texts[1])


class StorageTest(JournalCase):
    def test_size_limit(self):
        link, journal = self.journal(journal_size=10)
        for i in range(13):
            link.feed(statustext('t{}'.format(i)))
        self.assertEqual(self.texts(journal), ['t{}'.format(i) for i in range(3, 13)])

    def test_file_rotates_by_date(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        day = [datetime.datetime(2026, 12, 7, 23, 59, 59)]
        link, journal = self.journal(clock=lambda: day[0],
                                     journal_file=os.path.join(folder, 'robot', '{date}_{robot}.jsonl'))
        link.feed(statustext('before midnight'))
        day[0] = datetime.datetime(2026, 12, 8, 0, 0, 1)
        link.feed(statustext('after midnight — північ'))
        journal.close()
        files = sorted(os.listdir(os.path.join(folder, 'robot')))
        self.assertEqual(files, ['2026-12-07_ArduPilot-1.jsonl', '2026-12-08_ArduPilot-1.jsonl'])
        with open(os.path.join(folder, 'robot', files[1]), encoding='utf-8') as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([(r['text'], r['level'], r['source']) for r in rows],
                         [('after midnight — північ', 'ІНФО', 'autopilot')])
        self.assertEqual(rows[0]['time'], '2026-12-08T00:00:01.000')

    def test_entries_before_the_vehicle_is_known_go_to_its_file(self):
        from robot.journal import Journal
        from robot.link import LinkState
        from robot.settings import JournalSettings
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        link = FakeLink('ArduPilot')
        target, link.target = link.target, None
        journal = Journal(link, settings=JournalSettings(journal_file=os.path.join(folder, '{robot}.jsonl')))
        self.addCleanup(journal.close)
        self.emit(link, 'state', LinkState.DISCONNECTED, LinkState.CONNECTING, link.status())
        self.assertEqual(os.listdir(folder), [])                  # held until the vehicle is known
        link.target = target
        self.emit(link, 'target', target)
        link.feed(statustext('hello'))
        self.assertEqual(os.listdir(folder), ['ArduPilot-1.jsonl'])
        with open(os.path.join(folder, 'ArduPilot-1.jsonl'), encoding='utf-8') as f:
            texts = [json.loads(line)['text'] for line in f]
        self.assertEqual(texts[0], "Зв'язок: DISCONNECTED → CONNECTING")
        self.assertEqual(texts[-1], 'hello')

    def test_never_found_vehicle_entries_are_written_on_close(self):
        from robot.journal import Journal
        from robot.link import LinkState
        from robot.settings import JournalSettings
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        link = FakeLink('ArduPilot')
        link.target = None
        journal = Journal(link, settings=JournalSettings(journal_file=os.path.join(folder, '{robot}.jsonl')))
        self.emit(link, 'state', LinkState.DISCONNECTED, LinkState.CONNECTING, link.status())
        journal.close()
        self.assertEqual(os.listdir(folder), ['robot.jsonl'])

    def test_file_error_does_not_stop_the_journal(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        blocker = os.path.join(folder, 'file')
        open(blocker, 'w').close()
        link, journal = self.journal(journal_file=os.path.join(blocker, 'x', '{date}.jsonl'))
        with self.assertLogs('robot.link', 'WARNING'):
            link.feed(statustext('still journaled'))
        self.assertEqual(self.texts(journal), ['still journaled'])

    def test_closed_journal_takes_nothing_more(self):
        from robot.journal import Journal
        from robot.streams import StreamReport
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)

        class Streams:
            def __init__(self):
                self.fns = []

            def subscribe(self, event, fn):
                self.fns.append(fn)
                return lambda: self.fns.remove(fn)
        streams = Streams()
        link = FakeLink('ArduPilot')
        journal = Journal(link, streams=streams,
                          settings=__import__('robot.settings', fromlist=['x']).JournalSettings(
                              journal_file=os.path.join(folder, '{date}.jsonl')))
        link.feed(statustext('before close'))
        journal.close()
        self.assertEqual(streams.fns, [])
        self.assertEqual(sum(len(fns) for fns in link.listeners.values()), 0)
        self.assertIsNone(journal._file)

    def test_file_close_error_does_not_break_later_writes(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        day = [datetime.datetime(2026, 12, 7, 12, 0, 0)]
        link, journal = self.journal(clock=lambda: day[0], journal_file=os.path.join(folder, '{date}.jsonl'))
        link.feed(statustext('day 1'))

        class Broken:
            def close(self):
                raise OSError('disk gone')
        journal._file = Broken()
        day[0] = datetime.datetime(2026, 12, 8, 12, 0, 0)
        with self.assertLogs('robot.link', 'WARNING'):
            link.feed(statustext('day 2'))
        link.feed(statustext('day 2 again'))
        self.assertEqual(self.texts(journal), ['day 1', 'day 2', 'day 2 again'])
        with open(os.path.join(folder, '2026-12-08.jsonl'), encoding='utf-8') as f:
            self.assertEqual([json.loads(line)['text'] for line in f], ['day 2', 'day 2 again'])

    def test_settings_and_gitignore(self):
        from robot.settings import DEFAULT_JOURNAL_FILE, JournalSettings
        s = JournalSettings().validate()
        self.assertEqual((s.journal_size, s.journal_file), (1000, ''))
        self.assertEqual(DEFAULT_JOURNAL_FILE, 'logs/robot/{date}_{robot}.jsonl')
        with self.assertRaises(ValueError):
            JournalSettings(journal_size=0).validate()
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, '.gitignore'), encoding='utf-8') as f:
            self.assertIn('logs/', f.read().split())


class JournalRobotTest(LinkCase):
    def test_prearm_reason_pairs_with_the_denied_arm(self):
        from robot.journal import Journal
        from robot.link import LinkState
        from robot.mavlink_v2 import mavlink as m
        robot = self.robot('--prearm-seconds', '30')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        journal = Journal(link)
        self.addCleanup(journal.close)
        self.wait_state(link, LinkState.CONNECTED)
        ack = link.command(m.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        entry = journal.command('ARM', 'DENIED' if ack.result == m.MAV_RESULT_DENIED else str(ack.result))
        self.assertTrue(wait_for(lambda: entry.related, 1.5))
        self.assertTrue(entry.related[0].startswith('PreArm: initialising'), entry.related)
        self.assertIn('Стан: не озброєно, режим MANUAL', [e.text for e in journal.entries()])

    def test_tcp_reconnect_attempts_are_events(self):
        from robot.link import LinkState
        robot = self.robot(listen='tcp:127.0.0.1:0')
        link, _rec = self.open_link('tcp_client', '127.0.0.1', robot.port)
        attempts = []
        link.subscribe('reconnect', lambda attempt, error: attempts.append((attempt, error)))
        self.wait_state(link, LinkState.CONNECTED)
        robot.stop()
        self.assertTrue(wait_for(lambda: len(attempts) >= 2, 9))     # a refused localhost connect takes ~2 s on Windows
        self.assertEqual([a for a, _e in attempts[:2]], [1, 2])
        self.assertTrue(attempts[0][1])


if __name__ == '__main__':
    unittest.main()
