"""S16 R: who comes out from behind something is proven by an edge; the rule has its own switch."""

import unittest

from tests import WatchdogTestCase

import app
import params
from tests import test_motion_confirmation as motion

KEY = 'tracker_edge_proof_enabled'


class SwitchTests(WatchdogTestCase):
    def proof(self, kind, on):
        seen = motion.HiddenPartTests.SEEN
        return motion.first_proof(kind, lambda t: [seen[round(t * 15)]], 16 / 15, fps=15.0, noise=0.0, **{KEY: on})

    def test_on_proves_the_person_and_off_is_the_proof_of_s15(self):
        for kind in motion.TRACKERS:
            with self.subTest(tracker=kind):
                self.assertIsNotNone(self.proof(kind, True))
                self.assertIsNone(self.proof(kind, False))

    def test_the_setting(self):
        spec = params.PARAM_SPECS[KEY]
        self.assertEqual((spec.type, spec.new, spec.ui, spec.group), ('bool', True, True, 'Basic'))
        self.assertEqual(spec.label, 'Ловити об’єкти, що виходять з-за перешкоди')
        self.assertEqual(spec.section, params.PIPELINE_ORDER[11])
        self.assertIn('[NEW]', spec.tooltip)
        self.assertEqual(spec.tracker_class, params.TRACKER_COMMON)
        self.assertIn(KEY, app.DEFAULT_SETTINGS)

    def test_an_old_profile_without_the_key_loads(self):
        old = {key: value for key, value in app.DEFAULT_SETTINGS.items() if key != KEY}
        self.assertIs(params.sanitize_settings(old)[KEY], params.PARAM_SPECS[KEY].default)


if __name__ == '__main__':
    unittest.main()
