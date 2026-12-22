"""S0.3: the simulator start script, its parameters, the ignore rules and the setup document.

The simulators themselves are not started here (manual / integration runs, docs/robot_sim.md)."""
import os
import subprocess
import unittest

from tests import WatchdogTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIM = os.path.join(ROOT, 'tools', 'sim')


def read(path, mode='r'):
    if 'b' in mode:
        with open(path, mode) as fh:
            return fh.read()
    with open(path, mode, encoding='utf-8') as fh:       # the docs are UTF-8 (Ukrainian text)
        return fh.read()


class ArduPilotScriptTest(WatchdogTestCase):
    def test_bat_starts_skid_rover_sitl_with_contract_params(self):
        raw = read(os.path.join(SIM, 'run_ardupilot_rover.bat'), 'rb')
        bare = raw.replace(b'\r\n', b'')
        self.assertFalse(b'\n' in bare or b'\r' in bare, 'the .bat must have CRLF line ends only')
        text = raw.decode('ascii')
        self.assertIn('ArduRover.elf', text)
        self.assertIn('-Mrover-skid', text)
        self.assertIn('--serial0 tcp:0', text)
        self.assertIn('rover.parm,', text)
        self.assertIn('rover-skid.parm', text)
        self.assertIn('ardupilot_rover_contract.parm', text)
        self.assertIn('Documents\\Mission Planner\\sitl', text)

    def test_contract_params_stop_on_lost_manual_control(self):
        lines = [ln.split() for ln in read(os.path.join(SIM, 'ardupilot_rover_contract.parm')).splitlines()
                 if ln.strip() and not ln.startswith('#')]
        params = {name: float(value) for name, value in lines}
        self.assertTrue(0.5 <= params['RC_OVERRIDE_TIME'] <= 1.0)

    def test_simulator_run_folders_are_ignored(self):
        for path in ('.sim/ardupilot-rover-0/eeprom.bin', '.sim/ardupilot-rover-0/logs/00000001.BIN'):
            result = subprocess.run(['git', 'check-ignore', '-q', path], cwd=ROOT)
            self.assertEqual(result.returncode, 0, '{} is not git-ignored'.format(path))


class SimDocumentTest(WatchdogTestCase):
    def test_document_has_both_ways_ports_and_setup(self):
        text = read(os.path.join(ROOT, 'docs', 'robot_sim.md'))
        for needle in ('tools\\sim\\run_ardupilot_rover.bat', 'Simulation', '5760', '5762', '5763',
                       'tcp:127.0.0.1:5762', 'PX4', 'RC_OVERRIDE_TIME'):
            self.assertIn(needle, text)


if __name__ == '__main__':
    unittest.main()
