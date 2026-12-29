"""The local gates fail when a suite cannot load or imports retreat to shims."""
import ast
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from release import check_console, check_imports


class RepositoryChecks(unittest.TestCase):
    def test_companion_import_failure_only_blocks_selected_matrix(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "tests"
            directory.mkdir()
            (directory / "test_training.py").touch()
            loader = unittest.TestLoader()
            loader.errors.append("companion dependency absent")
            with (patch.object(check_console, "ROOT", root),
                  patch.object(check_console.unittest, "TestLoader", return_value=loader) as make_loader):
                self.assertEqual(check_console.collect(directory).countTestCases(), 0)
                make_loader.assert_not_called()
                with self.assertRaisesRegex(RuntimeError, "tests.test_training.*\n.*companion dependency absent"):
                    check_console.collect(directory, with_companion=True)

    def test_duplicate_selected_ids_fail_collection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "tests"
            directory.mkdir()
            for name in ("test_first.py", "test_second.py"):
                (directory / name).touch()
            with (patch.object(check_console, "ROOT", root),
                  patch.object(unittest.TestLoader, "loadTestsFromName",
                               side_effect=lambda _: unittest.TestSuite([RepositoryChecks(
                                   "test_duplicate_selected_ids_fail_collection")]))):
                with self.assertRaisesRegex(RuntimeError, "Duplicate selected test ID.*test_first.*test_second"):
                    check_console.collect(directory)

    def test_collect_mode_rejects_a_module_that_cannot_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "tests"
            directory.mkdir()
            (directory / "test_missing_dependency.py").touch()
            loader = unittest.TestLoader()
            loader.errors.append("missing test dependency")
            with (patch.object(check_console, "ROOT", root),
                  patch.object(check_console.unittest, "TestLoader", return_value=loader),
                  patch.object(sys, "argv", ["check_console.py", "--collect"]),
                  patch.object(sys, "path", sys.path.copy()),
                  patch.object(sys, "stderr") as stderr):
                self.assertEqual(check_console.main(), 1)
                self.assertIn("missing test dependency", str(stderr.write.call_args_list))

    def test_retired_imports_include_lazy_imports_and_patch_targets(self):
        syntax = ast.parse("\n".join((
            'def action():',
            '    from console.capture import capture_v2',
            '    patch("gui_v4.GestureApp")',
            '    import_module("workflow")',
            '    state = "capture"',
        )))
        self.assertEqual(list(check_imports.retired_imports(syntax, "console.app")), [
            (2, "console.capture.capture_v2"),
            (3, "gui_v4.GestureApp"),
            (4, "workflow"),
        ])

    def test_import_cycle_reports_every_link(self):
        self.assertEqual(check_imports.detect_cycles({
            "a": {"b"}, "b": {"c"}, "c": {"a"},
        }), ["a -> b -> c -> a"])
