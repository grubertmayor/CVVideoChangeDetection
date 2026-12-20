"""S7 C4: tools/ride_report.py on a synthetic ride (the 2026-12-15 pattern)."""
import csv
import json
import tempfile
from pathlib import Path

from tests import WatchdogTestCase

FIELDS = ['t', 'link', 'armed', 'sending', 'x', 'y', 'z', 'r', 'rc_sent', 'servo_out', 'servo_age_ms', 'rtt_ms',
          'silence_ms']


def ride(path):
    rows = []
    for k in range(400):                                     # 20 s at 20 Hz
        t = k * 0.05
        link = 'LOST' if 5.0 <= t < 5.6 else 'CONNECTED'      # a recorded LOST with messages still coming
        sending = '0' if 10.0 <= t < 12.5 else '1'           # our commands stop while armed
        stick = 600 if 14.0 <= t < 16.0 else 0
        servo = '1:{} 2:{}'.format(1500 + (200 if t >= 14.2 and stick else 0), 1500 + (200 if t >= 14.2 and stick else 0))
        rows.append(dict(t='{:.2f}'.format(t), link=link, armed='1', sending=sending, x='0', y='0', z=str(stick),
                         r='0', rc_sent='', servo_out=servo, servo_age_ms='0', rtt_ms='130', silence_ms='200'))
    with open(path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        writer.writerows(rows)


class RideReportTest(WatchdogTestCase):
    def test_the_report(self):
        from tools import ride_report
        folder = Path(tempfile.mkdtemp())
        ride(folder / 'r.csv')
        journal = folder / 'j.jsonl'
        journal.write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in [
            dict(time='2026-12-15T12:00:01.000', source='command', text='DISARM прийнято (нашою командою)'),
            dict(time='2026-12-15T12:00:01.500', source='vehicle', text='Роззброєно (змінено не нами)'),   # ours
            dict(time='2026-12-15T12:00:12.000', source='autopilot', text='Radio Failsafe'),
            dict(time='2026-12-15T12:00:12.010', source='vehicle', text='Роззброєно (змінено не нами)'),
        ]) + '\n{broken', encoding='utf-8')
        lines = ride_report.report(ride_report.read_record(folder / 'r.csv'), ride_report.read_journal(journal))
        text = '\n'.join(lines)
        self.assertIn('LOST (записано): 1 епізодів', text)
        self.assertIn('тиша > 3 с): 0', text)
        self.assertIn('без наших команд 1 раз(и): t=10.0 с', text)
        self.assertIn('роззброєнь не нами 1; failsafe автопілота 1', text)
        self.assertIn('стік → вихід мотора: p50 200 мс', text)
        self.assertIn('робот роззброївся сам', text)
        self.assertIn('1 із 1 записаних LOST були хибними', text)

    def test_outage_summary_counts(self):
        from tools import ride_report
        folder = Path(tempfile.mkdtemp())
        ride(folder / 'r.csv')
        journal = folder / 'j.jsonl'
        journal.write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in [
            dict(time='2026-12-15T12:00:05.000', source='link',
                 text="Зв'язок: CONNECTED → LOST"),
            dict(time='2026-12-15T12:00:05.500', source='autopilot', text='Radio Failsafe'),
            dict(time='2026-12-15T12:00:08.000', source='link',
                 text="Втрата зв'язку (підсумок): 3.0 с, надіслано 75 пакетів, Radio Failsafe: так, "
                      "адреса робота змінилася: так (100.64.*.*:**** → 100.64.*.*:****)"),
            dict(time='2026-12-15T12:00:12.000', source='link',
                 text="Втрата зв'язку (підсумок): 1.0 с, надіслано 25 пакетів, Radio Failsafe: ні, "
                      "адреса робота змінилася: ні (100.64.*.*:****)"),
        ]) + '\n', encoding='utf-8')
        facts = ride_report.outage_facts(ride_report.read_journal(journal))
        self.assertEqual((facts['episodes'], facts['failsafe'], facts['source_changed'], facts['tx']), (2, 1, 1, 100))
        lines = ride_report.report(ride_report.read_record(folder / 'r.csv'), ride_report.read_journal(journal))
        text = '\n'.join(lines)
        self.assertIn("LOST (журнал): 2 епізодів, Radio Failsafe 1, зміна адреси 1, надіслано 100 пакетів", text)

    def test_cli(self):
        from tools import ride_report
        folder = Path(tempfile.mkdtemp())
        ride(folder / 'r.csv')
        self.assertEqual(ride_report.main([str(folder / 'r.csv')]), 0)
        self.assertEqual(ride_report.main([str(folder / 'missing.csv')]), 2)
