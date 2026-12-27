"""User storage and paths for source checkouts and the Windows ZIP."""
import os
from pathlib import Path
import sys


TOOL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOL_DIR.parent.parent
BUNDLE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else None


def app_data():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "MugglesWand"


DATA_ROOT = app_data() / "my-gesture-data" if os.name == "nt" else PROJECT_ROOT / "my-gesture-data"
RESOURCE_PROJECT = BUNDLE / "project" if BUNDLE else PROJECT_ROOT
CONSOLE_SCRIPTS = RESOURCE_PROJECT / "3.Software/4.GestureTrainer" if BUNDLE else TOOL_DIR
FIRMWARE_DIR = RESOURCE_PROJECT / "2.Firmware/MugglesWand-src"
TRAIN_SCRIPT = (CONSOLE_SCRIPTS / "train_offline.py" if BUNDLE
                else PROJECT_ROOT / "3.Software/2.TensorFlow/train.py")
DEFAULT_ORIGINAL_DIR = RESOURCE_PROJECT / "3.Software/1.OriginalData/13分类手势数据集"


def round_directory(value):
    directory = Path(value).expanduser().resolve()
    if BUNDLE and not directory.is_relative_to(DATA_ROOT.resolve()):
        raise ValueError(f"请选择本机应用数据中的手势目录：{DATA_ROOT}")
    return directory


def bundled_python():
    python = BUNDLE / "python/python.exe"
    if not python.is_file():
        raise RuntimeError("离线训练解释器缺失。请重新解压完整的 Windows ZIP。")
    return python


def python_environment():
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env.update(PYTHONUNBUFFERED="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="-1")
    return env
