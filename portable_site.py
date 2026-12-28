"""Restore the script import path for children launched from the isolated PIO core."""
import os
from pathlib import Path
import sys


def configure_package_script():
    core = os.environ.get("PLATFORMIO_CORE_DIR")
    if not core or not sys.argv:
        return
    script = Path(sys.argv[0])
    packages = Path(core) / "packages"
    if script.is_absolute() and script.parent.resolve().is_relative_to(packages.resolve()):
        # python312._pth omits the running script's directory, which esptool needs.
        sys.path.insert(0, str(script.parent))


configure_package_script()
