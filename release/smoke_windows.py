"""Drive the extracted Windows candidate through its Tk buttons and a local release."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from hashlib import sha256
from math import isfinite
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import shutil
from socketserver import BaseRequestHandler, ThreadingTCPServer
import subprocess
import sys
import threading
import time


def seed_samples(directory, count=5):
    from console.storage.gesture_dataset import save_attempt, validate_dataset
    from console.capture.smooth_preprocessing import Filter

    directory.mkdir(parents=True)
    for label in range(13):
        for sample in range(count):
            frames = [
                dict(stream_id=f"test-{label}-{sample}", seq=i, t_us=i * 10_000,
                     gx=.70 + sample * .02, gz=.20 + label * .01, flags=0, dropped=0)
                for i in range(81)
            ]
            save_attempt(directory, label, {
                "mode": "manual", "frames": frames, "initial_state": Filter().state, "max_seconds": 3,
            }, save_sample=True)
    validate_dataset(directory, require_complete=True)


def loopback_only(event, args):
    if event == "socket.connect":
        # A local pipe or the numeric loopback peer is allowed.
        host = args[1][0]
    elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        host = args[0]
    else:
        return
    if host != "127.0.0.1":
        raise RuntimeError("Windows ZIP smoke permits only its loopback peer.")


@contextmanager
def simulated_release(asset):
    requests = []
    mode = "offline"
    cancelled = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append((mode, self.path))
            if mode == "offline" or self.path != "/" + asset.name:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(asset.stat().st_size))
            self.end_headers()
            try:
                with asset.open("rb") as content:
                    if mode in ("interrupted", "slow", "corrupt"):
                        block = content.read(1024 * 1024)
                        self.wfile.write(bytes((block[0] ^ 1,)) + block[1:] if mode == "corrupt" else block)
                        if mode == "interrupted":
                            return
                        if mode == "slow":
                            cancelled.wait(20)
                            return
                    if mode == "parallel":
                        cancelled.wait(10)
                    shutil.copyfileobj(content, self.wfile, 1024 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def set_mode(value):
        nonlocal mode
        mode = value
        cancelled.clear()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        try:
            yield server.server_port, set_mode, requests, cancelled
        finally:
            cancelled.set()
            server.shutdown()
            thread.join()


def wait_for(description, condition, timeout=50):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(.15)
    raise RuntimeError(f"Timed out waiting for {description}")


@contextmanager
def simulated_trial_peer():
    from console.capture.smooth_preprocessing import PROFILE_HASH, PROFILE_ID

    identity = "123456abcdef"
    stream = "a" * 16
    commands = []
    requests = []

    class Motion(BaseRequestHandler):
        def handle(self):
            def send(**packet):
                self.request.sendall(json.dumps(packet).encode("ascii") + b"\n")

            try:
                self.request.settimeout(2)
                send(type="hello", protocol=2, device_id=identity, session_finish=True,
                     capture_preprocess=PROFILE_ID, capture_preprocess_hash=PROFILE_HASH,
                     sample_hz=100, capture_max_motion_ms=3000)
                pending = b""
                started = False
                sequence = 0
                clock = time.monotonic()
                deadline = clock + 90
                while time.monotonic() < deadline:
                    readable, _, _ = select.select([self.request], [], [], .01)
                    if readable:
                        content = self.request.recv(4096)
                        if not content:
                            return
                        pending += content
                        while b"\n" in pending:
                            line, pending = pending.split(b"\n", 1)
                            command = json.loads(line)
                            commands.append(command)
                            kind = command["type"]
                            if kind == "start" and command.get("purpose") == "trial":
                                send(type="started", id=command.get("id"), session_id=stream, stream_id=stream)
                                started = True
                                clock = time.monotonic()
                            elif kind == "ping":
                                send(type="pong")
                            elif kind in ("finish", "abort") and command.get("session_id") == stream:
                                send(type="finished" if kind == "finish" else "aborted",
                                     id=command["id"], session_id=stream)
                                return
                            else:
                                send(type="error", message="Only the isolated trial is allowed")
                                return
                    now = time.monotonic()
                    if started and now >= clock:
                        send(type="sample", stream_id=stream, seq=sequence, t_us=10_000 * sequence,
                             gx=.65, gz=.20, dropped=0, flags=0)
                        sequence += 1
                        clock = now + .01
            except OSError:
                return  # Read-only capability probes close after hello.

    class Web(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append(("GET", self.path))
            if self.path == "/api/capabilities":
                body = json.dumps(dict(
                    device_id=identity, capture_protocol=2, capture_port=motion.server_address[1],
                    sample_hz=100, capture_max_motion_ms=3000, capture_preprocess_hash=PROFILE_HASH,
                    supported_preprocess=[PROFILE_ID],
                )).encode("ascii")
            elif self.path == "/":
                body = b"Muggles' Wand IMU /ws"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def reject_write(self):
            requests.append((self.command, self.path))
            self.send_error(405)

        do_POST = do_PUT = do_DELETE = reject_write

    with ThreadingTCPServer(("127.0.0.1", 0), Motion) as motion, ThreadingHTTPServer(("127.0.0.1", 0), Web) as web:
        motion.daemon_threads = True
        servers = (motion, web)
        threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
        for thread in threads:
            thread.start()
        try:
            yield web.server_port, commands, requests
        finally:
            for server in servers:
                server.shutdown()
            for thread in threads:
                thread.join()


def confirmed_trial_finish(state, trial_id):
    receipt = state.get("trial_finish")
    if (state.get("trial_id") != trial_id or not isinstance(receipt, dict)
            or receipt.get("trial_id") != trial_id
            or not receipt.get("session_id") or type(receipt.get("request_id")) is not int
            or not 0 < receipt["request_id"] <= 0xffffffff):
        raise RuntimeError("The GUI did not confirm a matching FINISHED for this trial")
    return receipt


def exercise_gui_trial(click, observe, directory, package, asset_sha):
    click("library")
    wait_for("frozen light library page", observe(page="灯光与光绘"))
    click("pov-preview")
    wait_for("built-in artwork rendered by the GUI", observe(
        preview_asset="builtin.nox", preview_sha=asset_sha, preview_rendered=True,
    ))
    click("training")
    wait_for("training page before trial", observe(page="手势训练"))
    click("trial")
    previous = wait_for("trial panel", observe(section="识别试练")).get("trial_id")
    click("check-trial-peer")
    wait_for("enabled GUI trial from checked motion channel", observe(trial_ready=True))
    click("start-trial")
    wait_for("GUI trial subprocess and motion ready", observe(foreground="试练", manual_state="ready"), timeout=90)
    click("begin-trial")

    def recorded():
        state = observe(foreground="试练", manual_state="recording")()
        return state and state["recording_frames"] >= 45

    wait_for("motion streamed into the real recording controls", recorded)
    click("end-trial")

    def displayed_result():
        state = observe(foreground="试练", manual_state="preview")()
        ident = state and state["trial_id"]
        return ident if isinstance(ident, str) and ident != previous and re.fullmatch("[0-9a-f]{32}", ident) else None

    ident = wait_for("trial inference shown in the GUI", displayed_result, timeout=90)
    path = directory / ".gesture-trainer/trials" / f"{ident}.json"
    trial = json.loads(path.read_bytes())
    prediction = (trial.get("manual_diagnostic") or {}).get("classification") or {}
    scores = prediction.get("scores", [])
    bundle = package["model_bundle_sha256"]
    if (trial["diagnostic_status"] != "complete" or trial["model"]["bundle_hash"] != bundle
            or prediction.get("bundle_hash") != bundle or prediction.get("prediction") not in range(13)
            or len(scores) != 13 or not all(map(isfinite, scores))):
        raise RuntimeError("The GUI trial did not publish valid inference for the trained model")
    click("cancel")
    stopped = wait_for("trial session stopped", observe(foreground=None))
    finish = confirmed_trial_finish(stopped, ident)
    print(f"offline_gui_trial_model={bundle}; rendered_preview_sha256={asset_sha}", flush=True)
    return finish


def windows_ui():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowW.restype = wintypes.HWND
    user.FindWindowExW.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowExW.restype = wintypes.HWND
    user.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
    user.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    return user


def post(user, handle, message, button=0, coords=0):
    if not user.PostMessageW(handle, message, button, coords):
        raise ctypes.WinError(ctypes.get_last_error())


def missing_runtime_guide(user, launcher):
    with subprocess.Popen([str(launcher)]) as process:
        try:
            window = wait_for("simulated missing Visual C++ guidance",
                              lambda: user.FindWindowW("#32770", "MugglesWand Console · Visual C++ x64"))
            owner = wintypes.DWORD()
            user.GetWindowThreadProcessId(window, ctypes.byref(owner))
            if owner.value != process.pid:
                raise RuntimeError("Runtime guidance belongs to a different process")
            child = None
            texts = []
            while child := user.FindWindowExW(window, child, "Static", None):
                text = ctypes.create_unicode_buffer(user.GetWindowTextLengthW(child) + 1)
                user.GetWindowTextW(child, text, len(text))
                texts.append(text.value)
            if not any("https://aka.ms/vc14/vc_redist.x64.exe" in text for text in texts):
                raise RuntimeError("Missing-runtime guidance omitted the official Microsoft URL")
            post(user, window, 0x0111, 7)  # WM_COMMAND / IDNO
            if process.wait(timeout=15) != 2:
                raise RuntimeError("Missing-runtime launcher did not stop before opening the GUI")
        finally:
            if process.poll() is None:
                process.kill()


def startup_windows(user):
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    windows = []

    def title(window):
        text = ctypes.create_unicode_buffer(user.GetWindowTextLengthW(window) + 1)
        user.GetWindowTextW(window, text, len(text))
        return text.value

    @callback_type
    def collect(window, _):
        caption = title(window)
        if caption and user.IsWindowVisible(window):
            process = wintypes.DWORD()
            user.GetWindowThreadProcessId(window, ctypes.byref(process))
            labels = []
            child = None
            while child := user.FindWindowExW(window, child, "Static", None):
                if label := title(child):
                    labels.append(label)
            windows.append({"pid": process.value, "title": caption, "labels": labels})
        return True

    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    user.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user.EnumWindows(collect, 0)
    return windows


def check_system_runtime(paths, *, require_cpp=False):
    expected = Path(os.environ["SystemRoot"]) / "System32"
    if not paths.get("vcruntime140.dll") or (require_cpp and not paths.get("msvcp140.dll")):
        raise RuntimeError(f"Expected runtime DLLs are not loaded: {paths}")
    if any(Path(path).parent != expected for path in paths.values()):
        raise RuntimeError(f"Visual C++ runtime did not load from System32: {paths}")


def loaded_gui_modules(shell, pid):
    output = subprocess.check_output([str(shell), "-NoProfile", "-NonInteractive", "-Command",
        f"@(Get-Process -Id {pid} -Module | Where-Object {{$_.ModuleName -match "
        "'^(msvcp|vcruntime).*\\.dll$'} | Select-Object ModuleName,FileName) | ConvertTo-Json -AsArray"],
        encoding="utf-8")
    return {entry["ModuleName"].lower(): entry["FileName"] for entry in json.loads(output)}


def sample_fingerprint(directory):
    return {str(path.relative_to(directory)): sha256(path.read_bytes()).hexdigest()
            for path in directory.glob("*.csv")}


def open_offline_manual(manual, browser, profile):
    command = [str(browser), "--headless", "--disable-gpu", "--disable-background-networking",
               "--no-first-run", "--no-default-browser-check", "--proxy-server=127.0.0.1:9",
               f"--user-data-dir={profile}", "--dump-dom", manual.as_uri()]
    page = subprocess.run(command, check=True, capture_output=True, timeout=60).stdout.decode("utf-8")
    for phrase in ("魔杖控制中心使用手册", "安装个人模型与回读", "问题排查与导出诊断"):
        if phrase not in page:
            raise RuntimeError(f"Offline browser omitted guide content: {phrase}")
    print("offline_manual_loaded=1", flush=True)


def exercise(bundle, release_zip, missing_launcher, shell, report, browser):
    sys.addaudithook(loopback_only)
    # The test controller imports the extracted client and capture modules.
    # The actual launcher, GUI and CPU worker use their own candidate binaries.
    sys.path.insert(0, str(bundle / "project/3.Software/4.GestureTrainer"))
    from console.build_info import BUNDLE_MANIFEST, WINDOWS_PLATFORM, BuildInfo
    from console.storage.paths import CONSOLE_SCRIPTS, DATA_ROOT, USER_GUIDE, app_data
    from console.models.model_package import validate_model_package
    from console.training.training_runtime import component_root, prepare_training, selected_asset
    from console.storage.io import atomic_json
    sys.path.insert(1, str(Path(__file__).resolve().parent))
    from model_install_probe import exercise_protocol

    user = windows_ui()
    missing_runtime_guide(user, missing_launcher)
    manifest = json.loads((bundle / BUNDLE_MANIFEST).read_bytes())
    build = BuildInfo.from_dict(manifest["console_build"])
    if manifest["release_tag"] != build.release_tag or manifest["platform"] != WINDOWS_PLATFORM:
        raise ValueError("The extracted Console tag or platform differs from its build")
    asset = selected_asset(bundle)
    open_offline_manual(USER_GUIDE, browser, report.parent / "manual-browser-profile")
    cache = app_data() / "training"
    installed = component_root(asset, cache)
    window_map = app_data() / "windows-ci-window.json"
    runtime_log = window_map.with_name("windows-ci-runtime-log.json")
    click_file = window_map.with_name("windows-ci-click.txt")
    directory = DATA_ROOT / "train-v3-smooth"
    seed_samples(directory)
    samples = sample_fingerprint(directory)
    if len(samples) != 13 or installed.exists():
        raise RuntimeError("Expected saved samples and a fresh profile with no training component")
    launcher = bundle / "MugglesWand-Console.exe"
    state = directory / ".gesture-trainer/state.json"
    alpha_receipt = os.environ.get("MUGGLESWAND_ALPHA_RECEIPT")
    if alpha_receipt and Path(alpha_receipt).exists():
        raise RuntimeError("The Alpha feedback receipt must start absent")
    observed_identity = {}

    def observe(**conditions):
        def result():
            try:
                value = json.loads(window_map.read_bytes())
                return value if all(value[key] == expected for key, expected in conditions.items()) else None
            except (OSError, ValueError):
                return None
        return result

    def status_contains(part, *, idle=False):
        def ready():
            value = observe(**({"task": None} if idle else {"task": "训练"}))()
            return value if value and part in value["status"] else None
        return ready

    def click(control):
        pending = click_file.with_suffix(".pending")
        pending.write_text(control, encoding="ascii")
        pending.replace(click_file)
        wait_for(f"{control} reached the Tk window", lambda: not click_file.exists())

    def exported_runtime_log():
        try:
            return json.loads(runtime_log.read_bytes())
        except (OSError, ValueError):
            return None

    @contextmanager
    def gui(port, trial_port="", *, simulation=False, template_phase=""):
        window_map.unlink(missing_ok=True)
        runtime_log.unlink(missing_ok=True)
        click_file.unlink(missing_ok=True)
        env = dict(os.environ, MUGGLESWAND_WINDOWS_ACCEPTANCE="1",
                   MUGGLESWAND_TRAINING_LOOPBACK_PORT=str(port),
                   MUGGLESWAND_ALPHA_SIMULATION="1" if simulation else "0",
                   MUGGLESWAND_PC_TEMPLATE_ACCEPTANCE=template_phase,
                   MUGGLESWAND_TRIAL_LOOPBACK_PORT=str(trial_port))
        with subprocess.Popen([str(launcher)], env=env, cwd=bundle) as process:
            first = None
            try:
                first = wait_for("the extracted Console window", observe(page="魔杖总览"))
                if first["window_title"] != build.release_title:
                    raise RuntimeError("The extracted Console window title differs from its build")
                click("about")
                shown = wait_for("the extracted Console About name and short version",
                                 observe(about_text=build.release_title))
                observed_identity.update(window_title=shown["window_title"], about_text=shown["about_text"],
                                         release_tag=manifest["release_tag"], platform=manifest["platform"])
                if simulation:
                    click("run-alpha-simulation")
                    yield first
                    return
                click("export-build-log")
                exported = wait_for("exported runtime log", exported_runtime_log)
                if exported["console_build"] != build.as_dict():
                    raise RuntimeError("The extracted Console report differs from its build")
                observed_identity["diagnostic_build"] = exported["console_build"]
                modules = loaded_gui_modules(shell, first["pid"])
                check_system_runtime(modules)
                print(json.dumps({"console_system_modules": modules}), flush=True)
                click("training")
                wait_for("training page", observe(page="手势训练"))
                click("model")
                wait_for("enabled Start training button", observe(section="模型训练", training_ready=True))
                yield
            except Exception:
                print(f"Windows GUI observation: {observe()()}", flush=True)
                print(json.dumps({"launcher_pid": process.pid, "exit": process.poll(),
                                  "visible_windows": startup_windows(user)}), flush=True)
                raise
            finally:
                if not first and process.poll() is None:
                    subprocess.run(["taskkill.exe", "/pid", str(process.pid), "/t", "/f"],
                                   capture_output=True, timeout=10, check=False)
                if first and process.poll() is None:
                    if observe(task=None)():
                        click("close")
                    else:
                        subprocess.run(["taskkill.exe", "/pid", str(process.pid), "/t", "/f"],
                                       capture_output=True, timeout=10, check=False)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    subprocess.run(["taskkill.exe", "/pid", str(process.pid), "/t", "/f"],
                                   capture_output=True, timeout=10, check=False)
                    process.wait(timeout=15)

    def result_after(previous=None):
        def result():
            if failure := status_contains("失败", idle=True)():
                raise RuntimeError(f"Training through the extracted GUI failed: {failure['status']}")
            try:
                record = json.loads(state.read_bytes())
                path = directory / record["result"]
                if path != previous and record["status"] in ("failed", "cancelled"):
                    log = path.parent / "training.log"
                    details = log.read_bytes()[-4096:].decode("utf-8", "replace") if log.is_file() else ""
                    raise RuntimeError(f"Training status {record['status']}: {details}")
                return path if path != previous and record["status"] == "complete" else None
            except (OSError, ValueError):
                return None
        return result

    def simulation_result(expected_pid=None):
        window = observe()() or {}
        if expected_pid is not None and window.get("pid") != expected_pid:
            return None
        observed = window.get("alpha_simulation", {})
        if observed.get("status") == "failed":
            raise RuntimeError(f"Frozen acceptance scenario failed: {observed}")
        return observed if observed.get("status") == "passed" else None

    if alpha_receipt:
        from alpha_acceptance import write_feedback_receipt

        with gui("", simulation=True) as first:
            simulated = wait_for("seven-page frozen simulator", simulation_result, timeout=210)
            write_feedback_receipt(bundle, app_data(), first["window_title"], simulated)
        if installed.exists() or sample_fingerprint(directory) != samples:
            raise RuntimeError("Simulator changed the real profile or installed the training component")

    pc_templates = {}
    for phase in ("prepare", "restore"):
        started = time.monotonic()
        with gui("", simulation=True, template_phase=phase) as launch:
            result = wait_for(f"frozen computer templates: {phase}",
                              lambda: simulation_result(launch["pid"]), timeout=120)
            if (result.get("phase") != phase or result["external_attempts"] != 0
                    or not result["bindings_unchanged"]):
                raise RuntimeError(f"Wrong frozen computer-template observation: {result}")
            pc_templates[phase] = {"pid": launch["pid"], "launch_to_result_seconds": round(time.monotonic() - started, 3),
                                   **result}
    prepared, restored = pc_templates["prepare"], pc_templates["restore"]
    if (prepared["pid"] == restored["pid"] or restored["restored_id"] != prepared["template_id"]
            or not restored["original_inputs_unchanged"] or not restored["other_templates_unchanged"]
            or installed.exists() or sample_fingerprint(directory) != samples):
        raise RuntimeError("The frozen template restart failed or changed the normal training inputs")
    pc_templates["status"] = "passed"
    print("pc_template_acceptance=" + json.dumps(pc_templates, ensure_ascii=False), flush=True)

    os.environ["MUGGLESWAND_WINDOWS_ACCEPTANCE"] = "1"
    with simulated_release(release_zip) as (port, switch, requests, unblock):
        os.environ["MUGGLESWAND_TRAINING_LOOPBACK_PORT"] = str(port)
        with gui(port):
            for scenario in ("interrupted", "corrupt", "slow"):
                switch(scenario)
                wait_for("enabled retry", observe(task=None, training_ready=True))
                click("start")
                wait_for(scenario + " HTTP request", lambda: any(mode == scenario for mode, _ in requests))
                if scenario == "slow":
                    wait_for("initial download byte count", status_contains(f"{asset.bytes:,} 字节"))
                    click("cancel")
                    wait_for("the Cancel button action", observe(cancelled=True))
                    unblock.set()
                    wait_for("cancelled download", status_contains("已取消训练", idle=True))
                else:
                    wait_for(scenario + " handled without installation",
                             status_contains("长度或 SHA-256", idle=True), timeout=140)
                if installed.exists() or state.exists() or sample_fingerprint(directory) != samples:
                    raise RuntimeError(f"{scenario}: incomplete install or changed saved inputs")
                print(f"{scenario} download recovered with samples intact", flush=True)
            switch("parallel")
            wait_for("enabled retry after cancellation", observe(task=None, training_ready=True))
            click("start")
            wait_for("first training download", lambda: any(mode == "parallel" for mode, _ in requests))
            click("start")
            waiter = []
            failures = []

            def second_preparation():
                try:
                    waiter.append(prepare_training(threading.Event(), lambda *_args, **_kw: None,
                                                    asset=asset, cache=cache))
                except Exception as error:
                    failures.append(error)

            thread = threading.Thread(target=second_preparation, daemon=True)
            thread.start()
            time.sleep(.5)
            unblock.set()
            first_result = wait_for("first GUI CPU training completion", result_after(), timeout=400)
            wait_for("first GUI training status", observe(task=None))
            thread.join(timeout=10)
            if (failures or waiter != [installed / "python/python.exe"]
                    or sum(mode == "parallel" for mode, _ in requests) != 1):
                raise RuntimeError(f"Requests did not share a single install: {failures}, {requests}")
        switch("offline")
        count = len(requests)
        with simulated_trial_peer() as (trial_port, commands, trial_requests):
            with gui(port, trial_port):
                click("start")
                result = wait_for("CPU training after offline restart", result_after(first_result), timeout=350)
                wait_for("offline GUI training status", observe(task=None))
                package = validate_model_package(result)
                assets = json.loads((CONSOLE_SCRIPTS / "assets/pov-builtins.json").read_bytes())["assets"]
                asset_sha = next(asset["sha256"] for asset in assets if asset["id"] == "builtin.nox")
                trial_finish = exercise_gui_trial(click, observe, directory, package, asset_sha)
            starts = [command["purpose"] for command in commands if command["type"] == "start"]
            ends = [command for command in commands if command["type"] in ("finish", "abort")]
            expected = {"type": "finish", "id": trial_finish["request_id"], "session_id": trial_finish["session_id"]}
            if starts != ["trial"] or ends != [expected] or any(method != "GET" for method, _ in trial_requests):
                raise RuntimeError(f"Trial commands differ from the confirmed finish: {commands}, {trial_requests}")
        if len(requests) != count or sample_fingerprint(directory) != samples:
            raise RuntimeError("Offline restart attempted another download or changed saved samples")

    if {item["source"] for item in package["training_recipe"]["class_sources"].values()} != {"personal"}:
        raise RuntimeError("Training did not use saved samples for every gesture class")
    for trained in (first_result, result):
        log = (trained.parent / "training.log").read_text(encoding="utf-8")
        runtime = next(line.partition(": ")[2] for line in log.splitlines()
                       if line.startswith("System Visual C++ runtime: "))
        check_system_runtime(json.loads(runtime), require_cpp=True)
        print(f"trainer_system_modules={runtime}", flush=True)
    protocol = exercise_protocol(result)
    print(json.dumps({"model_install_probe": protocol}), flush=True)
    atomic_json(report, {
        **dict.fromkeys(("gui", "build_identity", "system_runtime", "simulated_missing_runtime", "interrupted_download",
                         "bad_digest", "cancelled_download", "parallel_preparation", "first_click",
                         "offline_restart", "offline_training", "offline_inference",
                         "gui_preview", "offline_manual", "model_protocol"), "passed"),
        "model_bundle_sha256": package["model_bundle_sha256"], "protocol_evidence": protocol,
        "trial_finish": trial_finish, "console_build": build.as_dict(),
        "pc_template_acceptance": pc_templates,
        **observed_identity,
    })


if __name__ == "__main__":
    exercise(*map(Path, sys.argv[1:]))
