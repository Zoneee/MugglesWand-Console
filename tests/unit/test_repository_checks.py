"""The local gates fail when a suite cannot load or imports retreat to shims."""
import ast
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from release import check_console, check_imports


class RepositoryChecks(unittest.TestCase):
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
