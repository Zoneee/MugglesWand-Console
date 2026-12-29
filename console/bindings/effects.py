"""Pure binding editor transforms. Wire IDs stay 0..12 throughout the UI."""
from __future__ import annotations

from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import tempfile

FUNCTIONS = {"none": "无功能", "espnow": "ESP-NOW", "ble_keyboard": "蓝牙按键",
             "ble_mouse": "鼠标模式", "ble_knob": "音量旋钮", "ha": "Home Assistant"}
LIGHTS = {"none": "无灯效", "lumos": "荧光闪烁", "stupefy": "昏昏倒地",
          "expelliarmus": "除你武器", "patronus": "呼神护卫", "protego": "盔甲护身",
          "incendio": "火焰熊熊", "accio": "飞来咒", "hogwarts": "学院光带",
          "pov": "光绘", "illumination_toggle": "照明开关", "lights_off": "关闭装饰灯",
          "legacy_flow": "原版流光", "legacy_blink": "原版闪烁", "legacy_ha": "原版 HA 提示"}
THEME_IDS = ("lumos", "stupefy", "expelliarmus", "patronus", "protego", "incendio", "accio", "hogwarts")
COLOR_BINDINGS = ("patronus", "builtin.lumos", "builtin.nox", "stupefy", "incendio",
                  "accio", "expelliarmus", "builtin.rainbow", "lumos", "hogwarts",
                  "builtin.star", "protego", "builtin.muggleswand")
DIRECTIONS = {"forward": "握柄 → 杖尖", "reverse": "杖尖 → 握柄"}


def effect_directions(kind):
    # For the four colour bands, firmware advances the colour index at each
    # fixed position. A given band thus travels against the LED index order.
    if kind == "hogwarts":
        return {"forward": DIRECTIONS["reverse"], "reverse": DIRECTIONS["forward"]}
    return DIRECTIONS


def brightness_percent(value):
    if value == 64:
        return "25"
    return f"{int(value)*100/255:.1f}".rstrip("0").rstrip(".") if value else "0"


def brightness_wire(value):
    try:
        number = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("亮度须为 0～100%") from exc
    if not math.isfinite(number) or not 0 <= number <= 100:
        raise ValueError("亮度须为 0～100%")
    return int(math.floor(number*255/100+.5))


def default_params(kind):
    """Bundled preview defaults; connected devices supply their own catalog."""
    if kind not in THEME_IDS:
        raise ValueError("未知主题灯效")
    value = dict(colors=["#FFF4D6"], duration_ms=2400, period_ms=1000, brightness=64,
                 start_led=1, end_led=40, tail=8, direction="forward")
    value.update({
        "lumos": dict(start_led=38),
        "stupefy": dict(colors=["#FF3040"], duration_ms=600),
        "expelliarmus": dict(colors=["#FF3B30", "#FFC247"], duration_ms=900, tail=6),
        "patronus": dict(colors=["#A8E9FF"], period_ms=1800, duration_ms=3600),
        "protego": dict(colors=["#BFDFFF"], duration_ms=1200),
        "incendio": dict(colors=["#FF4800", "#FFB000"], period_ms=400),
        "accio": dict(colors=["#B874FF"], duration_ms=900, direction="reverse"),
        "hogwarts": dict(colors=["#C92B38", "#218B54", "#356AD3", "#EAB83B"], duration_ms=4000, period_ms=2000),
    }[kind])
    return value


def editable_params(kind):
    common = ("colors", "brightness", "duration_ms", "start_led", "end_led")
    return common + (("tail", "direction") if kind in ("stupefy", "expelliarmus", "accio")
                     else ("period_ms", "direction") if kind == "hogwarts"
                     else ("period_ms",) if kind in ("patronus", "incendio") else ())


def render_effect(kind, params, elapsed_ms, seed=1):
    """41-pixel preview of the portable LightEffects.cpp algorithm, seed fixed by default."""
    value = validate_params(kind, params)
    result = [(0, 0, 0)]*41
    if kind not in THEME_IDS or elapsed_ms < 0 or elapsed_ms >= value["duration_ms"]:
        return result
    elapsed = int(elapsed_ms)
    phase = elapsed/value["duration_ms"]
    colors = [int(color[1:], 16) for color in value["colors"]]
    span = value["end_led"]-value["start_led"]+1
    for i in range(value["start_led"], value["end_led"]+1):
        pos = value["end_led"]-i if value["direction"] == "reverse" else i-value["start_led"]
        color, level = colors[0], 1.
        if kind == "lumos":
            level = phase/.05 if phase < .05 else (1-phase)/.125 if phase > .875 else 1.
        elif kind in ("stupefy", "expelliarmus", "accio"):
            local = phase
            if kind == "expelliarmus":
                local = phase*2 % 1
                color = colors[(1 if phase >= .5 else 0) % len(colors)]
            distance = local*(span+value["tail"])-pos
            level = 1-distance/value["tail"] if 0 <= distance <= value["tail"] else 0.
        elif kind == "patronus":
            level = .12+.88*(.5-.5*math.cos(2*math.pi*(elapsed % value["period_ms"])/value["period_ms"]))
        elif kind == "protego":
            distance = abs(pos-(span-1)*.5)
            level = (1. if distance <= phase/.42*span*.5 else 0.) if phase < .42 else (1-phase)/.58
        elif kind == "incendio":
            tick = value["period_ms"]//4
            hashed = (seed ^ ((elapsed//tick)*0x9E3779B9) ^ pos) & 0xffffffff
            hashed ^= hashed >> 16; hashed = (hashed*0x7feb352d) & 0xffffffff
            hashed ^= hashed >> 15; hashed = (hashed*0x846ca68b) & 0xffffffff
            hashed ^= hashed >> 16
            color = colors[(hashed >> 8) % len(colors)]
            level = .35+.65*(1-(elapsed % tick)/tick) if hashed % 7 == 0 else 0.
        elif kind == "hogwarts":
            color = colors[((pos*len(colors)//span)+(elapsed*len(colors)//value["period_ms"])) % len(colors)]
        result[i] = tuple(max(0, min(255, int(math.floor(((color >> shift) & 255)*level*value["brightness"]/255+.5)))) for shift in (16, 8, 0))
    return result


def validate_bindings(document):
    if (not isinstance(document, dict) or document.get("schema_version") != 2
            or type(document.get("revision")) is not int or document["revision"] < 0):
        raise ValueError("绑定响应缺少版本，不能编辑。")
    rows = document.get("bindings")
    if not isinstance(rows, list) or len(rows) != 13:
        raise ValueError("设备必须返回全部 13 个手势绑定。")
    if sorted(row.get("id") for row in rows if isinstance(row, dict) and type(row.get("id")) is int) != list(range(13)):
        raise ValueError("绑定编号必须完整且不重复（0～12）。")
    for row in rows:
        if type(row.get("enabled")) is not bool:
            raise ValueError("绑定开关格式无效")
        function, light = row.get("function"), row.get("light")
        if (not isinstance(function, dict) or function.get("type") not in FUNCTIONS
                or not isinstance(function.get("parameter"), str)
                or not isinstance(light, dict) or light.get("type") not in LIGHTS
                or not isinstance(light.get("params"), dict)):
            raise ValueError("设备包含此版本工具不支持的绑定；请更新工具。")
    if not any(row["enabled"] for row in rows):
        raise ValueError("至少保留 1 个启用手势；全部关闭识别请使用设备识别开关。")
    result = deepcopy(document)
    result["bindings"].sort(key=lambda row: row["id"])
    return result


def combination(row):
    function = row["function"]["type"] != "none"
    light = row["light"]["type"] != "none"
    return "功能与灯效" if function and light else "仅功能" if function else "仅灯效" if light else "无功能和灯光"


def color_bindings(document, catalog, assets):
    """Build a complete light-only edit. The caller owns persistence and revision checks."""
    value = validate_bindings(document)
    if value.get("config_error"):
        raise ValueError("请先恢复损坏的绑定记录。")
    themes = {item["type"]: item["defaults"] for item in catalog["effects"] if item["type"] in THEME_IDS}
    installed = {a["id"]: a for a in assets}
    choices = list(COLOR_BINDINGS)
    if not all(key in installed for key in choices[1:3]):
        from console.bindings.pov_library import private_releases
        for release in private_releases().values():
            if all(a["id"] in installed and a["sha256"] == (
                    installed[a["id"]].get("sha256") or installed[a["id"]].get("hash")
            ) for a in release["assets"]):
                choices[1:3] = [a["id"] for a in release["assets"][3:5]]
                break
    for i, which in enumerate(choices):
        if which in THEME_IDS:
            if themes.get(which) != default_params(which):
                raise ValueError(f"请核对设备上的{LIGHTS[which]}预设。")
            kind, params = which, themes[which]
        else:
            if which not in installed:
                raise ValueError(f"设备未安装光绘 {which}")
            kind = "pov"
            params = {"asset_id": which, "reverse": False, "brightness": installed[which]["brightness"]}
        value["bindings"][i] = dict(id=i, enabled=True, function={"type":"none","parameter":""},
                                    light={"type":kind, "params":validate_params(kind,params)})
    return value


def edit_binding(document, number, function_type, parameter, light_type, params, *, enabled=None):
    result = validate_bindings(document)
    if type(number) is not int or number not in range(13):
        raise ValueError("请选择手势 0～12")
    if function_type not in FUNCTIONS or light_type not in LIGHTS:
        raise ValueError("不支持此功能或灯效")
    if function_type in ("ble_mouse", "ble_knob") and light_type == "pov":
        raise ValueError("光绘与鼠标/旋钮都会占用运动传感器，请分配到不同手势。")
    if function_type in ("none", "ble_mouse", "ble_knob"):
        parameter = ""
    if len(parameter.encode("utf-8")) > 127:
        raise ValueError("功能参数过长（最多 127 字节）")
    if enabled is None:
        enabled = result["bindings"][number]["enabled"]
    if type(enabled) is not bool:
        raise ValueError("手势启用状态必须为开关")
    result["bindings"][number] = {"id": number, "enabled": enabled,
        "function": {"type": function_type, "parameter": parameter},
        "light": {"type": light_type, "params": deepcopy(params) if light_type != "none" else {}}}
    return validate_bindings(result)


def validate_params(light_type, params):
    if light_type == "none":
        return {}
    if not isinstance(params, dict):
        raise ValueError("灯效参数必须为对象")
    result = deepcopy(params)
    if light_type == "pov":
        if not isinstance(result.get("asset_id"), str) or not result["asset_id"]:
            raise ValueError("请先选择已安装的光绘素材")
        if type(result.get("brightness")) is not int or not 0 <= result["brightness"] <= 255 or type(result.get("reverse")) is not bool:
            raise ValueError("光绘亮度须为 0～255，反向为开关")
        return result
    if light_type not in THEME_IDS:
        return result  # Preserve migrated legacy parameters until explicitly changed.
    colors = result.get("colors")
    if not isinstance(colors, list) or not 1 <= len(colors) <= 4 or any(not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in colors):
        raise ValueError("颜色需填写 1～4 个 #RRGGBB 色值，以逗号分隔")
    for key, low, high in (("brightness", 0, 255), ("duration_ms", 200, 8000), ("period_ms", 200, 4000),
                           ("start_led", 1, 40), ("end_led", 1, 40), ("tail", 1, 20)):
        if type(result.get(key)) is not int or not low <= result[key] <= high:
            raise ValueError(f"{key} 必须为 {low}～{high} 的整数")
    if result["start_led"] > result["end_led"] or result.get("direction") not in ("forward", "reverse"):
        raise ValueError("灯珠范围或方向无效")
    return result


def load_presets(path):
    path = Path(path)
    if not path.exists():
        return []
    if path.stat().st_size > 131072:
        raise ValueError("个人灯效文件过大")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("presets"), list):
        raise ValueError("个人灯效文件格式无效")
    return _validate_presets(value["presets"])


def _validate_presets(rows):
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("最多保存 64 款个人灯效")
    ids = set()
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                or row["id"] in ids or not isinstance(row.get("name"), str) or not 1 <= len(row["name"]) <= 60
                or row.get("type") not in THEME_IDS):
            raise ValueError("个人灯效名称或标识无效")
        validate_params(row["type"], row.get("params"))
        ids.add(row["id"])
    return deepcopy(rows)


def save_presets(path, rows):
    rows = _validate_presets(rows)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".effects-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump({"schema_version": 1, "presets": rows}, output, ensure_ascii=False, allow_nan=False)
            output.flush(); os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return rows
