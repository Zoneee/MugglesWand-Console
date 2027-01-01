"""Exercise the installed Console using its Tk controls and local simulator."""

import json
import platform
import sys
from pathlib import Path
from time import monotonic
from tkinter import filedialog, messagebox

from console.bindings.effects import FUNCTIONS
from console.simulation.scenarios import FAULTS, SCENARIOS

SECRET = "AlphaAcceptanceCanary7482"


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


def invoke(root, label):
    root.update_idletasks()
    pending = [root]
    while pending:
        widget = pending.pop()
        if (hasattr(widget, "invoke") and "text" in widget.keys()
                and widget.cget("text") == label and widget.winfo_ismapped()):
            widget.invoke()
            return
        pending.extend(widget.winfo_children())
    raise AssertionError(f"Missing visible button: {label}")


def exercise(app, profile, facts):
    def settled():
        return not (app.background or app._device_job_active or app._check_state_pending)

    def linked():
        return settled() and app.linked and app.draft is not None and not app.want_bindings

    def fault(name):
        panel.fault.set(FAULTS[name])
        panel.arm_button.invoke()

    def f8(expected_page):
        feedback = app.feedback_records
        probe = feedback.acceptance_probe
        if probe is not None:
            probe.mark("f8.focus.request")
        app.global_host.focus_force()
        if probe is not None:
            probe.mark("f8.focus.return")
        last_layout = feedback._layout_version
        quiet_since = monotonic()

        def ready_to_capture():
            nonlocal last_layout, quiet_since
            layout = feedback._layout_version
            if (layout != last_layout or app.page_name.get() != expected_page
                    or app.root.focus_get() is not app.global_host):
                last_layout = layout
                quiet_since = monotonic()
                return False
            return monotonic() - quiet_since >= 0.10

        # A user sees the settled page before pressing F8. The simulator can
        # reach its device or recording milestone before Tk has drawn it.
        yield f"feedback layout · {expected_page}", ready_to_capture
        before = len(feedback.store.records())
        receipts = feedback._saved_count
        if probe is not None:
            probe.mark("f8.dispatch")
        app.global_host.event_generate("<KeyPress-F8>", when="tail")
        yield f"feedback record · {expected_page}", lambda: (
            not feedback._working and feedback._saved_count > receipts
        )
        rows = feedback.store.records()
        require(len(rows) == before + 1 and rows[-1]["context"]["page"] == expected_page,
                f"F8 did not save one record on {expected_page}")
        require(rows[-1]["screenshot"] == "saved" and rows[-1]["png"],
                f"F8 did not save a window screenshot on {expected_page}")
        return rows[-1]

    real_marker = profile / "windows-ci-real-marker"
    profile.mkdir(parents=True, exist_ok=True)
    real_marker.write_bytes(b"real-profile-marker")
    app.device_mode_button.invoke()
    require(app.simulated, "Mode switch did not start the simulator")
    app.simulation_button.invoke()
    panel = app.simulation_panel
    panel.withdraw()
    panel.scenario.set(SCENARIOS["no_device"])
    panel.load_button.invoke()
    app.global_check.invoke()
    yield "no-device detection", settled
    require(not app.linked and app.device_access.scenario == "no_device", "No-device check reported linked")
    panel.recover_button.invoke()
    app.global_check.invoke()
    yield "device overview and recovery", linked
    require(app.device_access.scenario == "no_device" and "76%" in app.headline.get(), "Wrong recovered device")
    overview = yield from f8("魔杖总览")

    app.nav_buttons["魔杖设置"].invoke()
    app.recognition_switch.invoke()
    yield "recognition enabled", lambda: settled() and app._device_settings["recognition_enabled"]
    app.device_tabs.select(2)
    yield "settings read", lambda: settled() and app.config is not None
    fault("partial_save")
    app.field_values["wifi"].set("Alpha-Offline")
    app.field_values["ap"].set("Alpha-AP")
    invoke(app.pages["魔杖设置"], "保存设备设置")
    yield "partial settings write", lambda: settled() and app.config_issue == "保存待核对"
    require(app.config_outcome_labels["wifi"].cget("text") == "上次已确认", "Missing settings receipt")
    panel.recover_button.invoke()
    invoke(app.pages["魔杖设置"], "刷新设备设置")
    yield "settings readback", lambda: settled() and not app.config_issue and app.config["wifi"] == "Alpha-Offline"

    app.nav_buttons["手势与效果"].invoke()
    app.binding_function.set(FUNCTIONS["ha"])
    app.binding_parameter.set("alpha_offline")
    fault("binding_conflict")
    app.bindings_save_button.invoke()
    yield "binding conflict", lambda: settled() and app.draft.conflicts
    panel.recover_button.invoke()
    app.resolve_button.invoke()
    require(not app.draft.conflicts, "Binding conflict did not resolve")
    app.bindings_save_button.invoke()
    yield "binding save and readback", lambda: settled() and app._bindings["revision"] == 2
    require(app._bindings["bindings"][0]["function"]["parameter"] == "alpha_offline", "Wrong binding readback")
    panel.gesture_button.invoke()
    yield "simulated gesture event", lambda: any(row["source"] == "simulation" for row in app.runtime.feed.rows)
    app.nav_buttons["运行日志"].invoke()
    app.log_tabs.select(1)
    app.runtime.filters["source"].set("模拟手势")
    yield "simulated runtime filter", lambda: bool(app.runtime.displayed)
    require(all(row["source"] == "simulation" for row in app.runtime.displayed.values()), "Wrong runtime filter")
    runtime = app.storage / "alpha-runtime.json"
    app.runtime.export(runtime)
    log = json.loads(runtime.read_bytes())
    require(log["device_mode"] == "simulation" and log["console_build"] == overview["console_build"],
            "Runtime export does not identify the simulator and build")
    fault("network_loss")
    require(not app.linked, "Injected link loss did not disconnect")
    panel.recover_button.invoke()
    app.global_check.invoke()
    yield "runtime network recovery", linked

    app.nav_buttons["灯光与光绘"].invoke()
    app.light_tabs.select(1)
    app.pov_text.set("Alpha")
    app.pov_rows.set("bad")
    app.text_asset_button.invoke()
    yield "invalid POV rejection", lambda: not app._draft_pending
    require(not app.draft_asset and bool(app.pov_status.get()), "Invalid POV produced a draft")
    app.pov_rows.set("96")
    app.text_asset_button.invoke()
    yield "valid POV preview", lambda: bool(app.draft_asset)
    app.pov_add_button.invoke()
    require(app._pov_path().is_file(), "No saved POV asset")

    app.nav_buttons["手势训练"].invoke()
    app.train_tabs[0].invoke()
    app.seconds.set("5")
    fault("capture_error")
    app.capture_buttons[12].invoke()
    yield "capture ready", lambda: app.manual_state == "ready" and app.session
    app.begin_button.invoke()
    yield "damaged motion", lambda: app.session and len(app.session.recording) >= 25
    app.end_button.invoke()
    yield "capture rejection", lambda: app.manual_state == "preview" and app.preview
    require(app.preview["status"] == "rejected" and app.save_button.instate(("disabled",)), "Bad sample adoptable")
    panel.recover_button.invoke()
    app.retry_button.invoke()
    yield "retake started", lambda: app.manual_state == "recording" and app.session
    app.password_values["wifi-pass"].set(SECRET)
    require(app.password_values["wifi-pass"].get() == SECRET, "Missing F8 redaction input")
    capture = yield from f8("手势训练")
    require(capture["context"]["capture_phase"] == "recording" and app.manual_state == "recording",
            "F8 changed capture")
    yield "retake with four seconds of input", lambda: app.session and len(app.session.recording) >= 405
    app.end_button.invoke()
    yield "adoptable retake", lambda: app.manual_state == "preview" and app.save_button.instate(("!disabled",))
    sample = Path(app.directory.get()) / "12.csv"
    require(not sample.exists() and app.statuses[12].count == 0, "Preview saved before explicit adoption")
    app.save_button.invoke()
    yield "explicit adoption", lambda: (app.statuses[12].count == 1 and app.manual_state == "ready"
                                        and not app.critical and app.task_cancel.instate(("!disabled",)))
    require(sample.is_file(), "Adoption did not persist the sample")
    with app.connection_epoch.lifetime.write():
        app.task_cancel.invoke()
        require(app.cancel.is_set(), "The capture stop control did not cancel")
    yield "capture closed", lambda: app.busy is None

    app.train_tabs[2].invoke()
    yield "trial control", lambda: app.trial_button.instate(("!disabled",))
    app.actual_template_example.invoke()
    require("实际 Alpha 模板匹配 · 独立合成样例 · 手势 12" in app.trial_info.get(),
            "Frozen program did not run the actual Alpha matcher")
    app.trial_button.invoke()
    yield "demo trial ready", lambda: app.manual_state == "ready" and app.session
    app.begin_button.invoke()
    yield "demo trial motion", lambda: app.session and len(app.session.recording) >= 475
    app.end_button.invoke()
    yield "demo classification", lambda: app.last_trial and app.last_trial.get("diagnostic_status") == "complete"
    require(app.last_trial["model"]["simulated"] and "预设演示" in app.phase.get(), "Demo classification label missing")
    yield "trial stop available", lambda: not app.critical and app.task_cancel.instate(("!disabled",))
    with app.connection_epoch.lifetime.write():
        app.task_cancel.invoke()
        require(app.cancel.is_set(), "The trial stop control did not cancel")
    yield "demo trial closed", lambda: app.busy is None

    app.nav_buttons["模型与固件"].invoke()
    original_boot = app.boot()
    yield "template action available", lambda: app.demo_templates.instate(("!disabled",))
    app.demo_templates.invoke()
    yield "template synchronization", lambda: linked() and app.current_caps.get("simulation_template")
    template = app.current_caps["simulation_template"]
    writes = app.device_access.writes
    require(template["slots"] == [12] and template["seconds"] == 5 and len(template["sha256"]) == 64
            and app.boot() > original_boot and writes["template_installs"] == 1, "Wrong template readback")
    caps = app.current_caps
    require(caps["capture_max_motion_ms"] == caps["inference_max_motion_ms"] == 5000, "Wrong duration readback")

    bad_image = profile / "alpha-invalid.bin"
    bad_image.write_bytes(b"invalid Alpha test image")
    original_picker = filedialog.askopenfilename
    filedialog.askopenfilename = lambda **_kwargs: str(bad_image)
    try:
        invoke(app.pages["模型与固件"], "选择固件文件…")
    finally:
        filedialog.askopenfilename = original_picker
    yield "invalid firmware preflight", lambda: settled() and "ESP32-S3" in app.task_text.get()
    require(not app.prepared and writes["firmware_uploads"] == 0, "Invalid preflight wrote firmware")
    fault("receipt_lost")
    app.demo_upgrade.invoke()
    yield "valid firmware preflight", lambda: settled() and app.prepared
    app.install_button.invoke()
    yield "lost firmware receipt", lambda: settled() and app.pending and app.pending["stage"] == "uncertain"
    require(app.install_button.instate(("disabled",)), "Lost receipt permits duplicate write")
    app.global_check.invoke()
    yield "firmware read-only reconciliation", lambda: settled() and app.pending and app.pending["stage"] == "verified"
    require(writes["firmware_uploads"] == 1, "Recovery uploaded again")
    panel.recover_button.invoke()
    fault("wrong_version")
    app.demo_upgrade.invoke()
    yield "prepare second firmware", lambda: settled() and app.prepared
    app.install_button.invoke()
    yield "wrong firmware readback", lambda: settled() and app.last_verification is not None
    require(app.last_verification["checks"]["模拟固件版本"] is False and app.pending["stage"] != "verified"
            and writes["firmware_uploads"] == 2, "Wrong firmware was verified or retried")

    app.device_mode_button.invoke()
    require(not app.simulated and real_marker.read_bytes() == b"real-profile-marker", "Real profile altered")
    feedback = app.feedback_records
    feedback.store.describe(capture["id"], f"Alpha {SECRET}", feedback.redact_description)
    feedback.store.export(profile / "windows-ci-feedback.zip", [overview["id"], capture["id"]])
    facts.update({"template_installs": writes["template_installs"], "firmware_uploads": writes["firmware_uploads"],
                  "adopted_samples": 1, "capture_limit_ms": caps["capture_max_motion_ms"],
                  "scenario": "local simulator"})


def start(app, profile, state):
    """Run a single fixed script in a dedicated acceptance process."""
    # On some Windows versions platform.uname falls back to running cmd /c ver.
    # Resolve actual OS metadata before isolating the simulator and its F8 capture.
    platform.uname()
    facts = {"external_attempts": 0, "blocked_events": [], "steps": []}
    old_ask = messagebox.askyesno
    old_conflict = messagebox.askyesnocancel
    old_report = app.report

    def isolate(event, _args):
        if event.startswith("socket.") or event in {"subprocess.Popen", "os.startfile"}:
            facts["external_attempts"] += 1
            facts["blocked_events"].append(event)
            raise RuntimeError(f"Unexpected external access in simulation: {event}")

    def confirm(title, *args, **kwargs):
        return True if title in {"保存设备设置", "同步模拟模板", "安装固件"} else old_ask(title, *args, **kwargs)

    def confirm_conflict(title, *args, **kwargs):
        return True if title == "解决同一手势的修改冲突" else old_conflict(title, *args, **kwargs)

    def confirm_binding(title, text, confirm=False):
        return True if confirm and title.startswith("确认保存 ") else old_report(title, text, confirm)

    sys.addaudithook(isolate)
    messagebox.askyesno = confirm
    messagebox.askyesnocancel = confirm_conflict
    app.report = confirm_binding
    scenario = exercise(app, profile, facts)
    label = "start"
    predicate = lambda: True
    deadline = monotonic() + 15

    def tick():
        nonlocal label, predicate, deadline
        try:
            if predicate():
                if label != "start":
                    facts["steps"].append(label)
                label, predicate = next(scenario)
                state.update(status="running", step=label)
                deadline = monotonic() + 15
            elif monotonic() >= deadline:
                raise AssertionError(f"{label}: {app.task_text.get()} | {app.feedback.get()}")
        except Exception as error:
            messagebox.askyesno = old_ask
            messagebox.askyesnocancel = old_conflict
            app.report = old_report
            if isinstance(error, StopIteration) and not facts["external_attempts"]:
                state.update(status="passed", **facts)
            else:
                state.update(status="failed", error=str(error), **facts)
            return
        app.root.after(20, tick)

    app.root.after_idle(tick)
