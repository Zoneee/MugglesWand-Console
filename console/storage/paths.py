"""User storage and paths for source checkouts and the Windows ZIP."""
import os
import sys
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = TOOL_DIR.parent.parent
BUNDLE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else None
if BUNDLE and BUNDLE.name == "program":
    BUNDLE = BUNDLE.parent


def app_data() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "MugglesWand"


DATA_ROOT = app_data() / "my-gesture-data" if os.name == "nt" else PROJECT_ROOT / "my-gesture-data"
RESOURCE_PROJECT = BUNDLE / "project" if BUNDLE else PROJECT_ROOT
CONSOLE_SCRIPTS = RESOURCE_PROJECT / "3.Software/4.GestureTrainer" if BUNDLE else TOOL_DIR
USER_GUIDE = CONSOLE_SCRIPTS / "docs/user-guide.html"
FIRMWARE_DIR = RESOURCE_PROJECT / "2.Firmware/MugglesWand-src"
TRAIN_SCRIPT = (CONSOLE_SCRIPTS / "train_offline.py" if BUNDLE
                else PROJECT_ROOT / "3.Software/2.TensorFlow/train.py")
DEFAULT_ORIGINAL_DIR = RESOURCE_PROJECT / "3.Software/1.OriginalData/13分类手势数据集"


def round_directory(value: str | Path) -> Path:
    directory = Path(value).expanduser().resolve()
    if BUNDLE and not directory.is_relative_to(DATA_ROOT.resolve()):
        raise ValueError(f"请选择本机应用数据中的手势目录：{DATA_ROOT}")
    return directory


def python_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env.update(PYTHONUNBUFFERED="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="-1")
    return env


def python_script(python: str | Path, script: str | Path) -> list[str]:
    command = [str(python), "-X", "utf8", "-B", "-u"]
    if BUNDLE:
        # The embedded interpreter uses an isolated _pth. Add the specific
        # Console script directory without using global Python configuration.
        launch = ("import os,runpy,sys; sys.argv=sys.argv[1:]; "
                  "sys.path.insert(0,os.path.dirname(sys.argv[0])); "
                  "runpy.run_path(sys.argv[0],run_name='__main__')")
        return [*command, "-c", launch, str(script)]
    return [*command, str(script)]
