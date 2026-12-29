"""The seven-page Console against a memory-only device and a temporary profile."""
import gc
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest


from console.ui.pages.control_center import GestureApp
from tests.fixtures.device import Sim44


class CenterFixture(unittest.TestCase):
    def setUp(self):
        gc.collect()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        self.fake = Sim44()
        self.app = GestureApp(
            self.root, storage=self.tmp / "cfg", history_path=self.tmp / "history.json",
            client_factory=lambda _: self.fake, directory=self.tmp / "round",
        )
        self.addCleanup(self.close)
        self.root.geometry("1150x850+10000+10000")
        self.root.deiconify()
        self.pump()

    def close(self):
        self.app._destroy()
        self.assertEqual(self.errors, [])
        self.app = None
        self.root = None
        gc.collect()

    def pump(self, ok=lambda: True):
        deadline = time.monotonic() + 10
        self.root.update()
        while not ok() and time.monotonic() < deadline and not self.errors:
            self.root.update()
            time.sleep(0.02)
        self.root.update()
        self.assertEqual(self.errors, [])
        self.assertTrue(ok(), self.app.effects_status.get())

    def read(self):
        self.app._read_bindings()
        self.pump(lambda: not self.app._device_job_active and self.app.draft and self.app.runtime.info)
