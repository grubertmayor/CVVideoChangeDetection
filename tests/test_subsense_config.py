import subprocess
import sys
import tempfile
import unittest

from tests import WatchdogTestCase
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import frame_processor
from app import DEFAULT_SETTINGS
from frame_processor import SubsenseFrameProcessor


REPOSITORY_ROOT = str(Path(__file__).resolve().parents[1])
CONFIG_ERROR = 'Failed to open ./config/SuBSENSE.xml'


class SubsenseConfigTests(WatchdogTestCase):
    def test_model_creation_tolerates_unwritable_cwd_and_restores_it(self):
        script = r'''
import os
import sys
import tempfile

sys.path.insert(0, {root!r})
from app import DEFAULT_SETTINGS
from frame_processor import SubsenseFrameProcessor

with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as appdata:
    os.environ['FRAMEGUARD_APP_DATA_DIR'] = appdata
    original = os.getcwd()
    os.chmod(cwd, 0o500)
    os.chdir(cwd)
    try:
        SubsenseFrameProcessor(dict(DEFAULT_SETTINGS))
        print('RESTORED=' + str(os.getcwd() == cwd))
    finally:
        os.chdir(original)
        os.chmod(cwd, 0o700)
'''.format(root=REPOSITORY_ROOT)
        result = subprocess.run(
            [sys.executable, '-c', script],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(CONFIG_ERROR, result.stderr)
        self.assertIn('RESTORED=True', result.stdout)

    def test_ui_settings_are_written_to_subsense_xml_before_model_creation(self):
        custom = dict(
            DEFAULT_SETTINGS,
            subsense_rel_lbsp_threshold=0.123,
            subsense_desc_dist_threshold_offset=9,
            subsense_min_color_dist_threshold=41,
            subsense_bg_samples=13,
            subsense_required_bg_samples=4,
            subsense_samples_for_moving_avgs=17,
        )
        with tempfile.TemporaryDirectory() as appdata:
            with patch.object(
                frame_processor,
                '_subsense_app_data_directory',
                return_value=Path(appdata),
            ):
                SubsenseFrameProcessor(custom)

            xml_path = Path(appdata) / 'config' / 'SuBSENSE.xml'
            self.assertTrue(xml_path.exists())

            expected = {
                'fRelLBSPThreshold': 0.123,
                'nDescDistThresholdOffset': 9.0,
                'nMinColorDistThreshold': 41.0,
                'nBGSamples': 13.0,
                'nRequiredBGSamples': 4.0,
                'nSamplesForMovingAvgs': 17.0,
                'showOutput': 0.0,
            }
            root = ElementTree.parse(str(xml_path)).getroot()
            for name, value in expected.items():
                self.assertIsNotNone(root.find(name), name)
                self.assertAlmostEqual(
                    float(root.findtext(name)),
                    value,
                    places=5,
                )


if __name__ == '__main__':
    unittest.main()
