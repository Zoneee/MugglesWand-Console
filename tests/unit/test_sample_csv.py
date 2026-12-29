"""Legacy sample rows are inspected without altering source files."""
from pathlib import Path
import tempfile
import unittest

from console.storage.sample_csv import scan_dataset, validate_rows


class SampleCSVTests(unittest.TestCase):
    def test_distinguishes_missing_empty_valid_and_corrupt(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            empty = directory / "0.csv"
            empty.touch()
            valid = directory / "1.csv"
            valid.write_text("1," + ",".join(["0.1"] * 200) + "\n")
            corrupt = directory / "2.csv"
            corrupt.write_text("2,0.1\n")
            before = {p.name: p.read_bytes() for p in directory.iterdir()}
            states = scan_dataset(directory)
            self.assertEqual(states[0].count, 0)
            self.assertIsNone(states[0].error)
            self.assertEqual(states[1].count, 1)
            self.assertIsNotNone(states[2].error)
            self.assertEqual(states[3].count, 0)
            self.assertIsNone(states[3].error)
            self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)

    def test_rejects_wrong_or_fractional_labels_nonfinite_and_blank_rows(self):
        row = "0," + ",".join(["0.1"] * 200) + "\n"
        for content in (row.replace("0,", "1,", 1), row.replace("0,", "0.0,", 1),
                        row.replace("0.1", "NaN", 1), row + "\n"):
            with self.subTest(content=content[:20]), self.assertRaises(ValueError):
                validate_rows(content.encode(), 0, "0.csv")
