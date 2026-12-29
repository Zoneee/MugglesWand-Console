"""Frozen-model inference in an isolated CPU interpreter subprocess."""
from __future__ import annotations

from collections import deque
import json
import math
from pathlib import Path
import queue
import subprocess
import threading
import time

from console.platform.python_process import python_environment, python_module
from console.models.model_package import validate_model_package


class InferenceClient:
    def __init__(self, result_path, python=None, timeout=60, cancel=None):
        self._cancel = cancel
        self._closed = False
        if self._cancel is not None and self._cancel.is_set():
            raise RuntimeError("模型推理已取消")
        self.manifest = validate_model_package(result_path)
        self.bundle_hash = self.manifest["model_bundle_sha256"]
        self._lock = threading.Lock()
        self._messages = queue.Queue()
        self._stderr = deque(maxlen=60)
        self._counter = 0
        if python is None:
            from console.training.workflow import training_python
            python = training_python()
        env = python_environment()
        env.update(TF_CPP_MIN_LOG_LEVEL="3", TF_NUM_INTRAOP_THREADS="1", TF_NUM_INTEROP_THREADS="1")
        self.process = subprocess.Popen([*python_module(python, "console.inference.worker"),
                                         "--worker", str(Path(result_path).resolve())],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        def read():
            try:
                for line in self.process.stdout:
                    try:
                        self._messages.put(json.loads(line))
                    except ValueError:
                        self._stderr.append(line.rstrip())
            finally:
                self._messages.put({"type": "closed"})
        def errors():
            for line in self.process.stderr:
                self._stderr.append(line.rstrip())
        self._reader = threading.Thread(target=read, daemon=True, name="wand-model-output")
        self._errors = threading.Thread(target=errors, daemon=True, name="wand-model-errors")
        self._reader.start(); self._errors.start()
        try:
            ready = self._receive(timeout)
            if ready.get("type") != "ready" or ready.get("bundle_hash") != self.bundle_hash:
                raise RuntimeError(ready.get("error", "模型加载期间内容已变化"))
        except Exception:
            self.close()
            raise

    def _receive(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if self._cancel is not None and self._cancel.is_set():
                raise RuntimeError("模型推理已取消")
            if self._closed:
                raise RuntimeError("模型推理会话已经关闭")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("电脑模型推理进程响应超时")
            try:
                result = self._messages.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if self._cancel is not None and self._cancel.is_set():
                raise RuntimeError("模型推理已取消")
            break
        if result.get("type") == "closed":
            raise RuntimeError("电脑模型进程已结束：" + "\n".join(self._stderr))
        if result.get("type") == "error":
            raise RuntimeError(result.get("error", "电脑模型推理失败"))
        return result

    def infer(self, features):
        if len(features) != 100 or any(len(row) != 2 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in row) for row in features):
            raise ValueError("模型输入须为 100×2 个有限数值")
        with self._lock:
            if self._closed:
                raise RuntimeError("模型推理会话已经关闭")
            self._counter += 1
            request = self._counter
            try:
                self.process.stdin.write(json.dumps({"id": request, "features": features}, allow_nan=False) + "\n")
                self.process.stdin.flush()
                response = self._receive(15)
            except Exception as error:
                # An abandoned response cannot be mistaken for a later request.
                self.close()
                if isinstance(error, RuntimeError):
                    raise
                raise RuntimeError(f"无法执行电脑模型推理：{error}") from error
            if self._closed or response.get("id") != request or response.get("bundle_hash") != self.bundle_hash:
                raise RuntimeError("模型推理会话已变化，此结果作废")
            return response["result"]

    def close(self):
        if self._closed:
            return
        self._closed = True
        process = getattr(self, "process", None)
        if process is None:
            return
        if process.poll() is None:
            try:
                process.terminate()
            except (OSError, ProcessLookupError):
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except (OSError, ProcessLookupError):
                    pass
                process.wait(timeout=3)
        for name in ("_reader", "_errors"):
            thread = getattr(self, name, None)
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
