"""Device-scoped binding editor. Only the explicit commit function writes to a wand."""

from copy import deepcopy
import json
import os
from pathlib import Path
import re

from console.capture.gestures import GESTURES
from console.device.device_client import DeviceError
from console.device.identity import DeviceChanged, inspect_device, state_boot, verify_boot
from console.bindings.effects import FUNCTIONS, LIGHTS, THEME_IDS, validate_bindings, validate_params, brightness_percent
from console.storage.io import atomic_json


_MODIFIERS = set(
    """ctrl control leftctrl lctrl rightctrl rctrl shift leftshift lshift rightshift rshift
alt option opt leftalt lalt rightalt ralt altgr win windows cmd command gui super meta leftwin lwin rightwin rwin""".split()
)
_KEYS = set(
    """enter return esc escape tab backspace space delete del insert ins home end pageup pgup pagedown pgdn
left right up down capslock numlock scrolllock printscreen pause menu comma minus equal leftbracket rightbracket
backslash semicolon apostrophe grave dot slash plus leftparen rightparen""".split()
) | {f"f{i}" for i in range(1, 13)}
_MEDIA = {"playpause", "next", "prev", "previous"}


def validate_keys(sequence):
    """Mirror the BLE key names, modifier rule and optional hold/delay syntax."""
    pieces = re.split(r"(,+)(?![^()]*\))", sequence.lower())
    for index, token in enumerate(pieces):
        if index % 2:
            if len(token) % 2 == 0:
                raise ValueError("按键之间的逗号个数应为奇数")
            continue
        match = re.fullmatch(r"([^()]+)(?:\((?:([0-9]{0,5}),([0-9]{0,5}))?\))?", token)
        if not match or any(int(n or 0) > 10000 for n in match.groups()[1:]):
            raise ValueError("请检查按键及时间，例如 f5(50,200)，时间最多 10000 ms")
        base = match[1]
        if base in _MEDIA:
            continue
        combo = base.startswith("[") and base.endswith("]")
        keys = base[1:-1].split("+") if combo else [base]
        ordinary = [k for k in keys if k not in _MODIFIERS]
        if len(ordinary) > 1:
            raise ValueError("一个组合键只能含一个普通键")
        for key in ordinary:
            if key not in _KEYS and not (len(key) == 1 and key not in "[]" and " " <= key <= "~"):
                raise ValueError("未知蓝牙按键，请用选键或 [ctrl+c] 格式")


def validate_row(row):
    fn = row["function"]["type"]
    arg = row["function"]["parameter"]
    kind = row["light"]["type"]
    if fn not in FUNCTIONS or kind not in LIGHTS:
        raise ValueError("不支持的功能或灯效")
    if "\0" in arg or len(arg.encode()) > 127:
        raise ValueError("功能参数须在 127 字节内且不含空字符")
    if fn in ("none", "ble_mouse", "ble_knob") and arg:
        raise ValueError("此功能不需要功能参数")
    if fn in ("ble_mouse", "ble_knob") and kind == "pov":
        raise ValueError("鼠标、旋钮和光绘不能同时占用传感器")
    if fn == "ha" and not re.fullmatch(r"[a-z0-9_]{1,31}", arg):
        raise ValueError("HA 事件名须为 1～31 个小写字母、数字或下划线")
    if fn == "espnow":
        if (
            not re.fullmatch(r"(?:0[xX][0-9A-Fa-f]{1,2}|0[0-7]*|[1-9]\d*)", arg)
            or int(arg, 8 if re.fullmatch("0[0-7]+", arg) else 0) > 255
        ):
            raise ValueError("ESP-NOW 信号须为 0～255 或 0x00～0xFF")
    if fn == "ble_keyboard":
        validate_keys(arg)
    params = validate_params(kind, row["light"]["params"])
    if kind in THEME_IDS:
        row["light"]["params"]["colors"] = [c.upper() for c in params["colors"]]
    return row


def row_text(row, assets=()):
    fn = row["function"]
    light = row["light"]
    p = light["params"]
    parts = [FUNCTIONS[fn["type"]] + (" " + fn["parameter"] if fn["parameter"] else "")]
    if light["type"] == "pov":
        parts.append(
            next((a["name"] for a in assets if a["id"] == p.get("asset_id")), p.get("asset_id", "光绘"))
        )
    else:
        parts.append(LIGHTS[light["type"]])
    if "brightness" in p:
        parts.append(brightness_percent(p["brightness"]) + "%")
    if "reverse" in p:
        parts.append("反向" if p["reverse"] else "正向")
    if "duration_ms" in p:
        parts.append(f"{p['duration_ms'] / 1000:g} 秒")
    return ("已禁用 · " if not row["enabled"] else "") + " · ".join(parts)


def changes(before, after, assets):
    names = dict(
        colors="颜色",
        duration_ms="时长 ms",
        period_ms="周期 ms",
        tail="拖尾",
        direction="方向",
        brightness="亮度",
        start_led="起始灯珠",
        end_led="结束灯珠",
        asset_id="图案",
        reverse="反向播放",
    )
    lines = []
    for old, new in zip(before, after):
        if old == new:
            continue
        n = new["id"]
        lines.append(f"{n} · {GESTURES[n]}\n    {row_text(old, assets)}\n → {row_text(new, assets)}")
        a, b = old["light"]["params"], new["light"]["params"]
        for k in names:
            if k not in a or k not in b:
                continue
            if a[k] != b[k] and k not in ("brightness", "asset_id", "reverse", "duration_ms"):
                lines.append(f"    {names[k]}   {a[k]} → {b[k]}")
    return "\n\n".join(lines)


def asset_hash(asset):
    return asset.get("sha256") or asset.get("hash")


def asset_map(assets):
    return {a["id"]: asset_hash(a) for a in assets}


class Draft:
    def __init__(self, folder, identity):
        if not re.fullmatch("[0-9a-fA-F]{12}", identity):
            raise ValueError("设备未核实，无法打开绑定草稿")
        self.identity = identity
        self.path = Path(folder) / (identity + ".json")
        self.base = None
        self.edits = {}
        self.conflicts = set()
        self.assets = []
        self.uncertain = False
        if self.path.is_file():
            saved = json.loads(self.path.read_text(encoding="utf8"))
            if saved["device_id"] != identity:
                raise ValueError("草稿设备身份不一致")
            self.base = validate_bindings(saved["base"])
            self.edits = {int(k): v for k, v in saved["edits"].items()}
            self.assets = saved["assets"]
            self.conflicts = set(saved["conflicts"])
            self.uncertain = saved.get("uncertain", False)

    def persist(self):
        atomic_json(
            self.path,
            dict(
                device_id=self.identity,
                base=self.base,
                edits=self.edits,
                assets=self.assets,
                conflicts=sorted(self.conflicts),
                uncertain=self.uncertain,
            ), newline=os.linesep,
        )

    def reconcile(self, new, assets):
        """Three-way merge. Absorb acknowledged saves, never auto-pick a conflicting row."""
        new = validate_bindings(new)
        for n, edit in list(self.edits.items()):
            old, remote = self.base["bindings"][n], new["bindings"][n]
            if remote == edit.get("row") and not edit.get("error") and not self.missing(n, assets):
                self.drop(n)
            elif remote != old:
                self.conflicts.add(n)
                edit.setdefault("ancestor", old)
        self.base = new
        self.assets = deepcopy(assets)
        self.uncertain = False
        self.persist()

    def drop(self, n):
        self.edits.pop(n, None)
        self.conflicts.discard(n)

    def edit(self, n, row, raw=None, error="", digest=None):
        before = self.base["bindings"][n]
        if (
            row == before
            and not error
            and (not digest or digest == asset_map(self.assets).get(row["light"]["params"].get("asset_id")))
        ):
            self.drop(n)
        else:
            self.edits[n] = dict(
                row=deepcopy(row),
                raw=deepcopy(raw),
                error=error,
                digest=digest,
                ancestor=self.edits.get(n, {}).get("ancestor", before),
            )

    def row(self, n):
        return self.edits.get(n, {}).get("row") or self.base["bindings"][n]

    def missing(self, n, assets=None):
        entry = self.edits.get(n, {})
        row = self.row(n)
        if row["light"]["type"] != "pov":
            return False
        key = row["light"]["params"]["asset_id"]
        installed = asset_map(self.assets if assets is None else assets).get(key)
        return not installed or bool(entry.get("digest") and entry["digest"] != installed)

    def problem(self, n):
        if n in self.conflicts:
            return "与杖上版本冲突，请先选择保留哪一份"
        if self.edits.get(n, {}).get("error"):
            return self.edits[n]["error"]
        if self.missing(n):
            return "仅本地或图案版本不同，请先安装光绘"
        return ""

    def table(self):
        doc = deepcopy(self.base)
        for n in range(13):
            if self.problem(n):
                raise ValueError(f"手势 {n} · {self.problem(n)}")
            row = validate_row(deepcopy(self.row(n)))
            if n in self.edits:
                doc["bindings"][n] = row
        return validate_bindings(doc)

    def payload(self):
        doc = self.table()
        return dict(expected_revision=doc["revision"], bindings=doc["bindings"])


def read_table(client, expected):
    caps = inspect_device(client, expected)
    result = dict(
        identity=caps["device_id"],
        caps=caps,
        runtime=caps.get("runtime_version") == 1,
        bindings=validate_bindings(client.bindings()),
        catalog=client.effects(),
        pov=client.pov_catalog(),
        state=client.state(),
        settings=client.settings(),
    )
    verify_boot(client, state_boot(result["state"]))
    if inspect_device(client, caps["device_id"]).get("pov_library_sha256") != caps.get("pov_library_sha256"):
        raise DeviceError("读取期间设备素材变化，请重新读取")
    return result


def commit(client, identity, payload, library_hash, *, baseline=None, expected_boot=None):
    caps = inspect_device(client, identity)
    if library_hash and caps.get("pov_library_sha256") != library_hash:
        raise DeviceError("设备光绘库已变化，请重新读取后核对")
    state = client.state()
    if expected_boot is not None and state_boot(state) != expected_boot:
        raise DeviceChanged("魔杖已重启，请重新读取绑定后确认保存。")
    if (
        state.get("session_id")
        or state.get("transitioning")
        or state["actual_mode"] in ("view", "capture", "trial", "pov", "mouse", "knob", "ota")
    ):
        raise DeviceError("魔杖正在工作，请先结束当前会话或退出特殊模式")
    live = validate_bindings(client.bindings())
    if live["revision"] != payload["expected_revision"] or (
        baseline is not None and live["bindings"] != baseline["bindings"]
    ):
        return "conflict", live
    if live.get("config_error") and not payload.get("reset"):
        raise DeviceError("绑定记录损坏，请先明确选择恢复")
    ids = asset_map(client.pov_catalog()["assets"])
    for row in payload["bindings"]:
        validate_row(row)
        if row["light"]["type"] == "pov" and row["light"]["params"]["asset_id"] not in ids:
            raise DeviceError("光绘未安装")
    verify_boot(client, state_boot(state))
    if inspect_device(client, identity).get("pov_library_sha256") != caps.get("pov_library_sha256"):
        raise DeviceError("设备光绘库已变化，请重新读取后核对")
    body = deepcopy(payload)
    if caps.get("management_version"):
        boot = state_boot(state)
        if boot is None:
            raise DeviceError("未取得设备启动标识，请重新检查")
        body.update(device_id=identity, boot_id=boot)
    try:
        response = validate_bindings(client.save_binding(body))
    except (DeviceError, OSError, ValueError) as exc:
        if isinstance(exc, DeviceError) and exc.status in (400, 422, 503):
            raise
        response = None
    # A timeout is not evidence of failure. Only a read may settle it.
    try:
        inspect_device(client, identity)
        current = validate_bindings(client.bindings())
        verify_boot(client, state_boot(state))
        inspect_device(client, identity)
    except (DeviceError, OSError, ValueError):
        return "unknown", None
    if current.get("config_error"):
        return "unknown", None
    if current["bindings"] == payload["bindings"] and current["revision"] == payload["expected_revision"] + 1:
        if response is None or (
            current["revision"] == response["revision"] and current["bindings"] == response["bindings"]
        ):
            return "saved", current
        return "unknown", None
    return ("conflict", current) if current["revision"] != payload["expected_revision"] else ("unknown", None)
