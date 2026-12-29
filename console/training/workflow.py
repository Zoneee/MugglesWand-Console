"""Training jobs and durable selection of the current round's model."""
from __future__ import annotations

from contextlib import ExitStack
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import uuid

from console.storage.paths import BUNDLE, CONSOLE_SCRIPTS, DATA_ROOT, FIRMWARE_DIR, PROJECT_ROOT, TOOL_DIR, TRAIN_SCRIPT
from console.platform.python_process import python_environment, python_module, python_script
from console.capture.capture import scan_dataset
from console.platform.compiler_paths import compiler_workspace
from console.firmware.deployment import validate_training_result
from console.platform.process_job import tool_process
from console.training.training_runtime import CancelledError, installed_python, prepare_training

DEFAULT_DATA_DIR = DATA_ROOT / "train-v2"


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".state-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def make_run_dir(data_dir: Path, category: str = "runs") -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run = data_dir / ".gesture-trainer" / category / f"{stamp}-{uuid.uuid4().hex[:8]}"
    run.mkdir(parents=True, exist_ok=False)
    return run


def training_problem(data_dir: Path, target: int, require_v2: bool = False, statuses=None) -> str:
    if target < 1:
        return "采集次数必须是正整数"
    if data_dir.exists() and not data_dir.is_dir():
        return "手势目录必须是文件夹"
    if statuses is None:
        if require_v2:
            from console.storage.legacy_dataset import scan_dataset_v2
            statuses = scan_dataset_v2(data_dir)
        else:
            statuses = scan_dataset(data_dir)
    if data_dir.is_dir():
        unexpected = sorted(p.name for p in data_dir.glob("*.csv") if p.name not in {f"{i}.csv" for i in range(13)})
        if unexpected:
            return "手势目录含额外 CSV，请移到其他目录：" + "、".join(unexpected)
    errors = [f"手势 {i}：{s.error}" for i, s in statuses.items() if s.error]
    if errors:
        return errors[0]
    minimum = max(3, target)
    missing = [str(i) for i, s in statuses.items() if s.count < minimum]
    if missing:
        return f"训练需每类至少 {minimum} 条；尚缺手势：" + "、".join(missing)
    return ""


def training_python() -> Path:
    if BUNDLE:
        if python := installed_python():
            return python
        raise RuntimeError("请先在「模型训练」点击「开始训练」，准备当前版本的训练组件。")
    venv_python = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    candidates = [TOOL_DIR / ".venv" / venv_python, Path(sys.executable)]
    checked = set()
    for python in candidates:
        # Do not resolve the venv symlink: that would select the system interpreter.
        if str(python) in checked or not python.exists():
            continue
        checked.add(str(python))
        try:
            result = subprocess.run(
                [str(python), "-c", "import importlib.util,sys; "
                 "sys.exit(0 if all(importlib.util.find_spec(m) for m in "
                 "('tensorflow','numpy','sklearn')) else 1)"],
                capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return python
    raise RuntimeError("训练依赖尚未准备好。请在有互联网连接时运行：\n"
                       f"python3 {TOOL_DIR / 'tools/setup_env.py'}\n"
                       "检查魔杖和采集功能仍可使用。")


def current_model(data_dir: Path, require_v2: bool = False) -> tuple[Path | None, str]:
    state_path = data_dir / ".gesture-trainer/state.json"
    if not state_path.exists():
        return None, "尚未训练"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return None, "训练记录无效：需要完整的训练状态对象"
        status = state.get("status")
        if status != "complete":
            return None, {"training": "上次训练尚未完成，请重新训练",
                          "failed": "上次训练失败，请重新训练",
                          "cancelled": "上次训练已取消，请重新训练"}.get(status, "训练记录无效")
        relative = state.get("result", "")
        if not relative:
            return None, "训练结果记录缺失"
        path = (data_dir / relative).resolve()
        if not path.is_relative_to((data_dir / ".gesture-trainer/runs").resolve()):
            return None, "训练结果位置无效"
        result = validate_training_result(path, data_dir)
        if require_v2 and result.get("dataset_version") != 2:
            return None, "这是旧版模型，请使用第二版数据重新训练"
        metrics = result.get("metrics", {})
        accuracy = metrics.get("int8_accuracy") if isinstance(metrics, dict) else None
        text = "模型就绪，真机识别待验证"
        if isinstance(accuracy, (int, float)):
            text = f"模型就绪 · 量化测试准确率 {accuracy:.1%} · 真机待验证"
        return path, text
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
        return None, f"模型不可上传／数据可能已变化：{error}"


def run_logged(command: list[str], log_path: Path, cancel: threading.Event, emit) -> None:
    """Tail the durable log while training runs or waits without output."""
    env = python_environment()
    env.update(TF_NUM_INTRAOP_THREADS="2", TF_NUM_INTEROP_THREADS="1")
    pending = b""

    def report(line):
        text = line.decode("utf-8", "replace").strip()
        if text:
            emit("log", message=text)
            if text.startswith(("Epoch ", "[1/5]", "[2/5]", "[3/5]", "[4/5]", "[5/5]")):
                emit("phase", message=text)

    with log_path.open("wb") as log, log_path.open("rb") as reader:
        emit("log", message=f"完整训练日志：{log_path}")
        with tool_process(command, stdout=log, stderr=subprocess.STDOUT, env=env) as process:
            while True:
                if cancel.is_set():
                    raise CancelledError("训练已取消，已保存的采集样本保留")
                code = process.poll()
                block = reader.read(8192)
                if block:
                    *lines, pending = (pending + block).split(b"\n")
                    for line in lines:
                        report(line)
                elif code is not None:
                    break
                else:
                    cancel.wait(0.15)
            if pending:
                report(pending)
            if cancel.is_set():
                raise CancelledError("训练已取消，已保存的采集样本保留")
            if code:
                raise RuntimeError(f"训练进程退出码 {code}；请查看完整日志：{log_path}")


def train_dataset(data_dir: Path, target: int, cancel: threading.Event, emit, require_v2: bool = False) -> Path:
    data_dir = data_dir.expanduser().resolve()
    problem = training_problem(data_dir, target, require_v2)
    if problem:
        raise ValueError(problem)
    if require_v2:
        from console.storage.legacy_dataset import validate_dataset
        validate_dataset(data_dir, require_complete=True)
    if BUNDLE:
        if not TRAIN_SCRIPT.is_file():
            raise RuntimeError("训练脚本缺失。请重新解压 Windows Console ZIP。")
        python = prepare_training(cancel, emit)
    run = make_run_dir(data_dir)
    state_path = data_dir / ".gesture-trainer/state.json"
    state = {"status": "training", "result": str((run / "training-result.json").relative_to(data_dir))}
    atomic_json(state_path, state)
    try:
        if not BUNDLE:
            python = training_python()
        if cancel.is_set():
            raise CancelledError("训练已取消")
        emit("phase", message="正在训练并验证量化模型；小样本结果不代表真机识别效果")
        run_logged([*python_script(python, TRAIN_SCRIPT), "--data-dir", str(data_dir),
                    "--output-dir", str(run), "--classes", "13", "--seed", "42"],
                   run / "training.log", cancel, emit)
        result_path = run / "training-result.json"
        validate_training_result(result_path, data_dir)
        if cancel.is_set():
            raise CancelledError("训练已取消")
        state["status"] = "complete"
        atomic_json(state_path, state)
        emit("phase", message="训练完成，模型已通过量化运行检查；可以制作固件并上传")
        return result_path
    except Exception:
        state["status"] = "cancelled" if cancel.is_set() else "failed"
        atomic_json(state_path, state)
        raise


# V3 deliberately separates immutable diagnostic packages from source freshness.
def training_problem_v3(data_dir: Path, target: int, max_seconds=3) -> str:
    try:
        from console.training.training_recipe import source_overview
        source_overview(data_dir, target, max_seconds)
        return ""
    except (OSError, ValueError, KeyError, TypeError) as error:
        return str(error)


def train_dataset_v3(data_dir: Path, target: int, cancel: threading.Event, emit,
                     max_seconds=3, epochs=60, *, frozen=False) -> Path:
    from console.training.training_recipe import build_recipe
    from console.models.model_package import validate_recipe_current
    data_dir = Path(data_dir).expanduser().resolve()
    recipe = build_recipe(data_dir, target, max_seconds)
    if BUNDLE:
        if not (CONSOLE_SCRIPTS / "console/training/train_offline.py").is_file():
            raise RuntimeError("训练脚本缺失。请重新解压 Windows Console ZIP。")
        python = prepare_training(cancel, emit)
    run = make_run_dir(data_dir)
    state_path = data_dir / ".gesture-trainer/state.json"
    state = {"status": "training", "result": str((run / "training-result.json").relative_to(data_dir))}
    atomic_json(state_path, state)
    try:
        if not BUNDLE:
            python = training_python()
        if cancel.is_set():
            raise CancelledError("训练已取消")
        recipe_path = run / "training-recipe.json"
        atomic_json(recipe_path, recipe)
        snapshot=[]
        if frozen:
            from console.firmware.deployment import _sha256
            snapshot=["--snapshot-sha256",_sha256(recipe_path)]
            emit("frozen",message="快照已固定，可以继续采集。新增样本将在下一轮训练中使用。")
        count_personal = sum(value["source"] == "personal" for value in recipe["class_sources"].values())
        emit("phase", message=f"本轮 {count_personal} 类个人数据、{13-count_personal} 类默认数据；正在训练并评估触发结果")
        entry = (python_module(python, "console.training.train_offline") if BUNDLE
                 else python_script(python, TRAIN_SCRIPT))
        command = [*entry, "--data-dir", str(data_dir),
                   "--output-dir", str(run), "--classes", "13", "--seed", "42",
                   "--epochs", str(epochs), "--recipe", str(recipe_path), *snapshot]
        with ExitStack() as stack:
            if BUNDLE:
                conversion = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="convert-", dir=run)))
                short = stack.enter_context(compiler_workspace(conversion))
                command.extend(("--conversion-dir", str(short)))
            run_logged(command, run / "training.log", cancel, emit)
        result = run / "training-result.json"
        if frozen:
            from console.models.model_package import validate_model_package
            manifest=validate_model_package(result)
            if manifest.get("recipe_file_sha256")!=snapshot[-1]:
                raise ValueError("模型与训练快照不一致")
        else:
            validate_recipe_current(result, data_dir, target=target)
        if cancel.is_set():
            raise CancelledError("训练已取消")
        state["status"] = "complete"
        atomic_json(state_path, state)
        emit("phase", message="训练完成；请检查逐类正确触发、错触发和拒识结果")
        return result
    except Exception:
        state["status"] = "cancelled" if cancel.is_set() else "failed"
        atomic_json(state_path, state)
        raise


def _selected_result(data_dir):
    data_dir = Path(data_dir).expanduser().resolve()
    state = json.loads((data_dir / ".gesture-trainer/state.json").read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("status") != "complete":
        raise ValueError("最近一次训练未完成；历史模型仍可单独用于电脑诊断")
    result = (data_dir / state["result"]).resolve()
    if not result.is_relative_to((data_dir / ".gesture-trainer/runs").resolve()):
        raise ValueError("所选模型路径无效")
    return result


def current_model_v3(data_dir: Path, target=None, max_seconds=None) -> tuple[Path | None, str]:
    from console.models.model_package import validate_recipe_current
    if not (Path(data_dir).expanduser() / ".gesture-trainer/state.json").is_file():
        return None, "尚未训练 · 可先采集个人手势，其余类别使用默认数据"
    try:
        result = _selected_result(data_dir)
        manifest = validate_recipe_current(result, data_dir, target=target, max_seconds=max_seconds)
        report = manifest.get("evaluation", {}).get("int8", {})
        count = report.get("tested", 0)
        return result, (f"模型可用 · 测试 {count} 条，正确触发 {report.get('correct_trigger', 0)}、"
                        f"错触发 {report.get('wrong_trigger', 0)}、拒识 {report.get('rejected', 0)} · 真机待验证")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        return None, f"当前训练模型不可上传：{error}"


def diagnostic_model(data_dir: Path) -> tuple[Path | None, str]:
    """A stale/previous package can diagnose; this never authorizes uploading it."""
    from console.models.model_package import validate_model_package
    data_dir = Path(data_dir).expanduser().resolve()
    candidates = []
    try:
        candidates.append((_selected_result(data_dir), "已选模型，仅用于电脑诊断"))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    seen = {path for path, _ in candidates}
    for path in sorted((data_dir / ".gesture-trainer/runs").glob("*/training-result.json"), reverse=True):
        if path not in seen:
            candidates.append((path, "历史模型，仅用于电脑诊断"))
    for path, reason in candidates:
        try:
            manifest = validate_model_package(path)
            if manifest.get("preprocess_id") not in ("smooth100-v3", "resample100-v2"):
                continue
            return path, reason + "；测试不会触发魔杖功能"
        except (OSError, ValueError):
            continue
    return None, "没有可用于电脑诊断的完整 V2/V3 模型包"


def inspect_round(directory, target, seconds):
    """Return sample readiness and independent upload and diagnostic selections."""
    from console.storage.gesture_dataset import scan_dataset_v3
    return (scan_dataset_v3(directory), training_problem_v3(directory, target, seconds),
            current_model_v3(directory, target, seconds), diagnostic_model(directory))
