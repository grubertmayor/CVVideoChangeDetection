"""S6.9.4: tools.sim.reconnect_drive against fake_robot (short): a stuck TCP server, then driving resumes."""
import json
import os
import tempfile

from tests import WatchdogTestCase


class ReconnectDriveTest(WatchdogTestCase):
    def test_stuck_tcp_server_is_left_and_driving_resumes(self):
        from tools.sim import reconnect_drive
        out = os.path.join(tempfile.mkdtemp(), 'r.json')
        lines = []
        code = reconnect_drive.run(reconnect_drive.parse_args(
            ['--target', 'fake', '--link', 'tcp', '--case', 'stuck', '--outage-s', '8', '--after-s', '6',
             '--out', out]), log=lines.append)
        self.assertEqual(code, 0, lines)
        with open(out, encoding='utf-8') as f:
            result = json.load(f)
        self.assertEqual(result['recovery']['stale_forward_after'], 0, result['recovery'])
        self.assertGreaterEqual(result['recovery']['reconnects_accepted'], 2, result['recovery'])
        after = result['after']
        self.assertIsNotNone(after['follows_stick_s'], after)
        self.assertFalse(after['operator_rearmed'], after)
        self.assertFalse(after['guess'] or after['mapping_changed'], after)
        self.assertEqual(after['link'], 'LinkState.CONNECTED')
