"""The optimized trackers give the same tracks, alerts and ids as the frozen
reference (tests/legacy_tracking.py) on noisy box streams, and the sticky
alert history stays bounded on long streams."""

import random
import unittest

from tests import WatchdogTestCase

from frame_processor import SimpleTracker, StickyIdentityTracker
from tests import legacy_tracking


def noisy_stream(seed, frames=150, width=320, height=240):
    """Per frame: boxes of flickering noise, three walkers (one pauses), and a pair that merges."""
    rng = random.Random(seed)
    spots = [(rng.uniform(0, width - 10), rng.uniform(0, height - 10), rng.randint(2, 10)) for _ in range(60)]
    stream = []
    for frame in range(1, frames + 1):
        boxes = []
        for x, y, size in spots:
            if rng.random() < 0.35:
                jx, jy = rng.uniform(-2, 2), rng.uniform(-2, 2)
                boxes.append((int(x + jx), int(y + jy), int(x + jx) + size, int(y + jy) + size))
        for _ in range(rng.randint(0, 20)):                               # fresh noise each frame
            x, y, size = rng.uniform(0, width - 8), rng.uniform(0, height - 8), rng.randint(2, 8)
            boxes.append((int(x), int(y), int(x) + size, int(y) + size))
        if 10 <= frame < 140:
            x = 10 + (frame - 10) * 1.2
            boxes.append((int(x), 100, int(x) + 8, 120))
        if 20 <= frame < 150 and not 70 <= frame < 85:                    # pauses (no box) for 15 frames
            x = 300 - (frame - 20) * 0.9
            boxes.append((int(x), 40, int(x) + 10, 64))
        if 40 <= frame < 150:
            gap = max(0, 30 - (frame - 40) // 2)                          # two walkers merge into one box
            x = 60 + (frame - 40) * 0.7
            if gap > 0:
                boxes += [(int(x), 180, int(x) + 8, 200), (int(x) + 8 + gap, 180, int(x) + 16 + gap, 200)]
            else:
                boxes.append((int(x), 180, int(x) + 16, 200))
        rng.shuffle(boxes)
        stream.append(boxes)
    return stream


def run(module, stream, fps=15.0):
    tracker = module.SimpleTracker()
    tracker.configure(0.3, 0.2, 3, 5, max_age=15, fps=fps)
    tracker.set_frame_size(320, 240)
    sticky = module.StickyIdentityTracker(tracker.max_age, tracker.motion_confirmer)
    trace = []
    for frame, boxes in enumerate(stream, start=1):
        visible = tracker.update(boxes, frame)
        states = tracker.get_track_states()
        for state in states:
            sticky.observe(state['id'], state['box'], state['frames'], frame, state['confirmed'],
                           coasting=state['coasting'])
        sticky.finish_frame(frame)
        details = [(d['id'], d['raw_id'], d['reason'], d['confirmed'], d['new'], d['box'])
                   for d in sticky.alert_details if d['frame'] == frame]
        trace.append((tuple(visible), tuple(sorted(tracker.get_confirmed_tracks().items())),
                      tuple((s['id'], s['box'], s['confirmed'], s['coasting']) for s in states),
                      tuple(sorted(sticky.confirmed_tracks.items())), tuple(sticky.active_ids), tuple(details)))
    return trace, sticky


class NoisyEquivalenceTests(WatchdogTestCase):
    def test_tracks_alerts_and_ids_match_the_reference_on_noisy_streams(self):
        for seed in (1, 2):
            with self.subTest(seed=seed):
                stream = noisy_stream(seed)
                expected, _ = run(legacy_tracking, stream)
                actual, _ = run(__import__('frame_processor'), stream)
                self.assertEqual(len(actual), len(expected))
                for frame, (a, b) in enumerate(zip(actual, expected), start=1):
                    self.assertEqual(a, b, 'frame {}'.format(frame))
                self.assertTrue(any(d[4] for frame in expected for d in frame[5]))      # alerts happened

    def test_sticky_alert_history_is_bounded(self):
        _, sticky = run(__import__('frame_processor'), noisy_stream(4))
        self.assertLessEqual(len(sticky.alert_details), len(sticky.identities) + len(sticky._raw_to_id) + 1)
        frames = {d['frame'] for d in sticky.alert_details}
        self.assertLessEqual(len(frames), 1)


if __name__ == '__main__':
    unittest.main()
