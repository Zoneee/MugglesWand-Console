"""Check the modules actually used by the extracted runtime in the internal probe."""
import ctypes
from ctypes import wintypes
from hashlib import file_digest
import json
from pathlib import Path
import sys

import tensorflow as tf


directory = Path(sys.executable).parent
expected = json.loads(Path(sys.argv[1]).read_bytes())["files"]
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
kernel.GetModuleHandleW.restype = wintypes.HMODULE
kernel.GetModuleFileNameW.argtypes = (wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD)
kernel.GetModuleFileNameW.restype = wintypes.DWORD

for name, record in expected.items():
    file = directory / name
    with file.open("rb") as handle:
        if file_digest(handle, "sha256").hexdigest() != record["sha256"]:
            raise ValueError(f"Extracted REDIST differs from runner source: {name}")
    module = kernel.GetModuleHandleW(name)
    loaded_by_import = bool(module)
    if not module:
        explicit = ctypes.WinDLL(str(file))
        module = explicit._handle
    buffer = ctypes.create_unicode_buffer(32768)
    if not kernel.GetModuleFileNameW(module, buffer, len(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())
    if Path(buffer.value).resolve() != file.resolve():
        raise ValueError(f"{name} resolved outside the extracted app directory: {buffer.value}")
    print(json.dumps({"app_local_dll": name, "loaded_by_import": loaded_by_import,
                      "sha256": record["sha256"]}), flush=True)

if tf.__version__ != "2.18.1" or int(tf.constant([8, 13]).numpy().sum()) != 21:
    raise ValueError("Extracted TensorFlow CPU runtime did not pass its smoke computation")
print("Extracted app-local TensorFlow CPU load passed", flush=True)
