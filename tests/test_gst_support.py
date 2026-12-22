"""GStreamer availability check: names what is missing instead of failing."""

import importlib.util
import unittest
from unittest.mock import patch

from tests import WatchdogTestCase

import gst_support


@unittest.skipUnless(importlib.util.find_spec('gi'), 'PyGObject not installed (see docs/gstreamer_setup.md)')
class GstreamerAvailabilityTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        gst_support.reset_cache()

    def tearDown(self):
        gst_support.reset_cache()
        super().tearDown()

    def test_installed_environment_has_every_required_element(self):
        status = gst_support.gstreamer_status()
        self.assertTrue(status.available, status.message)
        self.assertEqual(status.missing, ())
        self.assertIn('avdec_h264', status.decoders['h264'])

    def test_a_missing_element_is_named_in_the_message(self):
        with patch.object(gst_support, 'REQUIRED_ELEMENTS', gst_support.REQUIRED_ELEMENTS + ('no_such_element',)):
            status = gst_support.gstreamer_status()
        self.assertFalse(status.available)
        self.assertEqual(status.missing, ('no_such_element',))
        self.assertIn('no_such_element', status.message)
        self.assertIn('docs/gstreamer_setup.md', status.message)

    def test_missing_python_bindings_are_reported_not_raised(self):
        with patch.object(gst_support, '_import_gst', side_effect=ImportError('No module named gi')):
            status = gst_support.gstreamer_status()
        self.assertFalse(status.available)
        self.assertIn('PyGObject', status.message)


LOCK_BEFORE = """version: 7
environments:
  default:
    channels:
    - url: https://conda.anaconda.org/conda-forge/
    packages:
      linux-64:
      - conda: https://conda.anaconda.org/conda-forge/linux-64/libexpat-2.9.0-h1_0.conda
      win-64:
      - conda: https://conda.anaconda.org/conda-forge/win-64/libexpat-2.9.0-hac47afa_0.conda
      - conda: https://conda.anaconda.org/conda-forge/win-64/libopencv-4.13.0-qt6_py312_h5.conda
      - conda: https://conda.anaconda.org/conda-forge/noarch/tzdata-2025b-h78e105d_0.conda
      - conda: https://conda.anaconda.org/conda-forge/win-64/x264-1!164.3095-h8ffe710_2.tar.bz2
      - pypi: https://files.pythonhosted.org/packages/x/y/some-1.0-py3-none-any.whl
packages:
- conda: https://conda.anaconda.org/conda-forge/win-64/libexpat-2.9.0-hac47afa_0.conda
"""


class LockDiffTests(WatchdogTestCase):
    def test_noarch_tar_bz2_and_epoch_entries_are_parsed(self):
        from tools import gst_lock_diff
        packages = gst_lock_diff.locked_packages(LOCK_BEFORE, 'win-64')
        self.assertEqual(packages['tzdata'], ('2025b', 'h78e105d_0'))
        self.assertEqual(packages['x264'], ('1!164.3095', 'h8ffe710_2'))
        self.assertNotIn('some', packages)

    def test_new_packages_alone_are_not_a_change(self):
        from tools import gst_lock_diff
        after = LOCK_BEFORE.replace(
            '      - pypi:', '      - conda: https://conda.anaconda.org/conda-forge/win-64/gstreamer-1.28.9-h0_0.conda\n      - pypi:')
        self.assertEqual(gst_lock_diff.changed_packages(LOCK_BEFORE, after), [])

    def test_a_version_or_build_change_of_a_locked_package_is_reported_with_a_pin(self):
        from tools import gst_lock_diff
        after = LOCK_BEFORE.replace('win-64/libexpat-2.9.0-hac47afa_0', 'win-64/libexpat-2.11.0-h5461014_0', 1)
        after = after.replace('libopencv-4.13.0-qt6_py312_h5', 'libopencv-4.13.0-qt6_py312_h6')
        self.assertEqual(gst_lock_diff.changed_packages(LOCK_BEFORE, after), [
            ('win-64', 'libexpat', ('2.9.0', 'hac47afa_0'), ('2.11.0', 'h5461014_0')),
            ('win-64', 'libopencv', ('4.13.0', 'qt6_py312_h5'), ('4.13.0', 'qt6_py312_h6')),
        ])
