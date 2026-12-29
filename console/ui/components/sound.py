"""Brief non-blocking feedback; audio failure never stops a capture."""
from __future__ import annotations

import array
import math
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path


class FeedbackSound:
    def __init__(self):
        self.player = shutil.which("paplay") or shutil.which("aplay")
        self.directory = None
        self.process = None
        self.files = {}
        try:
            self.directory = tempfile.TemporaryDirectory(prefix="wand-feedback-")
            self._make_sounds()
        except OSError:
            self.player = None

    def _make_sounds(self):
        for name, notes in {"success": [(660, .07), (990, .10)],
                            "retry": [(440, .09), (0, .07), (440, .09)]}.items():
            path = Path(self.directory.name) / f"{name}.wav"
            samples = array.array("h")
            rate = 22050
            for frequency, duration in notes:
                length = int(rate * duration)
                for i in range(length):
                    envelope = min(1.0, i / 200, (length - i) / 200)
                    samples.append(int(2600 * envelope * math.sin(2 * math.pi * frequency * i / rate)))
            if __import__("sys").byteorder != "little":
                samples.byteswap()
            with wave.open(str(path), "wb") as stream:
                stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                stream.writeframes(samples.tobytes())
            self.files[name] = path

    def play(self, kind: str) -> None:
        if not self.player or kind not in self.files:
            return
        if self.process is not None and self.process.poll() is None:
            return
        try:
            self.process = subprocess.Popen([self.player, str(self.files[kind])],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.player = None

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.directory is not None:
            self.directory.cleanup()
