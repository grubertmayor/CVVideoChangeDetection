"""Summary logic of tools.eval_exposure_guard."""

import unittest

from tests import WatchdogTestCase

from tools.eval_events import Label
from tools.eval_exposure_guard import summarize


def frames_with_alerts(count, alert_frames):
    return [
        {'new': [1] if number in alert_frames else [], 'boxes': 0, 'guard_warmup': False}
        for number in range(1, count + 1)
    ]


class SummaryTests(WatchdogTestCase):
    def test_negative_clip_counts_every_alert_as_false(self):
        label = Label(clip='a.avi', first_frame=1, fps=25.0, negative=True)
        summary = summarize(label, 25.0, frames_with_alerts(50, {10, 30}))
        self.assertEqual(summary, {'false': 2, 'missed': 0, 'tta_ms': None, 'dup': 0})

    def test_positive_clip_reports_tta_duplicates_and_early_alerts(self):
        label = Label(clip='p.avi', first_frame=60, fps=25.0)
        summary = summarize(label, 25.0, frames_with_alerts(120, {40, 85, 100}))
        self.assertEqual(summary['false'], 1)
        self.assertEqual(summary['missed'], 0)
        self.assertAlmostEqual(summary['tta_ms'], 1040.0)  # frame 85: 26 frames
        self.assertEqual(summary['dup'], 1)

    def test_positive_clip_without_alert_is_missed(self):
        label = Label(clip='p.avi', first_frame=60, fps=25.0)
        summary = summarize(label, 25.0, frames_with_alerts(120, set()))
        self.assertEqual(summary['missed'], 1)
        self.assertIsNone(summary['tta_ms'])


if __name__ == '__main__':
    unittest.main()
