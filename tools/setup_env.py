#!/usr/bin/env python3
"""Prepare a project-local training environment, without changing system Python."""
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    folder = Path(__file__).resolve().parents[1]
    environment = folder / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = folder.parent / "2.TensorFlow/requirements.txt"
    print("请在有互联网连接时准备依赖；此操作不会连接魔杖。", flush=True)
    print(f"训练环境：{environment}", flush=True)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(environment)], check=True)
    if uv := shutil.which("uv"):
        command = [uv, "pip", "install", "--python", str(python), "-r", str(requirements)]
    else:
        bootstrap = subprocess.run([str(python), "-m", "ensurepip", "--upgrade"], check=False)
        if bootstrap.returncode:
            print("当前系统缺少 venv 的 pip 引导组件。请安装 python3-venv 或 uv 后重试。", file=sys.stderr)
            return 1
        command = [str(python), "-m", "pip", "install", "-r", str(requirements)]
    subprocess.run(command, check=True)
    subprocess.run([str(python), "-c", "import tensorflow as tf, sklearn; "
                    "print('TensorFlow:',tf.__version__); print('scikit-learn:',sklearn.__version__)"], check=True)
    print(f"准备完成。启动：python3 {folder / 'main.py'}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"依赖准备未完成：{error}")
