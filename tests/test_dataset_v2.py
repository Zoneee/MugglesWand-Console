"""Persistent V2 evidence/CSV consistency tests using real temporary files."""
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dataset_v2 as data


def frames(count=40, strength=.04):
    return [{"stream_id": "test-stream", "seq": i, "t_us": i * 10000,
             "gx": strength, "gz": strength / 2, "dropped": 0, "flags": 0}
            for i in range(count)]


def attempt(**changes):
    return {"mode": "manual", "status": "preview", "frames": frames(), **changes}


class DatasetV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_cold_scan_is_readonly_and_legacy_csv_never_converts(self):
        cold = self.root / "not-created"
        self.assertTrue(all(s.count == 0 and s.error is None for s in data.scan_dataset_v2(cold).values()))
        self.assertFalse(cold.exists())
        csv_path = self.root / "0.csv"
        with csv_path.open("w", newline="") as handle:
            csv.writer(handle).writerow([0, *([1, 2] * 100)])
        before = csv_path.read_bytes()
        status = data.scan_dataset_v2(self.root)[0]
        self.assertEqual(status.count, 1)
        self.assertIsNotNone(status.error)
        with self.assertRaises(data.DatasetError):
            data.save_attempt(self.root, 0, attempt())
        self.assertEqual(csv_path.read_bytes(), before)
        self.assertFalse(data.is_v2(self.root))

    def test_preview_is_retained_without_csv_then_explicit_save_counts_once(self):
        preview = data.save_attempt(self.root, 8, attempt())
        self.assertFalse((self.root / "8.csv").exists())
        self.assertEqual(data.scan_dataset_v2(self.root)[8].count, 0)
        self.assertEqual(data.load_attempts(self.root, 8), [preview])
        saved = data.save_attempt(self.root, 8, preview, save_sample=True)
        self.assertEqual(saved["status"], "saved")
        self.assertTrue(saved["weak_signal"])
        self.assertEqual((len(saved["features"]), len(saved["features"][0])), (100, 2))
        self.assertEqual(data.scan_dataset_v2(self.root)[8].count, 1)
        with self.assertRaises(data.DatasetError):
            data.save_attempt(self.root, 8, saved, save_sample=True)
        self.assertEqual(data.scan_dataset_v2(self.root)[8].count, 1)

    def test_saved_raw_snapshot_does_not_change_for_unsaved_retries(self):
        saved = data.save_attempt(self.root, 0, attempt(), save_sample=True)
        snapshot = data.validate_dataset(self.root)["raw_snapshot"]
        preview = data.save_attempt(self.root, 0, attempt(frames=frames(20, .08)))
        self.assertEqual(data.validate_dataset(self.root)["raw_snapshot"], snapshot)
        self.assertEqual([a["id"] for a in data.load_attempts(self.root, 0)], [saved["id"], preview["id"]])
        self.assertEqual(data.validate_dataset(self.root)["counts"]["0"], 1)

    def test_csv_and_saved_raw_external_edits_block_training(self):
        saved = data.save_attempt(self.root, 0, attempt(), save_sample=True)
        csv_path = self.root / "0.csv"
        before = csv_path.read_bytes()
        csv_path.write_bytes(before + before)
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root)
        csv_path.write_bytes(before)
        meta = json.loads((self.root / data.META_REL).read_text())
        raw = self.root / meta["entries"][0]["path"]
        raw.write_bytes(raw.read_bytes() + b" ")
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root)
        self.assertEqual(saved["row"], 1)

    def test_incomplete_commit_has_no_accepted_count_and_blocks_next_write(self):
        data.ensure_dataset(self.root)
        real_atomic = data._atomic

        def fail_csv(path, content):
            if path.suffix == ".csv":
                raise PermissionError("simulated disk failure")
            real_atomic(path, content)

        with patch.object(data, "_atomic", side_effect=fail_csv):
            with self.assertRaises(PermissionError):
                data.save_attempt(self.root, 0, attempt(), save_sample=True)
        self.assertTrue((self.root / data.PENDING_REL).exists())
        self.assertFalse((self.root / "0.csv").exists())
        self.assertEqual(data.scan_dataset_v2(self.root)[0].count, 0)
        self.assertIsNotNone(data.scan_dataset_v2(self.root)[0].error)
        self.assertEqual(len(list((self.root / data.BASE_REL / "attempts/0").glob("*.json"))), 1)
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root)
        with self.assertRaises(data.DatasetError):
            data.save_attempt(self.root, 0, attempt(), save_sample=True)

    def test_external_edit_during_commit_is_preserved(self):
        data.save_attempt(self.root, 0, attempt(), save_sample=True)
        path = self.root / "0.csv"
        external = path.read_bytes() + b"user edit\n"
        real_atomic = data._atomic

        def edit_after_raw(target, content):
            real_atomic(target, content)
            if "attempts" in target.parts:
                path.write_bytes(external)

        with patch.object(data, "_atomic", side_effect=edit_after_raw):
            with self.assertRaises(data.DatasetError):
                data.save_attempt(self.root, 0, attempt(), save_sample=True)
        self.assertEqual(path.read_bytes(), external)
        self.assertTrue((self.root / data.PENDING_REL).exists())

    def test_rejected_or_interrupted_attempts_never_become_training_rows(self):
        for status in ("rejected", "interrupted"):
            with self.subTest(status=status):
                retained = data.save_attempt(self.root, 4, attempt(status=status, reason="seq gap"))
                with self.assertRaises(data.DatasetError):
                    data.save_attempt(self.root, 4, retained, save_sample=True)
        self.assertEqual(len(data.load_attempts(self.root, 4)), 2)
        self.assertFalse((self.root / "4.csv").exists())

    def test_modified_preview_frames_cannot_replace_original_evidence(self):
        retained = data.save_attempt(self.root, 1, attempt())
        changed = {**retained, "frames": frames(40, .08)}
        with self.assertRaises(data.DatasetError):
            data.save_attempt(self.root, 1, changed, save_sample=True)
        self.assertEqual(data.load_attempts(self.root, 1), [retained])

    def test_simultaneous_writers_get_two_distinct_rows_without_loss(self):
        data.ensure_dataset(self.root)
        errors, results = [], []
        barrier = threading.Barrier(2)

        def worker(strength):
            try:
                barrier.wait()
                results.append(data.save_attempt(self.root, 3, attempt(frames=frames(40, strength)), save_sample=True))
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=worker, args=(strength,)) for strength in (.02, .07)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(sorted(record["row"] for record in results), [1, 2])
        self.assertEqual(data.validate_dataset(self.root)["counts"]["3"], 2)

    def test_incompatible_profile_and_missing_classes_are_rejected(self):
        data.save_attempt(self.root, 0, attempt(), save_sample=True)
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root, require_complete=True)
        path = self.root / data.META_REL
        metadata = json.loads(path.read_text())
        metadata["preprocess_hash"] = "wrong"
        path.write_text(json.dumps(metadata))
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root)

    def test_cached_semantics_reuse_same_verified_content_but_recheck_new_raw_digest(self):
        data.save_attempt(self.root, 0, attempt(), save_sample=True)
        with data._SEMANTIC_CACHE_LOCK:
            data._SEMANTIC_CACHE.clear()
        real_preprocess = data.preprocess
        with patch.object(data, "preprocess", wraps=real_preprocess) as preprocess:
            self.assertEqual(data.validate_dataset(self.root)["counts"]["0"], 1)
            self.assertEqual(preprocess.call_count, 1)
            self.assertEqual(data.validate_dataset(self.root)["counts"]["0"], 1)
            self.assertEqual(preprocess.call_count, 1)
            metadata_path = self.root / data.META_REL
            metadata = json.loads(metadata_path.read_text())
            raw_path = self.root / metadata["entries"][0]["path"]
            changed = json.loads(raw_path.read_text())
            changed["frames"][4]["seq"] += 2
            raw_bytes = json.dumps(changed).encode()
            raw_path.write_bytes(raw_bytes)
            # Even when metadata legitimately names new raw bytes, the old
            # successful result must not let a sequence discontinuity pass.
            metadata["entries"][0]["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
            metadata_path.write_text(json.dumps(metadata))
            with self.assertRaises(data.DatasetError):
                data.validate_dataset(self.root)
            self.assertEqual(preprocess.call_count, 2)

    def test_warm_semantic_cache_still_hashes_csv_and_raw_and_copies_results(self):
        saved = data.save_attempt(self.root, 0, attempt(), save_sample=True)
        data.validate_dataset(self.root)
        saved["features"][0][0] = 999
        self.assertEqual(data.validate_dataset(self.root)["counts"]["0"], 1)
        metadata = json.loads((self.root / data.META_REL).read_text())
        raw_path = self.root / metadata["entries"][0]["path"]
        before = raw_path.read_bytes()
        raw_path.write_bytes(before + b" ")
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root)
        raw_path.write_bytes(before)
        csv_path = self.root / "0.csv"
        csv_path.write_bytes(csv_path.read_bytes().replace(b"0.0", b"9.0", 1))
        with self.assertRaises(data.DatasetError):
            data.validate_dataset(self.root)

    def test_semantic_cache_is_bounded_and_evicted_entries_are_revalidated(self):
        with data._SEMANTIC_CACHE_LOCK:
            data._SEMANTIC_CACHE.clear()
        with patch.object(data, "_SEMANTIC_CACHE_LIMIT", 2):
            for gesture in range(3):
                data.save_attempt(self.root, gesture, attempt(), save_sample=True)
            with data._SEMANTIC_CACHE_LOCK:
                self.assertLessEqual(len(data._SEMANTIC_CACHE), 2)
            with patch.object(data, "preprocess", wraps=data.preprocess) as preprocess:
                result = data.validate_dataset(self.root)
                self.assertEqual(sum(result["counts"].values()), 3)
                self.assertGreater(preprocess.call_count, 0)
                with data._SEMANTIC_CACHE_LOCK:
                    self.assertLessEqual(len(data._SEMANTIC_CACHE), 2)


if __name__ == "__main__":
    unittest.main()
