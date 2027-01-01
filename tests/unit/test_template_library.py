"""Storage and provenance regressions owned by the PC template workflow."""
import json
from pathlib import Path
import tempfile
import unittest

from console.capture.gestures import GESTURES
from console.inference.alpha_trajectory import ALGORITHM
from console.inference.template_library import IMPORTED, SYNTHETIC, TemplateLibrary, example_window, read_window


class TemplateLibraryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.library = TemplateLibrary(self.directory)

    def test_all_slots_and_records_written_before_template_management(self):
        self.assertEqual(self.library.records(), ())
        self.assertFalse(self.library.root.exists())
        old = self.directory / ".gesture-trainer" / "v3" / "dataset.json"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"original recorded bytes")
        for slot in range(len(GESTURES)):
            for variant in (0, 1):
                # Recreate the existing #51 on-disk shape without calling the new writer.
                identity = f"{slot * 2 + variant:032x}"
                record = dict(algorithm=ALGORITHM, slot=slot, id=identity, source=SYNTHETIC,
                              window=example_window(0, variant), seconds=3)
                file = self.library.root / str(slot) / f"{identity}.json"
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(json.dumps(record), encoding="utf-8")
        before = {path: path.read_bytes() for path in self.library.root.rglob("*.json")}
        target, peer = self.library.records(12)
        new = self.library.replace(target, example_window(1, 0), 3, SYNTHETIC)
        self.assertEqual((new.slot, new.id), (target.slot, target.id))
        self.assertEqual(self.library.records(12), (new, peer))
        self.library.delete(new)
        self.assertEqual(self.library.records(12), (peer,))
        rebooted = TemplateLibrary(self.directory)
        deleted, = rebooted.records(12, deleted=True)
        self.assertEqual(deleted, new)
        rebooted.restore(deleted)
        self.assertEqual(len(rebooted.records()), 26)
        for path, original in before.items():
            if path.stem != target.id:
                self.assertEqual(path.read_bytes(), original, path)
        self.assertEqual(old.read_bytes(), b"original recorded bytes")

    def test_stale_selection_deleted_identity_and_retries_do_not_overwrite(self):
        window = example_window(0, 0)
        updated = example_window(1, 0)
        first = self.library.adopt(0, window, 3, SYNTHETIC)
        new = self.library.replace(first, updated, 3, SYNTHETIC)
        self.assertEqual(self.library.replace(first, updated, 3, SYNTHETIC), new)
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.library.delete(first)
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.library.replace(first, window, 3, SYNTHETIC)
        self.library.delete(new)
        self.library.delete(new)
        with self.assertRaisesRegex(ValueError, "已删除"):
            self.library.adopt(0, window, 3, SYNTHETIC, first.id)
        self.assertEqual(self.library.match(updated, 3, SYNTHETIC).reason, "no_templates")
        self.library.restore(new)
        self.library.restore(new)
        self.assertEqual(self.library.records(0), (new,))
        self.assertEqual(self.library.match(updated, 3, SYNTHETIC).slot, 0)
        self.assertEqual(self.library.match(updated, 3, IMPORTED).reason, "no_templates")

    def test_import_refuses_duplicate_or_nonfinite_fields_without_editing_input(self):
        original = json.dumps(example_window(0, 0))
        source = self.directory / "historical.json"
        for document in (original.replace('"gy":', '"gy": 0, "gy":', 1),
                         original.replace('"gx": 0.0', '"gx": 1e9999', 1),
                         original.replace('"gx": 0.0', '"gx": NaN', 1)):
            with self.subTest(document=document[:80]):
                content = document.encode("utf-8")
                source.write_bytes(content)
                with self.assertRaisesRegex(ValueError, "重录"):
                    read_window(source, 3)
                self.assertEqual(source.read_bytes(), content)
        self.assertFalse(self.library.root.exists())
