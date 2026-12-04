"""tools.presets: parameter defaults read from a commit (git show, no checkout)."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

from tools import presets


class DefaultsAtCommitTests(WatchdogTestCase):
    def test_head_defaults_cover_every_spec_of_the_committed_params(self):
        source = presets.git_show('HEAD', 'params.py')
        keys = set(re.findall(r"_spec\(\s*'([a-z0-9_]+)'", source))
        defaults = presets.spec_defaults('HEAD')
        self.assertEqual(set(defaults), keys)
        self.assertEqual(defaults['blob_merge_distance'], 16)        # product decision (CLAUDE.md)

    def test_literal_default_dicts_of_old_sources(self):
        app = ("X = 320\nDEFAULT_SETTINGS = {'min_area': 10, 'processing_max_dimension': X}\n"
               "DEFAULT_SETTINGS.update(DEFAULT_MOG2_SETTINGS)\n")
        processor = "DEFAULT_MOG2_SETTINGS = {'mog2_history': 500, 'flag': True}\n"
        self.assertEqual(presets.literal_defaults([app, processor]),
                         {'min_area': 10, 'processing_max_dimension': 320, 'mog2_history': 500, 'flag': True})

    def test_preset_file_has_one_key_per_parameter_and_a_meta_block(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'p.json'
            presets.write_preset(path, {'a': 1, 'b': 0.5}, {'commit': 'abc', 'note': 'n'})
            data = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(data, {'meta': {'commit': 'abc', 'note': 'n'}, 'a': 1, 'b': 0.5})
            self.assertEqual(presets.read_preset(path), ({'a': 1, 'b': 0.5}, {'commit': 'abc', 'note': 'n'}))


if __name__ == '__main__':
    unittest.main()
