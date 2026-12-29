"""Replay an optional local trace without publishing raw frames or filenames."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def interrupted_trace(case):
    # This regression has ten runs of valid frames and nine interrupted lines.
    source = os.environ.get("WAND_LEGACY_TEST_LOG")
    if source:
        return Path(source)
    folder = TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    path = Path(folder.name) / "capture-0-fixture.log"
    runs = [b"0.1,-0.1,1\n" * 767 for _ in range(10)]
    path.write_bytes(b"[IMU] started\n" + b"0.2,-0.1,2\n" + b"0.1broken,1,2\n".join(runs))
    return path
