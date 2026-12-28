"""Present Windows GCC with short ASCII paths for a temporary build."""
from contextlib import contextmanager
import os
from pathlib import Path
import string
import subprocess


@contextmanager
def compiler_workspace(directory):
    if os.name != "nt":
        yield directory
        return

    subst = Path(os.environ["SystemRoot"]) / "System32/subst.exe"
    used = {drive[0].upper() for drive in os.listdrives()}
    for letter in reversed(string.ascii_uppercase[3:]):
        if letter in used:
            continue
        drive = letter + ":"
        options = {"creationflags": subprocess.CREATE_NO_WINDOW, "capture_output": True}
        result = subprocess.run([str(subst), drive, str(directory)], **options)
        if result.returncode:
            continue
        try:
            shortcut = Path(drive + "\\")
            if not shortcut.samefile(directory):
                raise OSError(f"编译盘符 {drive} 没有指向本次的临时构建目录。")
            yield shortcut
        finally:
            subprocess.run([str(subst), drive, "/D"], check=True, **options)
        return
    raise OSError("不能为 Windows 编译器临时分配本机盘符。请释放一个未使用的盘符后重试。")
