"""S2.5: mav_probe --telemetry, journal lines, the telemetry summary, --journal FILE."""
import json
import os
import re
import shutil
import tempfile
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot

VALUE = r'(?:-?[\d.]+(?:\?\(\d+ s\))?|--)'            # 11.8, 11.8?(5 s) when stale, -- when missing
TELEMETRY_LINE = re.compile(
    r'BAT (?P<v>{v}) V (?P<a>{v}) A (?P<pct>{v})% (?P<cells>\d+S(?:\(est\))?|--) (?P<level>ok|low|critical|\?)'
    r' \| ROLL (?P<roll>{v}) PITCH (?P<pitch>{v}) YAW (?P<yaw>{v})'
    r' \| ACC (?P<acc>.+?) \| SPD (?P<spd>{v}) m/s'.format(v=VALUE))


class ProbeTelemetryTest(WatchdogTestCase):
    def run_probe(self, *argv):
        from tools import mav_probe
        lines = []
        code = mav_probe.main(list(argv), out=lines.append)
        return code, lines

    def robot(self, *args):
        from tests.test_robot_link import free_port
        self.local_port = free_port()
        robot = start_robot(*args, '--push', 'udp:127.0.0.1:{}'.format(self.local_port), listen=None)
        self.addCleanup(robot.stop)
        return robot

    def telemetry_lines(self, lines):
        return [TELEMETRY_LINE.search(line) for line in lines if 'BAT ' in line]

    def test_telemetry_line_and_summary(self):
        robot = self.robot('--initial-speed', '0.6')
        code, lines = self.run_probe('udp', str(self.local_port), '127.0.0.1', str(robot.port), '--seconds', '5.2', '--telemetry')
        text = '\n'.join(lines)
        self.assertEqual(code, 0, text)
        found = [m for m in self.telemetry_lines(lines) if m]
        self.assertGreaterEqual(len(found), 3, text)
        last = found[-1]
        self.assertEqual((last['cells'], last['level']), ('3S', 'ok'))        # BATTERY_STATUS per-cell values
        self.assertAlmostEqual(float(last['v']), 12.1, delta=0.6)
        self.assertAlmostEqual(float(last['spd']), 0.6, delta=0.15)
        self.assertNotIn('?', last.group(0))
        for needle in ('== Telemetry summary', 'battery source', 'BATTERY_STATUS, 3 cells (BATTERY_STATUS)',
                       'IMU source', 'SCALED_IMU', '|a| at rest', 'stream method', 'SET_MESSAGE_INTERVAL',
                       'trim streams', 'on (', 'turned off)', 'rx bytes/s'):
            self.assertIn(needle, text)
        self.assertRegex(text, r'(?m)^roll +ATTITUDE +10 +(9|10)\.\d +0 of [3-5]$')
        self.assertRegex(text, r'(?m)^ground_speed +VFR_HUD +2 +[12]\.\d +0 of')
        self.assertIn('[ІНФО] vehicle: Стан: озброєно, режим GUIDED', text)       # journal lines printed

    def test_estimated_cells_stale_values_and_missing(self):
        robot = self.robot('--no-battery-status', '--stop-message', 'ATTITUDE:2.5')
        code, lines = self.run_probe('udp', str(self.local_port), '127.0.0.1', str(robot.port), '--seconds', '7.2', '--telemetry')
        text = '\n'.join(lines)
        self.assertEqual(code, 0, text)
        found = [m for m in self.telemetry_lines(lines) if m]
        self.assertEqual(found[-1]['cells'], '3S(est)')
        self.assertRegex(found[-1]['roll'], r'^-?[\d.]+\?\([3-6] s\)$')   # ATTITUDE stopped at 2.5 s: stale, age
        self.assertIn('[ПОПЕРЕДЖЕННЯ] streams: Не надходить як запитано: BATTERY_STATUS', text)
        self.assertRegex(text, r'(?m)^roll +ATTITUDE +10 +0\.0 +[2-6] of [5-7]$')
        self.assertIn('SYS_STATUS, 3 cells (estimated)', text)

    def test_missing_values_are_dashes(self):
        from tools import mav_probe
        from robot.telemetry import TelemetrySnapshot
        self.assertEqual(mav_probe.telemetry_line(TelemetrySnapshot()),
                         'BAT -- V -- A --% -- ? | ROLL -- PITCH -- YAW -- | ACC -- | SPD -- m/s')

    def test_journal_file(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        robot = self.robot()
        path = os.path.join(folder, '{date}_{time}_{robot}.jsonl')
        code, lines = self.run_probe('udp', str(self.local_port), '127.0.0.1', str(robot.port), '--seconds', '2.2',
                                     '--journal', path)
        self.assertEqual(code, 0, '\n'.join(lines))
        files = os.listdir(folder)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith('_sysid1.jsonl'), files)                  # S6.10.9 (was _Generic-1)
        with open(os.path.join(folder, files[0]), encoding='utf-8') as f:
            rows = [json.loads(line) for line in f]
        self.assertIn('Стан: не озброєно, режим MANUAL', [r['text'] for r in rows])
        self.assertIn('journal file', '\n'.join(lines))

    def test_without_telemetry_nothing_is_requested(self):
        robot = self.robot()
        code, lines = self.run_probe('udp', str(self.local_port), '127.0.0.1', str(robot.port), '--seconds', '2.2')
        self.assertEqual(code, 0)
        self.assertNotIn('BAT ', '\n'.join(lines))
        self.assertNotIn('COMMAND_LONG', robot.rx_counts)              # read-only: no stream requests

    def test_summary_error_still_shuts_everything_down(self):
        from unittest import mock
        from robot.journal import Journal
        from robot.link import MavLink
        from tools import mav_probe
        robot = self.robot()
        closed = []
        real_link_close, real_journal_close = MavLink.close, Journal.close

        def link_close(link):
            closed.append('link')
            real_link_close(link)

        def journal_close(journal):
            closed.append('journal')
            real_journal_close(journal)
        with mock.patch.object(MavLink, 'close', link_close), mock.patch.object(Journal, 'close', journal_close),                 mock.patch.object(mav_probe.Probe, 'telemetry_summary', side_effect=RuntimeError('summary bug')):
            with self.assertRaises(RuntimeError):
                self.run_probe('udp', str(self.local_port), '127.0.0.1', str(robot.port), '--seconds', '1.2', '--telemetry')
        self.assertEqual(sorted(closed), ['journal', 'link'])


if __name__ == '__main__':
    unittest.main()
