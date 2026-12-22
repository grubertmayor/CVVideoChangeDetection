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
        self.assertEqual(levels, ['АВАРІЯ', 'АВАРІЯ', 'КРИТИЧНО', 'ПОМИЛКА', 'ПОПЕРЕДЖЕННЯ', 'ІНФО', 'ІНФО',
                                  'НАЛАГОДЖЕННЯ'])
        self.assertEqual([e.severity for e in journal.entries()], list(range(8)))
        self.assertEqual(json.loads(journal.entries()[2].to_json())['severity'], 2)
        self.assertEqual(journal.entries()[4].source, 'autopilot')

    def test_arming_refusals_are_errors_with_their_severity_kept(self):
        link, journal = self.journal()
        link.feed(statustext('PreArm: Need Position Estimate', 2))       # ArduPilot: CRITICAL
        link.feed(statustext('Arm: Gyros inconsistent', 6))
        link.feed(statustext('Arming motors', 6))                         # not a refusal
        link.feed(statustext('Throttle armed', 2))
        self.assertEqual([(e.level, e.severity) for e in journal.entries()],
                         [('ПОМИЛКА', 2), ('ПОМИЛКА', 6), ('ІНФО', 6), ('КРИТИЧНО', 2)])

    def test_chunked_statustext_is_reassembled(self):
        link, journal = self.journal()
        text = 'PreArm: ' + 'Ж' * 30 + ' end of a long reason text'      # > 50 bytes, Cyrillic split
        raw = text.encode('utf-8')
        chunks = [raw[i:i + 50] for i in range(0, len(raw), 50)]
        self.assertGreater(len(chunks), 1)
        for seq in reversed(range(len(chunks))):                            # out of order
            link.feed(statustext(chunks[seq], 4, text_id=7, seq=seq))
        self.assertEqual(self.texts(journal), [text])
        self.assertEqual((journal.entries()[0].level, journal.entries()[0].severity), ('ПОМИЛКА', 4))  # arming refusal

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
            'Стан: не озброєно, режим MANUAL', 'Озброєно (змінено не нами)', 'Режим MANUAL → HOLD (змінено не нами)',
            'Роззброєно (змінено не нами)'])

    def test_expected_mode_change_is_not_external(self):
        link, journal = self.journal()
        link.feed(heartbeat(False, 0))
        journal.expect_mode(15)
        link.feed(heartbeat(False, 15))
        link.feed(heartbeat(False, 4))
        self.assertEqual(self.texts(journal, 'vehicle')[1:], [
            'Режим MANUAL → GUIDED (нашою командою)', 'Режим GUIDED → HOLD (змінено не нами)'])

    def test_expected_arming_is_ours(self):
        link, journal = self.journal()
        link.feed(heartbeat(False, 0))
        journal.expect_armed(True)
        link.feed(heartbeat(True, 0))
        link.feed(heartbeat(False, 0))
        self.assertEqual(self.texts(journal, 'vehicle')[1:], ['Озброєно (нашою командою)',
                                                              'Роззброєно (змінено не нами)'])


class OurArmOrderTest(JournalCase):
    """S7 C5: an ARM / DISARM we sent is «нашою командою» whatever comes first, the HEARTBEAT or the ACK, also when
    the command took longer than the window (retries on a weak link) or the next command was sent before the
    HEARTBEAT came (2026-12-15, bucefal2, 12:29:30 / 12:29:35 / 12:35:35)."""
    def setUp(self):
        super().setUp()
        from robot.journal import Journal
        self.now = [0.0]
        self.link = FakeLink('ArduPilot')
        self.j = Journal(self.link, monotonic=lambda: self.now[0])
        self.addCleanup(self.j.close)
        self.at(0.0, heartbeat(False))

    def at(self, t, msg=None):
        self.now[0] = t
        if msg is not None:
            self.link.feed(msg)

    def vehicle(self):
        return self.texts(self.j, 'vehicle')[1:]

    def test_slow_ack_then_heartbeat(self):
        self.j.expect_armed(True, within_s=2.0)             # 12:29:27.964 SF -> ARM
        self.at(1.7)
        self.j.command('ARM', 'ACCEPTED')                    # 12:29:29.629, after retries
        self.at(2.4, heartbeat(True))                        # 12:29:30.336: 2.4 s after the request
        self.assertEqual(self.vehicle(), ['Озброєно (нашою командою)'])

    def test_heartbeat_before_a_slow_ack(self):
        self.j.expect_armed(True, within_s=2.0)
        self.at(3.0, heartbeat(True))                        # the HEARTBEAT first, the command still unanswered
        self.at(3.2)
        self.j.command('ARM', 'ACCEPTED')
        self.assertEqual(self.vehicle(), ['Озброєно (нашою командою)'])

    def test_next_command_before_the_heartbeat(self):
        self.at(0.1, heartbeat(True))
        self.j.expect_armed(False, within_s=2.0)             # 12:29:34.404 SF -> DISARM
        self.at(0.2)
        self.j.command('DISARM', 'ACCEPTED')
        self.at(0.8)
        self.j.expect_armed(True, within_s=2.0)              # 12:29:35.204 SF -> ARM, before the HEARTBEAT
        self.at(0.96, heartbeat(False))                      # 12:29:35.365
        self.at(1.0)
        self.j.command('ARM', 'ACCEPTED')
        self.at(1.9, heartbeat(True))
        self.assertEqual(self.vehicle()[-2:], ['Роззброєно (нашою командою)', 'Озброєно (нашою командою)'])

    def test_in_progress_is_not_a_refusal(self):
        self.j.expect_armed(True, within_s=2.0)
        self.at(0.2)
        self.j.command('ARM', 'IN_PROGRESS')
        self.at(0.5, heartbeat(True))
        self.assertEqual(self.vehicle(), ['Озброєно (нашою командою)'])

    def test_a_refused_command_or_a_late_change_stays_not_ours(self):
        self.j.expect_armed(True, within_s=2.0)
        self.at(0.5)
        self.j.command('ARM', 'DENIED')
        self.at(1.0, heartbeat(True))
        self.at(1.5, heartbeat(False))                       # a failsafe, nothing of ours pending
        self.assertEqual(self.vehicle(), ['Озброєно (змінено не нами)', 'Роззброєно (змінено не нами)'])


class CommandTest(JournalCase):
    def test_denied_command_pairs_with_statustext_around_it(self):
        link, journal = self.journal()
        link.feed(statustext('PreArm: Gyros inconsistent', 4), age_s=0.3)   # ArduPilot: before the ACK
        link.feed(statustext('old text', 6), age_s=2.5)
        entry = journal.command('ARM', 'DENIED')
        link.feed(statustext('PreArm: Accels inconsistent', 4))
        self.assertEqual(entry.level, 'ПОМИЛКА')
        self.assertEqual(entry.related, ['PreArm: Gyros inconsistent', 'PreArm: Accels inconsistent'])
        # S4.6.1: the robot's result in words; a text that came before the ACK is in the entry itself
        self.assertEqual(entry.text, 'ARM відхилено автопілотом (DENIED): PreArm: Gyros inconsistent')
        self.assertIn('PreArm: Accels inconsistent', entry.line())
        self.assertEqual(entry.line().count('PreArm: Gyros inconsistent'), 1)        # not twice

    def test_accepted_command_is_not_paired(self):
        link, journal = self.journal()
        link.feed(statustext('Throttle armed', 6), age_s=0.1)
        entry = journal.command('ARM', 'ACCEPTED')
        self.assertEqual((entry.level, entry.related), ('ІНФО', []))
        self.assertEqual(entry.text, 'ARM прийнято (нашою командою)')

    def test_quoted_reason_is_the_autopilots_newest_refusal(self):
        link, journal = self.journal()
        link.feed(statustext('PreArm: Gyros inconsistent', 4), age_s=0.5)
        link.feed(statustext('Throttle armed', 6), age_s=0.3)           # not a refusal: never the reason
        link.feed(statustext('PreArm: Need Position Estimate', 4), age_s=0.2)
        entry = journal.command('ARM', 'FAILED')
        self.assertEqual(entry.text, 'ARM відхилено автопілотом (FAILED): PreArm: Need Position Estimate')
        link.feed(statustext('PreArm: Need Position Estimate', 4))     # a repeat after the ACK is still shown
        self.assertEqual(entry.line().count('PreArm: Need Position Estimate'), 2)

    def test_result_texts(self):
        link, journal = self.journal()
        self.assertEqual(journal.command('DISARM', 'TIMEOUT').text, 'DISARM: немає відповіді робота (TIMEOUT)')
        self.assertEqual(journal.command('ARM', 'FAILED').text, 'ARM відхилено автопілотом (FAILED)')
        self.assertEqual(journal.command('MODE MANUAL', 'UNSUPPORTED').text, 'MODE MANUAL: UNSUPPORTED')
        self.assertEqual(journal.command('ARM', 'TIMEOUT').level, 'ПОМИЛКА')


class OperatorTest(JournalCase):
    def test_operator_actions_are_info_from_the_operator(self):
        link, journal = self.journal()
        entry = journal.operator('Пульт: SF → ARM (запит)')
        self.assertEqual((entry.level, entry.source, entry.text), ('ІНФО', 'operator', 'Пульт: SF → ARM (запит)'))
        self.assertEqual(self.texts(journal, 'operator'), ['Пульт: SF → ARM (запит)'])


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


class FlapTest(JournalCase):
    """CONNECTED <-> DEGRADED flaps: a state is journaled once it lasted 1 s; short flaps make one episode: a
    line at its start and a summary after 30 s without a flap (S7 C1). LOST and recovery from LOST at once."""
    def setUp(self):
        super().setUp()
        from robot.journal import Journal
        self.now = [0.0]
        self.link = FakeLink('ArduPilot')
        self.journal_ = Journal(self.link, monotonic=lambda: self.now[0])
        self.addCleanup(self.journal_.close)

    def state(self, t, old, new, hb_max=1.0, **fields):
        import dataclasses
        from robot.link import LinkState
        self.now[0] = t
        status = dataclasses.replace(self.link.status(), hb_interval_max_window_s=hb_max, **fields)
        self.emit(self.link, 'state', LinkState[old], LinkState[new], status)

    def tick(self, t):
        self.now[0] = t
        self.link.feed(statustext('tick', 7))

    def links(self):
        return [(round(e.t, 2), e.text) for e in self.journal_.entries() if e.source == 'link']

    def test_short_flaps_are_one_episode_start_and_summary(self):
        # S7 C1: one line when the flapping starts, one summary once 30 s passed without a flap
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        for t, hb in ((1.0, 1.6), (3.0, 2.0), (25.0, 1.7)):
            self.state(t, 'CONNECTED', 'DEGRADED')
            self.state(t + 0.4, 'DEGRADED', 'CONNECTED', hb_max=hb)
        self.tick(55.0)
        self.assertEqual(self.links(), [
            (0.0, "Зв'язок: WAITING_HEARTBEAT → CONNECTED"),
            (1.0, "Зв'язок нестабільний: короткі перемикання CONNECTED ↔ DEGRADED, вік HB до 1.6 с; "
                  "якщо триватимуть — підсумок після 30 с без них")])
        self.tick(55.5)
        self.assertEqual(self.links()[2:],
                         [(1.0, "Зв'язок нестабільний (підсумок): 6 перемикань за 24.4 с, макс. вік HB 2.0 с")])
        self.assertEqual(self.journal_.entries()[-2].level, 'ПОПЕРЕДЖЕННЯ')
        times = [e.time for e in self.journal_.entries()]
        self.assertEqual(times, sorted(set(times)))                   # strictly increasing

    def test_a_state_that_lasted_1_s_is_journaled(self):
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'DEGRADED')
        self.tick(1.9)
        self.assertEqual(len(self.links()), 1)
        self.tick(2.1)
        self.state(4.0, 'DEGRADED', 'CONNECTED')
        self.tick(4.9)
        self.assertEqual(self.links()[1:], [(1.0, "Зв'язок: CONNECTED → DEGRADED")])
        self.tick(5.0)
        self.assertEqual(self.links()[2:], [(4.0, "Зв'язок: DEGRADED → CONNECTED")])
        self.assertEqual(self.journal_.entries()[-1].text, 'tick')            # in time order of journaling

    def test_lost_and_its_recovery_at_once(self):
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'DEGRADED')
        self.state(1.3, 'DEGRADED', 'CONNECTED', hb_max=1.6)               # a flap, then a real outage
        self.state(5.0, 'CONNECTED', 'DEGRADED')
        self.state(6.5, 'DEGRADED', 'LOST')
        self.state(9.0, 'LOST', 'CONNECTED')
        self.assertEqual(self.links()[1:], [                                # one flap: its line, no summary
            (1.0, "Зв'язок нестабільний: короткі перемикання CONNECTED ↔ DEGRADED, вік HB до 1.6 с; "
                  "якщо триватимуть — підсумок після 30 с без них"),
            (5.0, "Зв'язок: CONNECTED → DEGRADED"),
            (6.5, "Зв'язок: DEGRADED → LOST"), (9.0, "Зв'язок: LOST → CONNECTED"),
            (9.0, "Втрата зв'язку (підсумок): 2.5 с, надіслано 0 пакетів, Radio Failsafe: ні, "
                  'адреса робота змінилася: ні (невідомо)')])                 # S11 A2: one line per outage

    def test_lost_episode_summary_has_duration_tx_failsafe_and_source_change(self):
        # S11 A2: one summary when LOST ends, not a line per second of silence.
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'LOST', tx_packets=10, source='100.64.1.2:14550')
        self.now[0] = 2.0
        self.link.feed(statustext('Radio Failsafe', 2))          # both directions down
        self.state(3.5, 'LOST', 'CONNECTED', tx_packets=90, source='100.64.9.9:14550')
        summaries = [t for t in self.texts(self.journal_, 'link') if t.startswith("Втрата зв'язку (підсумок)")]
        self.assertEqual(len(summaries), 1, self.links())
        line = summaries[0]
        self.assertIn('2.5 с', line)
        self.assertIn('надіслано 80 пакетів', line)
        self.assertIn('Radio Failsafe: так', line)
        self.assertIn('адреса робота змінилася: так', line)
        self.assertIn('100.64.*.*:****', line)
        self.assertNotIn('100.64.1.2', line)
        self.assertNotIn('100.64.9.9', line)

    def test_lost_summary_without_failsafe_or_source_change(self):
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'LOST', tx_packets=5, source='100.64.1.2:14550')
        self.state(2.0, 'LOST', 'CONNECTED', tx_packets=25, source='100.64.1.2:14550')
        line = [t for t in self.texts(self.journal_, 'link') if t.startswith("Втрата зв'язку (підсумок)")][0]
        self.assertIn('Radio Failsafe: ні', line)
        self.assertIn('адреса робота змінилася: ні', line)

    def test_open_lost_episode_is_summarized_on_close(self):
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'LOST', tx_packets=7)
        self.now[0] = 3.0
        self.journal_.close()
        summaries = [t for t in self.texts(self.journal_, 'link') if t.startswith("Втрата зв'язку (підсумок)")]
        self.assertEqual(len(summaries), 1)
        self.assertIn('2.0 с, надіслано 0 пакетів', summaries[0])   # no tx after LOST, no source seen

    def test_pending_flaps_are_written_on_close(self):
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'DEGRADED')
        self.state(1.2, 'DEGRADED', 'CONNECTED')
        self.state(1.5, 'CONNECTED', 'DEGRADED')
        self.state(1.7, 'DEGRADED', 'CONNECTED')
        self.journal_.close()
        self.assertEqual(self.links()[-1],
                         (1.0, "Зв'язок нестабільний (підсумок): 4 перемикання за 0.7 с, макс. вік HB 1.0 с"))

    def test_a_single_flap_has_no_summary(self):
        # its start line says it all: a summary of «2 перемикання» would double the lines of a sparse lossy link
        self.state(0.0, 'WAITING_HEARTBEAT', 'CONNECTED')
        self.state(1.0, 'CONNECTED', 'DEGRADED')
        self.state(1.2, 'DEGRADED', 'CONNECTED')
        self.journal_.close()
        self.assertFalse([t for _t, t in self.links() if '(підсумок)' in t], self.links())


class LossyRobotFlapTest(LinkCase):
    def test_lossy_link_journals_far_fewer_entries_than_state_changes(self):
        from robot.journal import Journal
        robot = self.robot('--loss', '0.35', '--seed', '3')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port, degraded_after_s=1.2)
        changes = []
        link.subscribe('state', lambda old, new, status: changes.append(new.value))
        journal = Journal(link)
        time.sleep(14.0)
        journal.close()
        texts = [e.text for e in journal.entries() if e.source == 'link' and ('DEGRADED' in e.text or
                                                                             'нестабільний' in e.text)]
        flaps = sum(1 for a, b in zip(changes, changes[1:]) if {a, b} == {'CONNECTED', 'DEGRADED'})
        self.assertGreaterEqual(flaps, 4, changes)
        self.assertLess(len(texts), flaps, (changes, texts))
        self.assertTrue(any(t.startswith("Зв'язок нестабільний") for t in texts), texts)


class StorageTest(JournalCase):
    def test_size_limit(self):
        link, journal = self.journal(journal_size=10)
        for i in range(13):
            link.feed(statustext('t{}'.format(i)))
        self.assertEqual(self.texts(journal), ['t{}'.format(i) for i in range(3, 13)])

    def test_one_file_per_run_also_past_midnight(self):
        # S6.10.9 (was: a new file each day): the run's file is named after its start, raw connection -> sysidN
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        day = [datetime.datetime(2026, 12, 7, 23, 59, 59)]
        link, journal = self.journal(clock=lambda: day[0],
                                     journal_file=os.path.join(folder, 'robot', '{date}_{time}_{robot}.jsonl'))
        link.feed(statustext('before midnight'))
        day[0] = datetime.datetime(2026, 12, 8, 0, 0, 1)
        link.feed(statustext('after midnight — північ'))
        journal.close()
        files = sorted(os.listdir(os.path.join(folder, 'robot')))
        self.assertEqual(files, ['2026-12-07_23-59-59_sysid1.jsonl'])
        with open(os.path.join(folder, 'robot', files[0]), encoding='utf-8') as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([(r['text'], r['level'], r['source']) for r in rows],
                         [('before midnight', 'ІНФО', 'autopilot'), ('after midnight — північ', 'ІНФО', 'autopilot')])
        self.assertEqual(rows[1]['time'], '2026-12-08T00:00:01.000')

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
        self.assertEqual(os.listdir(folder), ['sysid1.jsonl'])                # S6.10.9: sysidN (was ArduPilot-1)
        with open(os.path.join(folder, 'sysid1.jsonl'), encoding='utf-8') as f:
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
        link, journal = self.journal(journal_file=os.path.join(folder, '{robot}.jsonl'))
        journal.robot_name = 'first'
        link.feed(statustext('day 1'))

        class Broken:
            def close(self):
                raise OSError('disk gone')
        journal._file = Broken()
        journal.robot_name = 'second'                 # a new file (S6.10.9: no date switch within a run)
        with self.assertLogs('robot.link', 'WARNING'):
            link.feed(statustext('day 2'))
        link.feed(statustext('day 2 again'))
        self.assertEqual(self.texts(journal), ['day 1', 'day 2', 'day 2 again'])
        with open(os.path.join(folder, 'second.jsonl'), encoding='utf-8') as f:
            self.assertEqual([json.loads(line)['text'] for line in f], ['day 2', 'day 2 again'])

    def test_settings_and_gitignore(self):
        from robot.settings import DEFAULT_JOURNAL_FILE, JournalSettings
        s = JournalSettings().validate()
        self.assertEqual((s.journal_size, s.journal_file), (1000, ''))
        self.assertEqual(DEFAULT_JOURNAL_FILE, 'logs/robot/{date}_{time}_{robot}.jsonl')     # S6.10.9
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
