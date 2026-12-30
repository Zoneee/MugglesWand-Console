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
def file_lock(path: Path, *, exclusive: bool, blocking: bool = True):
    with path.open("a+b" if exclusive else "rb") as handle:
        descriptor = handle.fileno()
        if os.name == "nt":
            # The CRT uses an exclusive byte lock for both readers and writers.
            # Lock byte zero even for existing empty round.lock files.
            handle.seek(0)
            msvcrt.locking(descriptor, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(descriptor, operation if blocking else operation | fcntl.LOCK_NB)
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


def sorted_json_bytes(content: object, *, ascii_only: bool = False) -> bytes:
    """Compact, sorted UTF-8 for content identities."""
    return json.dumps(content, ensure_ascii=ascii_only, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def json_document(content: object, *, sort_keys: bool = False, newline: str = "\n") -> bytes:
    """An indented UTF-8 document, including the historical final newline."""
    text = json.dumps(content, ensure_ascii=False, sort_keys=sort_keys, indent=2, allow_nan=False)
    return (text.replace("\n", newline) + newline).encode("utf-8")


def atomic_json(path: Path, content: object, *, newline: str = "\n") -> None:
    atomic_write(path, json_document(content, newline=newline))
