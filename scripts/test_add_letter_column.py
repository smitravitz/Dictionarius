"""Tests for add_letter_column.py, on the sample index.

Run: python -m unittest scripts/test_add_letter_column.py
"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import add_letter_column  # noqa: E402
from build_fm_index import letter_masks  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "test", "fixtures", "headwords-sample.bin")


class AddLetterColumn(unittest.TestCase):
    def test_adds_ltrs_for_the_keys_it_reads_back_and_keeps_every_other_section(self):
        with open(SAMPLE, "rb") as f:
            before = add_letter_column.read_sections(f.read())
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "headwords.bin")
            shutil.copy(SAMPLE, path)
            sys.argv = ["add_letter_column.py", path]
            add_letter_column.main()
            add_letter_column.main()  # twice: still one LTRS
            with open(path, "rb") as f:
                after_buf = f.read()
        after = add_letter_column.read_sections(after_buf)
        names = [name for name, _ in after]
        self.assertEqual(names.count("LTRS"), 1)
        self.assertEqual(names.index("LTRS"), names.index("LEN") + 1)
        self.assertEqual([s for s in after if s[0] != "LTRS"], before)
        keys = add_letter_column.keys_of(before, 17082)
        self.assertEqual(keys, sorted(keys, key=lambda k: k.encode("utf-8")))
        self.assertIn("banana", keys)
        self.assertEqual(dict(after)["LTRS"], letter_masks(keys).astype("<u4").tobytes())


if __name__ == "__main__":
    unittest.main()
