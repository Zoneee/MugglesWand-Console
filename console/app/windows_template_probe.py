"""Acceptance-only replay through the frozen Console's computer-template tab."""
import json
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from tkinter import filedialog, messagebox

from console.inference.template_library import IMPORTED, TemplateLibrary, example_window
from console.storage.io import atomic_json


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


def fingerprint(directory):
    return {file.relative_to(directory).as_posix(): sha256(file.read_bytes()).hexdigest()
            for file in sorted(directory.rglob("*")) if file.is_file()}


@contextmanager
def response(module, method, title, answer):
    """Supply only the dialog response. The product still opens and validates the file."""
    original = getattr(module, method)
    calls = []

    def choose(*args, **kwargs):
        actual = kwargs.get("title", args[0] if args else None)
        require(actual == title, f"Expected dialog {title}, got {actual}")
        calls.append(actual)
        return answer

    setattr(module, method, choose)
    try:
        yield
        require(calls == [title], f"Expected one {title} dialog, got {calls}")
    finally:
        setattr(module, method, original)


def file_selection(pane, filename):
    with response(filedialog, "askopenfilename", "打开已校准的三轴记录", filename):
        pane.open.invoke()


def confirm(button, title, answer=True):
    with response(messagebox, "askyesno", title, answer):
        button.invoke()


def record(pane, label, direction=None):
    if direction is not None:
        pane.input.current(direction)
    pane.begin.invoke()
    yield f"{label}: full playback", lambda: "完整动作已录到" in pane.status.get()
    pane.end.invoke()
    yield f"{label}: staged preview", lambda: pane.preview is not None and pane.trial.instate(("!disabled",))


def prepare(pane, library, directory, facts):
    legacy = directory / "12.csv"
    legacy.write_bytes(b"0,1,2\n")
    complete = directory / "calibrated.json"
    complete.write_text(json.dumps(example_window(2, 0)), encoding="utf-8")
    missing = directory / "missing-gy.json"
    damaged = example_window(2, 0)
    del damaged["frames"][0]["gy"]
    missing.write_text(json.dumps(damaged), encoding="utf-8")
    raw = {file.name: sha256(file.read_bytes()).hexdigest() for file in (legacy, complete, missing)}
    require(not library.records(), "Template acceptance did not start with an empty library")

    yield from record(pane, "first slot 0 recording", 0)
    require(pane.points and not library.root.exists(), "Preview wrote a template before adoption")
    pane.adopt.invoke()
    target, = library.records(0)
    yield from record(pane, "second slot 0 recording", 2)
    require(library.records(0) == (target,), "Second preview replaced the existing template")
    pane.adopt.invoke()
    peer, = (item for item in library.records(0) if item.id != target.id)
    require(pane._saved_points() == peer.points, "Selected saved trajectory was not shown")

    pane.next.invoke()
    yield from record(pane, "slot 1 recording", 0)
    pane.adopt.invoke()
    conflict_peer, = library.records(1)
    untouched = fingerprint(library.root / "1")
    yield from record(pane, "cross-slot trial", 0)
    pane.trial.invoke()
    match = pane.match_result
    require(match is not None and match.reason == "ambiguous_slots" and match.slot is None,
            "Actual Alpha ran without the expected cross-slot rejection")
    candidates = [(item.slot, item.similarity) for item in match.candidates]
    require(candidates == [(0, 100.0), (1, 100.0)] and "跨槽冲突 · 拒识" in pane.detail.get(),
            "Cross-slot candidates or visible rejection differ")
    pane.discard.invoke()
    pane.previous.invoke()

    target_index = next(index for index, item in enumerate(pane.saved) if item.id == target.id)
    pane.template_picker.current(target_index)
    pane.template_picker.event_generate("<<ComboboxSelected>>")
    yield from record(pane, "slot 0 replacement", 1)
    before = fingerprint(library.root)
    confirm(pane.replace, "确认替换选中模板", False)
    require(fingerprint(library.root) == before and "已取消替换" in pane.status.get(),
            "Cancel replacement wrote a template or lost its preview")
    confirm(pane.replace, "确认替换选中模板")
    replaced, = (item for item in library.records(0) if item.id == target.id)
    require(replaced.points != target.points and peer in library.records(0),
            "Replacement did not retain its ID or overwrote the neighboring template")
    before = fingerprint(library.root)
    confirm(pane.delete, "删除选中模板", False)
    require(fingerprint(library.root) == before and "已取消删除" in pane.status.get(), "Cancel delete wrote a template")
    confirm(pane.delete, "删除选中模板")
    require(library.records(0) == (peer,) and library.records(0, deleted=True) == (replaced,),
            "Delete did not move only its selected template")

    before = fingerprint(library.root)
    file_selection(pane, "")
    require("已取消选择记录" in pane.status.get(), "File selection cancellation was not observed")
    file_selection(pane, str(missing))
    require(pane.clip is None and "未载入新文件" in pane.status.get() and "重录" in pane.status.get(),
            "Incomplete historical input was not visibly rejected")
    require(fingerprint(library.root) == before, "Rejected historical input wrote templates")
    file_selection(pane, str(complete))
    yield from record(pane, "calibrated historical replay")
    require(pane.adopt.instate(("disabled",)) and fingerprint(library.root) == before,
            "Historical preview bypassed trial or wrote templates")
    pane.trial.invoke()
    require(pane.match_result is not None and pane.match_result.reason == "no_templates"
            and "实际 Alpha 匹配 · 导入三轴" in pane.detail.get() and pane.adopt.instate(("!disabled",)),
            "Historical replay did not unlock confirmation through a real trial")
    confirm(pane.adopt, "确认导入模板", False)
    require("已取消导入" in pane.status.get() and fingerprint(library.root) == before,
            "Cancel import wrote a template")
    confirm(pane.adopt, "确认导入模板")
    imported, = (item for item in library.records(0) if item.source == IMPORTED)
    require(imported.window == json.loads(complete.read_bytes()) and peer in library.records(0),
            "Confirmed import did not preserve the calibrated observation and the neighboring template")
    require(len(library.records()) == 3 and library.records(1) == (conflict_peer,)
            and fingerprint(library.root / "1") == untouched and library.records(deleted=True) == (replaced,),
            "Managing slot 0 changed slot 1")
    prepared = fingerprint(library.root)
    pane.sync.invoke()
    require("同步预览" in pane.detail.get() and peer.id in pane.detail.get() and imported.id in pane.detail.get()
            and target.id not in pane.detail.get() and fingerprint(library.root) == prepared,
            "Read-only sync preview changed storage or listed incorrect records")
    require(all(sha256((directory / file).read_bytes()).hexdigest() == digest for file, digest in raw.items()),
            "An original input was overwritten")
    facts.update(template_id=target.id, peer_id=peer.id, other_slot_id=conflict_peer.id, imported_id=imported.id,
                 raw_sha256=raw, template_sha256=prepared,
                 actual_match={"reason": match.reason, "slot": match.slot, "candidates": candidates})


def restore(pane, library, directory, prior, facts):
    identity = prior["template_id"]
    deleted = f"0/{identity}.deleted"
    restored = f"0/{identity}.json"
    require(fingerprint(library.root) == prior["template_sha256"], "Saved templates changed across launcher restart")
    require([item.id for item in library.records(0, deleted=True)] == [identity]
            and pane.restore.instate(("!disabled",)), "Reopened panel cannot restore the deleted template")
    pane.restore.invoke()
    expected = dict(prior["template_sha256"])
    expected[restored] = expected.pop(deleted)
    require(fingerprint(library.root) == expected and "已恢复" in pane.status.get()
            and not library.records(0, deleted=True) and pane._saved_points(),
            "Restore altered other files or did not select its trajectory")
    require(all(sha256((directory / file).read_bytes()).hexdigest() == digest
                for file, digest in prior["raw_sha256"].items()), "Original files changed after restart")
    pane.sync.invoke()
    require(identity in pane.detail.get() and fingerprint(library.root) == expected,
            "Restored template is absent from the read-only sync preview")
    facts.update(restored_id=identity, restored_sha256=expected[restored], original_inputs_unchanged=True,
                 other_templates_unchanged=True)


def exercise_templates(app, profile, facts, phase):
    """Run one phase in its own GUI process against a dedicated, offline sample directory."""
    require(not app.linked and phase in ("prepare", "restore"), "PC-template acceptance requires an offline profile")
    directory = profile / "my-gesture-data" / "windows-ci-pc-templates"
    checkpoint = profile / "windows-ci-pc-template-checkpoint.json"
    library = TemplateLibrary(directory)
    bindings = fingerprint(app.drafts)
    loaded_bindings = deepcopy(getattr(app, "_bindings", None))
    app.directory.set(str(directory))
    app.seconds.set("3")
    app.nav_buttons["手势训练"].invoke()
    next(button for button in app.train_tabs if button.cget("text") == "电脑模板").invoke()
    pane = app.template_practice
    yield "open computer-template tab", lambda: pane.winfo_ismapped() and app.train_section.get() == "电脑模板"
    require(pane.slots.current() == 0, "Computer-template acceptance must open at slot 0")
    if phase == "prepare":
        directory.mkdir(parents=True, exist_ok=False)
        require(not checkpoint.exists(), "Unexpected existing PC-template checkpoint")
        yield from prepare(pane, library, directory, facts)
    else:
        prior = json.loads(checkpoint.read_bytes())
        require(bindings == prior["bindings"], "Binding drafts changed across launcher restart")
        restore(pane, library, directory, prior, facts)
    require(fingerprint(app.drafts) == bindings and getattr(app, "_bindings", None) == loaded_bindings
            and not app.linked, "Computer-template acceptance altered bindings or connected a device")
    facts.update(phase=phase, bindings_unchanged=True)
    if phase == "prepare":
        atomic_json(checkpoint, dict(facts, bindings=bindings))
