"""Commands and environment for isolated CPU training and inference."""
import os
from pathlib import Path

from console.storage.paths import CONSOLE_SCRIPTS


def python_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env.update(PYTHONUNBUFFERED="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="-1")
    return env


def python_script(python: str | Path, script: Path) -> list[str]:
    return [str(python), "-X", "utf8", "-B", "-u", str(script)]


def python_module(python: str | Path, module: str) -> list[str]:
    # The Windows embedded interpreter ignores PYTHONPATH through its _pth.
    # Supply the absolute package root explicitly on every platform.
    launch = (
        "import runpy,sys; "
        "sys.path.insert(0,sys.argv.pop(1)); "
        "runpy.run_module(sys.argv.pop(1),run_name='__main__',alter_sys=True)"
    )
    return [str(python), "-P", "-X", "utf8", "-B", "-u", "-c", launch, str(CONSOLE_SCRIPTS), module]
