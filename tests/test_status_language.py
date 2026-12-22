"""Status strings shown to the operator are Ukrainian (P0.6 report item 9)."""

import ast
import re
import unittest
from pathlib import Path

from tests import WatchdogTestCase

from app import CaptureWorker, rtsp_status


CYRILLIC = re.compile('[А-Яа-яІіЇїЄєҐґ]')
APP = Path(__file__).resolve().parents[1] / 'app.py'


def _status_literals():
    """String literals passed (directly or in a conditional) to statusChanged.emit."""
    tree = ast.parse(APP.read_text(encoding='utf-8'))
    literals = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'emit'
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == 'statusChanged'
        ):
            for child in ast.walk(node.args[0]):
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    if child.value.strip():
                        literals.append(child.value)
    return literals


class StatusLanguageTests(WatchdogTestCase):
    def test_every_emitted_status_literal_is_ukrainian(self):
        literals = _status_literals()
        self.assertTrue(literals)
        english = [text for text in literals if not CYRILLIC.search(text)]
        self.assertEqual(english, [])

    def test_rtsp_status_states_are_ukrainian(self):
        for state in ('connecting', 'connected', 'connection failed', 'stream lost',
                      'restored'):
            with self.subTest(state=state):
                text = rtsp_status('tcp', state)
                self.assertTrue(text.startswith('RTSP · TCP · '))
                self.assertTrue(CYRILLIC.search(text), text)

    def test_frame_states_are_ukrainian(self):
        base = {
            'calibrating': False, 'calibration_count': 0, 'calibration_target': 30,
            'detection_enabled': True, 'nblobs': 0, 'alert_confirmed': False,
            'artifact_suspicious': False, 'active_ids': [],
        }
        cases = (
            dict(base),
            dict(base, detection_enabled=False),
            dict(base, calibrating=True, calibration_count=2),
            dict(base, exposure_guard_suspended=True),
        )
        for result in cases:
            state = CaptureWorker._frame_info(result, 1, None, 25.0)['state']
            with self.subTest(state=state):
                self.assertTrue(CYRILLIC.search(state), state)


if __name__ == '__main__':
    unittest.main()
