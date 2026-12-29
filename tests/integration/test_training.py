"""Behaviour tests for data validation and small-data training preparation.

These run with standard Python, without importing TensorFlow or NumPy.
"""
from __future__ import annotations

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
import csv
import hashlib
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[3] / "2.TensorFlow" / "train.py"
SPEC = importlib.util.spec_from_file_location("wand_training_for_tests", SCRIPT)
training = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = training
SPEC.loader.exec_module(training)


def write_samples(directory: Path, label: int, count: int = 5) -> Path:
    path = directory / f"{label}.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        for sample in range(count):
            writer.writerow([label] + [sample * 1000 + column for column in range(200)])
    return path


class DatasetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def test_thirteen_classes_read_exact_features_labels_counts_and_hashes(self):
        for label in range(13):
            write_samples(self.directory, label)
        dataset = training.load_dataset(self.directory, classes=13)
        self.assertEqual(dataset.classes, 13)
        self.assertEqual(dataset.directory, self.directory.resolve())
        self.assertEqual(dataset.counts, {str(label): 5 for label in range(13)})
        self.assertEqual(dataset.labels, [label for label in range(13) for _ in range(5)])
        self.assertEqual(len(dataset.samples), 65)
        self.assertEqual(dataset.samples[0], [[float(index), float(index + 1)]
                                             for index in range(0, 200, 2)])
        self.assertEqual(dataset.samples[1][0], [1000.0, 1001.0])
        for label in range(13):
            filename = f"{label}.csv"
            self.assertEqual(dataset.sha256[filename],
                             hashlib.sha256((self.directory / filename).read_bytes()).hexdigest())
        training.assert_dataset_unchanged(dataset)

    def test_legacy_dynamic_classes_and_minimum_three_samples(self):
        write_samples(self.directory, 0, 3)
        write_samples(self.directory, 1, 3)
        dataset = training.load_dataset(self.directory)
        self.assertEqual(dataset.classes, 2)
        self.assertEqual(dataset.counts, {"0": 3, "1": 3})

    def test_missing_extra_and_noncanonical_files_are_rejected(self):
        write_samples(self.directory, 0)
        with self.assertRaisesRegex(training.DatasetError, "缺少.*1.csv"):
            training.load_dataset(self.directory, classes=2)
        write_samples(self.directory, 1)
        (self.directory / "notes.csv").write_text("anything", encoding="utf-8")
        with self.assertRaisesRegex(training.DatasetError, "多余.*notes.csv"):
            training.load_dataset(self.directory, classes=2)
        (self.directory / "notes.csv").unlink()
        (self.directory / "1.csv").rename(self.directory / "01.csv")
        with self.assertRaisesRegex(training.DatasetError, "编号不规范.*01.csv"):
            training.load_dataset(self.directory)

    def test_empty_and_insufficient_files_are_not_training_data(self):
        for count in (0, 1, 2):
            with self.subTest(count=count):
                write_samples(self.directory, 0, count)
                with self.assertRaisesRegex(training.DatasetError, f"只有 {count} 条"):
                    training.load_dataset(self.directory)

    def test_malformed_rows_report_file_and_line_and_never_skip_silently(self):
        valid = ["0"] + ["1"] * 200
        cases = [
            (valid[:-1], "201 列"),
            (valid + ["1"], "201 列"),
            (["1"] + valid[1:], "标签为 1"),
            (["0.0"] + valid[1:], "标签必须是整数"),
            (["0", "not-a-number"] + valid[2:], "非数字"),
            (["0", "NaN"] + valid[2:], "NaN 或无穷"),
            (["0", "inf"] + valid[2:], "NaN 或无穷"),
            (["0", "-inf"] + valid[2:], "NaN 或无穷"),
            ([], "201 列"),
        ]
        for bad_row, reason in cases:
            with self.subTest(reason=reason, bad_row=bad_row[:2]):
                with (self.directory / "0.csv").open("w", newline="", encoding="utf-8") as handle:
                    csv.writer(handle).writerows([valid, bad_row, valid])
                with self.assertRaisesRegex(training.DatasetError, f"0.csv 第 2 行.*{reason}"):
                    training.load_dataset(self.directory)

    def test_invalid_csv_quoting_is_rejected(self):
        (self.directory / "0.csv").write_text('0,"unterminated', encoding="utf-8")
        with self.assertRaisesRegex(training.DatasetError, "0.csv.*CSV 格式错误"):
            training.load_dataset(self.directory)

    def test_snapshot_detects_changed_added_and_deleted_data(self):
        source = write_samples(self.directory, 0)
        dataset = training.load_dataset(self.directory)
        original = source.read_bytes()
        source.write_bytes(original.replace(b"1000", b"1001", 1))
        with self.assertRaisesRegex(training.DatasetError, "0.csv 已发生变化"):
            training.assert_dataset_unchanged(dataset)
        source.write_bytes(original)
        training.assert_dataset_unchanged(dataset)
        extra = write_samples(self.directory, 1)
        with self.assertRaises(training.DatasetError):
            training.assert_dataset_unchanged(dataset)
        extra.unlink()
        source.unlink()
        with self.assertRaises(training.DatasetError):
            training.assert_dataset_unchanged(dataset)


class SplitTests(unittest.TestCase):
    def assert_complete_disjoint_split(self, labels, partitions):
        combined = [index for indices in partitions.values() for index in indices]
        self.assertEqual(sorted(combined), list(range(len(labels))))
        self.assertEqual(len(combined), len(set(combined)))
        for indices in partitions.values():
            self.assertEqual({labels[index] for index in indices}, set(labels))

    def test_five_samples_per_class_produce_39_13_13_with_every_class_present(self):
        labels = [label for label in range(13) for _ in range(5)]
        partitions = training.split_indices(labels)
        self.assert_complete_disjoint_split(labels, partitions)
        self.assertEqual({key: len(value) for key, value in partitions.items()},
                         {"train": 39, "validation": 13, "test": 13})
        self.assertEqual(Counter(labels[index] for index in partitions["train"]),
                         Counter({label: 3 for label in range(13)}))

    def test_uneven_counts_keep_every_class_and_do_not_lose_samples(self):
        labels = [label for label, count in enumerate((3, 4, 5, 9, 10, 120)) for _ in range(count)]
        partitions = training.split_indices(labels)
        self.assert_complete_disjoint_split(labels, partitions)
        self.assertEqual(Counter(labels[index] for index in partitions["test"]),
                         Counter({0: 1, 1: 1, 2: 1, 3: 1, 4: 2, 5: 24}))
        self.assertEqual(Counter(labels[index] for index in partitions["validation"]),
                         Counter({0: 1, 1: 1, 2: 1, 3: 1, 4: 2, 5: 24}))

    def test_seed_is_repeatable_and_changes_which_examples_are_held_out(self):
        labels = [label for label in range(13) for _ in range(10)]
        first = training.split_indices(labels, seed=42)
        self.assertEqual(first, training.split_indices(labels, seed=42))
        different = training.split_indices(labels, seed=43)
        self.assertNotEqual(set(first["test"]), set(different["test"]))
        self.assert_complete_disjoint_split(labels, different)

    def test_missing_training_population_and_rare_classes_fail(self):
        with self.assertRaises(training.DatasetError):
            training.split_indices([])
        with self.assertRaisesRegex(training.DatasetError, "手势 1 只有 2 条"):
            training.split_indices([0] * 5 + [1] * 2)


class PublicationAndCliTests(unittest.TestCase):
    def test_failed_attempt_invalidates_previous_completion_before_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            output = directory / "output"
            output.mkdir()
            manifest = output / training.RESULT_FILENAME
            manifest.write_text('{"status":"complete"}', encoding="utf-8")
            model = output / training.MODEL_FILENAME
            model.write_bytes(b"old model retained, but no longer marked complete")
            with redirect_stdout(io.StringIO()), self.assertRaises(training.DatasetError):
                training.train(directory, output, classes=13)
            self.assertFalse(manifest.exists())
            self.assertEqual(model.read_bytes(), b"old model retained, but no longer marked complete")

    def test_atomic_write_failure_preserves_previous_file_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            output = directory / "result.json"
            output.write_bytes(b"previous")
            with patch.object(training.os, "replace", side_effect=OSError("disk error")):
                with self.assertRaisesRegex(OSError, "disk error"):
                    training._atomic_write(output, b"new")
            self.assertEqual(output.read_bytes(), b"previous")
            self.assertEqual(list(directory.iterdir()), [output])
            training._atomic_write(output, b"new")
            self.assertEqual(output.read_bytes(), b"new")

    def test_help_runs_with_site_packages_disabled(self):
        completed = subprocess.run([sys.executable, "-S", str(SCRIPT), "--help"],
                                   text=True, capture_output=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--data-dir", completed.stdout)
        self.assertIn("--classes", completed.stdout)
        self.assertIn("--epochs", completed.stdout)

    def test_legacy_cli_reports_bad_dataset_with_nonzero_exit_without_dependencies(self):
        with tempfile.TemporaryDirectory() as temporary:
            completed = subprocess.run([sys.executable, "-S", str(SCRIPT)], cwd=temporary,
                                       text=True, capture_output=True, timeout=10)
            self.assertEqual(completed.returncode, 1)
            self.assertIn("没有 CSV 文件", completed.stdout)
            self.assertFalse((Path(temporary) / training.RESULT_FILENAME).exists())

    def test_main_reports_validation_failure_as_exit_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = training.main(["--data-dir", temporary, "--classes", "13"])
            self.assertEqual(code, 1)


class VersionTwoTrainingTests(unittest.TestCase):
    def test_unmarked_legacy_dataset_is_still_readable(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            write_samples(directory, 0)
            self.assertIsNone(training.load_v2_metadata(directory))
            training.assert_v2_unchanged(directory, None)

    def test_incomplete_v2_commit_never_falls_back_to_legacy(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            pending = directory / ".gesture-trainer/v2/pending.json"
            pending.parent.mkdir(parents=True)
            pending.write_text("{}", encoding="utf-8")
            write_samples(directory, 0)
            with self.assertRaisesRegex(training.DatasetError, "未完成"):
                training.load_v2_metadata(directory)

    def test_complete_v2_snapshot_tracks_saved_data_but_ignores_preview_only_attempts(self):
        tool = SCRIPT.parent.parent / "4.GestureTrainer"
        if str(tool) not in sys.path:
            sys.path.insert(0, str(tool))
        from console.storage import legacy_dataset as dataset_v2
        from console.capture import raw_preprocessing as preprocessing
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            raw = [dict(stream_id="fixture", seq=index, t_us=index * 10000,
                        gx=0.25 + index * 0.01, gz=-0.3, flags=0, dropped=0)
                   for index in range(25)]
            for label in range(13):
                for _ in range(3):
                    dataset_v2.save_attempt(directory, label, {"mode": "manual", "frames": raw}, save_sample=True)
            metadata = training.load_v2_metadata(directory)
            self.assertEqual(metadata["dataset_version"], 2)
            self.assertEqual(metadata["capture_protocol"], 2)
            self.assertEqual(metadata["preprocess_id"], preprocessing.PROFILE_ID)
            self.assertEqual(metadata["preprocess_hash"], preprocessing.PROFILE_HASH)
            self.assertEqual(metadata["preprocess_profile"], preprocessing.PROFILE)
            dataset = training.load_dataset(directory, classes=13)
            self.assertEqual(metadata["dataset_sha256"], dataset.sha256)
            self.assertEqual(metadata["counts"], dataset.counts)
            training.assert_v2_unchanged(directory, metadata)
            dataset_v2.save_attempt(directory, 0, {"mode": "manual", "status": "preview", "frames": raw})
            training.assert_v2_unchanged(directory, metadata)
            dataset_v2.save_attempt(directory, 0, {"mode": "manual", "frames": raw}, save_sample=True)
            with self.assertRaisesRegex(training.DatasetError, "原始轨迹"):
                training.assert_v2_unchanged(directory, metadata)


class RecipeEvaluationTests(unittest.TestCase):
    def test_class_balanced_loss_gives_small_personal_class_equal_total_weight(self):
        labels = [0] * 3 + [1] * 72
        weights = training.class_balanced_weights(labels)
        self.assertAlmostEqual(sum(weights[:3]), sum(weights[3:]))
        self.assertAlmostEqual(sum(weights), len(labels))
        self.assertGreater(weights[0], weights[-1])

    def test_trigger_report_separates_wrong_actions_from_rejections(self):
        scores = [[0.8, 0.1, 0.05, 0.05], [0.7, 0.1, 0.1, 0.1],
                  [0.2, 0.2, 0.4, 0.2], [0.5, 0.2, 0.2, 0.1]]
        report = training.classification_report([0, 1, 2, 3], scores,
                                                ["personal", "personal", "default", "default"], classes=4)
        self.assertEqual((report["argmax_correct"], report["correct_trigger"], report["wrong_trigger"], report["rejected"]), (2, 1, 1, 2))
        self.assertEqual(report["per_class"]["2"]["argmax_correct"], 1)
        self.assertEqual(report["per_class"]["2"]["rejected"], 1)
        self.assertEqual(report["by_source"]["personal"]["wrong_trigger"], 1)
        self.assertEqual(report["by_source"]["default"]["rejected"], 2)
        self.assertEqual(report["macro_accuracy"], 0.5)

    def test_absent_test_class_is_unmeasured_not_false_zero_accuracy(self):
        report = training.classification_report([0], [[.8, .2]], ["personal"], classes=2)
        self.assertIsNone(report["per_class"]["1"]["accuracy"])
        self.assertEqual(report["classes_tested"], 1)


if __name__ == "__main__":
    unittest.main()
