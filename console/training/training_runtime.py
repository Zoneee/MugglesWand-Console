"""Download and atomically prepare the CPU runtime pinned by a Windows Console."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from zipfile import ZipFile

from console.build_info import BUNDLE_MANIFEST, BuildInfo
from console.platform.python_process import python_environment
from console.storage.paths import BUNDLE, app_data
from console.platform.process_job import tool_process

ASSET = "MugglesWand-Training-windows-x64.zip"
MANIFEST = "training-component.json"
COMPONENT = "COMPONENT.json"
INSTALL_RECORD = "installed.json"
MAX_BYTES = 2 * 1024**3
CHUNK = 1024 * 1024
REPOSITORY = "Zoneee/MugglesWand-Console"
VERSION = "3.12.10"
MICROSOFT_X64_RUNTIME = "https://aka.ms/vc14/vc_redist.x64.exe"


class CancelledError(RuntimeError):
    pass


def asset_url(commit, build=None, *, historical=False):
    if build is not None and build.commit != commit:
        raise ValueError("Training component belongs to a different Console commit")
    if build:
        tag = build.historical_tag if historical else build.release_tag
        name = build.archive("Training", historical=historical)
    else:
        tag, name = f"windows-{commit}", ASSET
    return f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}"


@dataclass(frozen=True)
class TrainingAsset:
    console_commit: str
    url: str
    bytes: int
    sha256: str
    unpacked_bytes: int
    python_version: str

    @classmethod
    def read(cls, path, *, build=None, historical=False):
        try:
            asset = cls(**json.loads(path.read_bytes()))
            if (not re.fullmatch(r"[a-f0-9]{40}", asset.console_commit)
                    or asset.url != asset_url(asset.console_commit, build, historical=historical)
                    or type(asset.bytes) is not int or not 0 < asset.bytes < MAX_BYTES
                    or not re.fullmatch(r"[a-f0-9]{64}", asset.sha256)
                    or type(asset.unpacked_bytes) is not int or not 0 < asset.unpacked_bytes < 4 * MAX_BYTES
                    or asset.python_version != VERSION):
                raise ValueError("invalid training component pin")
            return asset
        except (OSError, TypeError, ValueError) as error:
            raise RuntimeError("训练组件清单无效。请重新解压同版本的 Windows Console ZIP。") from error

    def metadata(self):
        return {"console_commit": self.console_commit, "python_version": self.python_version}


def selected_asset(bundle=None):
    bundle = bundle if bundle is not None else BUNDLE
    try:
        manifest = json.loads((bundle / BUNDLE_MANIFEST).read_bytes())
        build = BuildInfo.from_dict(manifest["console_build"]) if "console_build" in manifest else None
        if "release_tag" in manifest and (build is None or manifest["release_tag"] != build.release_tag):
            raise ValueError("candidate tag mismatch")
        asset = TrainingAsset.read(bundle / MANIFEST, build=build, historical="release_tag" not in manifest)
        if manifest["console_commit"] != asset.console_commit:
            raise ValueError("candidate mismatch")
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise RuntimeError("训练组件与当前 Console 版本不匹配。请重新解压原 ZIP。") from error
    return asset


def component_root(asset, cache):
    return cache / asset.sha256


def installed_python(asset=None, cache=None):
    asset = asset or selected_asset()
    root = component_root(asset, cache if cache is not None else app_data() / "training")
    python = root / "python/python.exe"
    try:
        if (json.loads((root / INSTALL_RECORD).read_bytes()) == asdict(asset)
                and json.loads((root / COMPONENT).read_bytes()) == asset.metadata()
                and python.is_file() and (python.parent / "python312.dll").is_file()
                and (python.parent / "python312._pth").is_file()):
            return python
    except (OSError, ValueError):
        pass
    return None


def check_cancel(cancel):
    if cancel.is_set():
        raise CancelledError("已取消训练，已保存的采集样本保留。可点击「开始训练」重试。")


@contextmanager
def install_lock(path, cancel):
    # The OS releases the lock on process exit, including after an abrupt stop.
    # Keep the file in place so concurrent openers always lock the same file.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            def acquire():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(lock, fcntl.LOCK_UN)

        while True:
            check_cancel(cancel)
            try:
                acquire()
                break
            except OSError as error:
                # EACCES/EAGAIN indicate another process owns the byte lock.
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                cancel.wait(0.2)
        try:
            yield
        finally:
            release()


class SecureRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        if urlsplit(request.full_url).scheme != "https" or urlsplit(new_url).scheme != "https":
            raise ValueError("训练组件下载重定向地址不安全")
        return super().redirect_request(request, fp, code, msg, headers, new_url)


def open_download(asset):
    # The acceptance runner serves the exact candidate on numeric loopback.
    # Even there the embedded length and SHA-256 remain mandatory.
    port = os.environ.get("MUGGLESWAND_TRAINING_LOOPBACK_PORT")
    if (os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("MUGGLESWAND_WINDOWS_ACCEPTANCE") == "1"
            and port and re.fullmatch(r"[0-9]{1,5}", port) and 0 < int(port) <= 65535):
        name = urlsplit(asset.url).path.rsplit("/", 1)[-1]
        url = f"http://127.0.0.1:{port}/{name}"
        return build_opener(ProxyHandler({}), SecureRedirect()).open(url, timeout=10)
    return build_opener(SecureRedirect()).open(asset.url, timeout=10)


def fetch(asset, target, cancel, emit):
    emit("phase", message=f"首次训练需要下载 {asset.bytes:,} 字节（{asset.bytes / 1_000_000:.1f} MB）。正在准备…")
    digest = sha256()
    received = 0
    last_progress = 0
    with open_download(asset) as response, target.open("xb") as output:
        url = urlsplit(response.geturl())
        if url.scheme != "https" and (url.scheme, url.hostname) != ("http", "127.0.0.1"):
            raise ValueError("训练组件的下载地址不安全")
        length = response.headers.get("Content-Length")
        if length is not None and int(length) != asset.bytes:
            raise ValueError("训练组件下载长度与清单不符")
        while True:
            check_cancel(cancel)
            block = response.read1(CHUNK)
            if not block:
                break
            received += len(block)
            if received > asset.bytes:
                raise ValueError("训练组件下载超过清单大小")
            digest.update(block)
            output.write(block)
            percent = received * 100 // asset.bytes
            if percent > last_progress:
                last_progress = percent
                emit("progress", value=percent)
    check_cancel(cancel)
    if received != asset.bytes or digest.hexdigest() != asset.sha256:
        raise ValueError("训练组件下载长度或 SHA-256 校验失败")


def member_path(item):
    name = item.orig_filename
    parts = name.split("/")
    if item.is_dir():
        parts.pop()
    if (not parts or any(not part or part[-1] in " ." or
                         re.search(r'[<>:"\\|?*\x00-\x1f]', part) or
                         re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])",
                                      part.split(".")[0].rstrip().upper())
                         for part in parts)
            or parts[0] not in ("python", "licenses", COMPONENT)
            or (parts[0] == COMPONENT and (len(parts) != 1 or item.is_dir()))
            or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
            or item.external_attr & 0x400):
        raise ValueError(f"训练组件包含不安全的归档路径：{name}")
    return parts


def unpack(asset, archive, stage, cancel):
    with ZipFile(archive) as zipped:
        entries = zipped.infolist()
        if sum(item.file_size for item in entries) != asset.unpacked_bytes:
            raise ValueError("训练组件解包大小与清单不符")
        files = set()
        for item in entries:
            check_cancel(cancel)
            parts = member_path(item)
            key = tuple(part.casefold() for part in parts)
            if key in files:
                raise ValueError(f"训练组件包含重复路径：{item.filename}")
            files.add(key)
            path = stage.joinpath(*parts)
            if item.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipped.open(item) as source, path.open("xb") as output:
                while block := source.read(CHUNK):
                    check_cancel(cancel)
                    output.write(block)
    if json.loads((stage / COMPONENT).read_bytes()) != asset.metadata():
        raise ValueError("训练组件内部版本与当前 Console 不匹配")


def system_crt_modules():
    """Report the runtime modules actually selected by the current Windows process."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
    kernel.GetModuleHandleW.restype = wintypes.HMODULE
    kernel.GetModuleFileNameW.argtypes = (wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD)
    paths = {}
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        if module := kernel.GetModuleHandleW(name):
            path = ctypes.create_unicode_buffer(32768)
            if not kernel.GetModuleFileNameW(module, path, len(path)):
                raise ctypes.WinError(ctypes.get_last_error())
            paths[name] = path.value
    return paths


def verify_runtime(python, cancel, log):
    # Import the actual x64 trainer wheels and execute a CPU operation.
    code = (
        "import sys,numpy as np,tensorflow as tf; "
        f"assert sys.version.split()[0]=={VERSION!r}; "
        "assert int(tf.reduce_sum(tf.constant(np.array([1,2,3]))).numpy())==6"
    )
    env = python_environment()
    env.update(TF_NUM_INTRAOP_THREADS="2", TF_NUM_INTEROP_THREADS="1")
    with log.open("wb") as output, tool_process(
            [str(python), "-B", "-X", "utf8", "-c", code],
            stdout=output, stderr=subprocess.STDOUT, env=env) as process:
        deadline = time.monotonic() + 90
        while process.poll() is None:
            if time.monotonic() >= deadline:
                raise RuntimeError("训练组件 CPU 自检超时")
            cancel.wait(0.1)
            check_cancel(cancel)
        if process.returncode:
            with log.open("rb") as source:
                source.seek(max(0, log.stat().st_size - 4096))
                details = source.read().decode("utf-8", "replace").strip()
            raise RuntimeError(f"训练组件 CPU 自检失败（{process.returncode}）。"
                               f"若缺少微软 x64 Visual C++ 运行库，请从此处安装：{MICROSOFT_X64_RUNTIME}\n{details}")


def storage_path(path):
    if os.name != "nt":
        return path
    path = str(path.absolute())
    if path.startswith("\\\\?\\"):
        return Path(path)
    if path.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + path[2:])
    return Path("\\\\?\\" + path)


def require_preparation_space(asset, cache, emit):
    # The archive and unpacked tree coexist until the new component passes its probe.
    required = asset.bytes + asset.unpacked_bytes
    available = shutil.disk_usage(cache).free
    details = (f"训练组件准备峰值约 {required:,} 字节（压缩包与解包文件同时存在），"
               f"磁盘剩余 {available:,} 字节。位置：{cache.resolve()}")
    emit("phase", message=details)
    if available < required:
        raise RuntimeError("训练组件缓存空间不足。" + details + "。请释放空间后重试。")


def prepare_training(cancel, emit, *, asset=None, cache=None):
    asset = asset or selected_asset()
    cache = cache if cache is not None else app_data() / "training"
    check_cancel(cancel)
    final = component_root(asset, cache)
    cached_probe_failed = False
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
        emit("phase", message="正在检查本机训练组件…")
        with install_lock(final.with_suffix(".lock"), cancel):
            if python := installed_python(asset, cache):
                check_cancel(cancel)
                emit("phase", message="正在自检已缓存的 CPU 训练组件…")
                with tempfile.TemporaryDirectory(prefix=".probe-", dir=storage_path(final.parent)) as scratch:
                    try:
                        verify_runtime(python, cancel, Path(scratch) / "runtime.log")
                    except CancelledError:
                        raise
                    except (OSError, RuntimeError) as error:
                        cached_probe_failed = True
                        emit("log", message=str(error))
                        emit("phase", message="缓存的训练组件未通过自检，正在重新准备同版本组件…")
                    else:
                        check_cancel(cancel)
                        return python
            elif final.exists():
                emit("phase", message="缓存的训练组件不完整，正在重新准备同版本组件…")
            require_preparation_space(asset, final.parent, emit)
            check_cancel(cancel)
            with tempfile.TemporaryDirectory(prefix=".prepare-", dir=storage_path(final.parent)) as scratch:
                work = Path(scratch)
                archive = work / ASSET
                stage = work / "component"
                fetch(asset, archive, cancel, emit)
                emit("phase", message="下载校验通过，正在解包训练组件…")
                unpack(asset, archive, stage, cancel)
                check_cancel(cancel)
                emit("phase", message="正在验证本机 CPU 训练环境…")
                interpreter = final.parent / work.name / "component/python/python.exe"
                verify_runtime(interpreter, cancel, work / "runtime.log")
                (stage / INSTALL_RECORD).write_text(json.dumps(asdict(asset)), encoding="utf-8")
                check_cancel(cancel)
                old = work / "previous"
                destination = storage_path(final)
                if destination.exists():
                    destination.rename(old)
                try:
                    stage.rename(destination)
                except OSError:
                    if old.exists():
                        old.rename(destination)
                    raise
        emit("phase", message="训练组件已就绪，继续本次训练。")
        return final / "python/python.exe"
    except CancelledError:
        raise
    except Exception as error:
        check_cancel(cancel)
        guidance = (f"\n若缓存自检提示运行库缺失，请安装微软 x64 Visual C++ 运行库：{MICROSOFT_X64_RUNTIME}"
                    if cached_probe_failed else "")
        raise RuntimeError(f"训练组件准备失败：{error}{guidance}\n"
                           "已保存的采集样本保留。可点击「开始训练」重试。") from error
