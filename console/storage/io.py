"""File operations shared by the Console's local stores."""
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def file_lock(path: Path, *, exclusive: bool):
    with path.open("a+b" if exclusive else "rb") as handle:
        descriptor = handle.fileno()
        if os.name == "nt":
            # The CRT uses an exclusive byte lock for both readers and writers.
            # Lock byte zero even for existing empty round.lock files.
            handle.seek(0)
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)


def sync_directory(path: Path) -> None:
    # Windows does not expose POSIX directory fsync through os.open/os.fsync.
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".commit-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic_json(path: Path, content: object) -> None:
    encoded = json.dumps(content, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    atomic_write(path, encoded.encode("utf-8"))
