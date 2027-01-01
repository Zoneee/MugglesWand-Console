"""Source regression for the scenario dispatched inside the extracted Windows GUI."""
import tkinter as tk

from console.app.windows_template_probe import exercise_templates
from console.ui.pages.control_center import GestureApp
from tests.fixtures.center import CenterFixture


class WindowsTemplateProbeTests(CenterFixture):
    def test_offline_prepare_and_restore_with_fresh_tk_application(self):
        profile = self.tmp / "cfg"
        prepared = {}
        for step, ready in exercise_templates(self.app, profile, prepared, "prepare"):
            with self.subTest(phase="prepare", step=step):
                self.pump(ready)
        self.assertEqual(prepared["actual_match"], {"reason": "ambiguous_slots", "slot": None,
                                                    "candidates": [(0, 100.0), (1, 100.0)]})
        self.assertTrue(prepared["bindings_unchanged"])
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.fake.writes)

        self.app._destroy()
        self.root = tk.Tk()
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.app = GestureApp(self.root, storage=profile, history_path=self.tmp / "history.json",
                              directory=self.tmp / "round", client_factory=lambda _: self.fake)
        restored = {}
        for step, ready in exercise_templates(self.app, profile, restored, "restore"):
            with self.subTest(phase="restore", step=step):
                self.pump(ready)
        self.assertEqual(restored["restored_id"], prepared["template_id"])
        self.assertTrue(restored["original_inputs_unchanged"])
        self.assertTrue(restored["other_templates_unchanged"])
        self.assertTrue(restored["bindings_unchanged"])
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.fake.writes)
