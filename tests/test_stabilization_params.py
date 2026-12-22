"""Registry entries for the P0.6 stabilizer settings."""

import unittest

from tests import WatchdogTestCase

from params import PARAM_SPECS, PIPELINE_ORDER, sanitize_settings
from stabilizer import STABILIZER_DEFAULTS


STABILIZER_SECTION = 'Стабілізація та захист від засвітлення'
NEW_STABILIZER_KEYS = {
    'stabilization_min_shift_px': 0.5,
    'stabilization_max_shift_pct': 10.0,
    'stabilization_min_response': 0.1,
    'stabilization_reference_ema': 0.02,
    'stabilization_rereference_frames': 30,
}


class StabilizerRegistryTests(WatchdogTestCase):
    def test_new_keys_are_registered_new_and_guessed_in_the_stabilizer_section(self):
        self.assertEqual(PIPELINE_ORDER[4], STABILIZER_SECTION)
        for key, default in NEW_STABILIZER_KEYS.items():
            with self.subTest(key=key):
                spec = PARAM_SPECS[key]
                self.assertEqual(spec.section, STABILIZER_SECTION)
                self.assertEqual(spec.default, default)
                self.assertEqual(STABILIZER_DEFAULTS[key], default)
                self.assertTrue(spec.new)
                self.assertTrue(spec.guessed)
                self.assertTrue(spec.ui)
                self.assertTrue(spec.tooltip.startswith('[NEW] [ПРИПУЩЕННЯ] '))
                self.assertIn('Збільшення:', spec.tooltip)
                self.assertIn('Діапазон:', spec.tooltip)

    def test_old_settings_without_new_keys_load_with_defaults(self):
        loaded = sanitize_settings({'wind_stabilization': True, 'threshold': 30})
        self.assertIs(loaded['wind_stabilization'], True)
        for key, default in NEW_STABILIZER_KEYS.items():
            self.assertEqual(loaded[key], default)

    def test_wind_stabilization_stays_off_by_default(self):
        self.assertIs(PARAM_SPECS['wind_stabilization'].default, False)


if __name__ == '__main__':
    unittest.main()
