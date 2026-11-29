import unittest

from tests import WatchdogTestCase

from roi import RoiState, normalize_rect


class RoiStateTests(WatchdogTestCase):
    def test_add_normalizes_and_orders_rectangles(self):
        state = RoiState()
        rect = state.add((0.8, 0.7, 0.2, 0.3))
        self.assertEqual(rect, (0.2, 0.3, 0.8, 0.7))
        self.assertEqual(state.working, [(0.2, 0.3, 0.8, 0.7)])

        clamped = state.add((-1.0, 1.4, 0.5, -0.2))
        self.assertEqual(clamped, (0.0, 0.0, 0.5, 1.0))
        self.assertEqual(normalize_rect((2.0, -3.0, -2.0, 3.0)), (0.0, 0.0, 1.0, 1.0))

    def test_remove_at_removes_topmost_overlapping_rectangle(self):
        state = RoiState()
        first = state.add((0.1, 0.1, 0.5, 0.5))
        second = state.add((0.2, 0.2, 0.6, 0.6))
        third = state.add((0.7, 0.7, 0.9, 0.9))

        removed = state.remove_at((0.3, 0.3))
        self.assertEqual(removed, second)
        self.assertEqual(state.working, [first, third])

        self.assertEqual(state.remove_at((0.3, 0.3)), first)
        self.assertEqual(state.working, [third])
        self.assertIsNone(state.remove_at((0.1, 0.1)))
        self.assertEqual(state.working, [third])

    def test_index_at_reports_topmost_index(self):
        state = RoiState()
        state.add((0.1, 0.1, 0.5, 0.5))
        state.add((0.2, 0.2, 0.6, 0.6))
        self.assertEqual(state.index_at((0.3, 0.3)), 1)
        self.assertEqual(state.index_at((0.8, 0.8)), -1)

    def test_apply_copies_and_reports_change(self):
        state = RoiState()
        state.add((0.1, 0.2, 0.3, 0.4))
        self.assertTrue(state.dirty)
        self.assertTrue(state.apply())
        self.assertFalse(state.dirty)
        self.assertEqual(state.committed, [(0.1, 0.2, 0.3, 0.4)])

        self.assertFalse(state.apply())
        state.working.append((0.5, 0.5, 0.6, 0.6))
        self.assertEqual(state.committed, [(0.1, 0.2, 0.3, 0.4)])
        self.assertTrue(state.dirty)

    def test_clear_wipes_working_and_committed(self):
        state = RoiState()
        state.add((0.1, 0.1, 0.2, 0.2))
        state.apply()
        state.add((0.3, 0.3, 0.4, 0.4))
        self.assertTrue(state.dirty)

        state.clear()
        self.assertEqual(state.working, [])
        self.assertEqual(state.committed, [])
        self.assertFalse(state.dirty)

    def test_serialization_round_trip(self):
        state = RoiState()
        state.add((0.2, 0.1, 0.4, 0.3))
        state.apply()
        state.add((0.5, 0.5, 0.6, 0.7))

        restored = RoiState.from_dict(state.to_dict())
        self.assertEqual(restored.working, state.working)
        self.assertEqual(restored.committed, state.committed)
        self.assertEqual(restored.dirty, state.dirty)

        json_state = RoiState.from_json(state.to_json())
        self.assertEqual(json_state.working, state.working)
        self.assertEqual(json_state.committed, state.committed)

        self.assertEqual(
            RoiState.from_dict({}).working,
            [],
        )

    def test_legacy_pixel_regions_are_normalized(self):
        state = RoiState.from_legacy_pixels(
            [(100, 150, 300, 450)],
            width=1000,
            height=900,
        )
        self.assertEqual(state.committed, [(0.1, 150 / 900, 0.3, 0.5)])
        self.assertEqual(state.working, state.committed)
        self.assertFalse(state.dirty)


if __name__ == '__main__':
    unittest.main()
