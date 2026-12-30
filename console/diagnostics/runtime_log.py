"""4.3 device protocol, history and display vocabulary. No implicit writes."""
from collections import deque
from contextlib import nullcontext
import re
import secrets

from console.capture.gestures import GESTURES
from console.device.device_client import DeviceError, UnsupportedDevice
from console.bindings.effects import FUNCTIONS, LIGHTS

HISTORY_LIMIT = 2000
UPGRADE = "实机触发和运行日志需 4.3 起提供的运行接口。可继续使用魔杖自带网页，升级入口在「模型与固件」。"
ERRORS = {"wrong_device": "魔杖身份已变化，请重新查找。",
          "revision_conflict": "杖上绑定版本已变化，请重新读取绑定。",
          "busy": "采集、临时暂停或特殊模式占用中，请先结束当前操作。",
          "busy_or_stop_failed": "设备忙或停止指令排队失败，请查看运行日志。",
          "unknown_pov_asset": "杖上没有该光绘，请先制作并上传含此图案的固件。",
          "stale_request": "设备重启或操作序号已变化，已阻止重复执行。"}
SOURCES = dict(model="真实手势", simulation="模拟手势", tool="工具触发", preview="编辑试播", console="控制台", sweep="光绘挥动",
               button="实体按钮", system="系统")
CATEGORIES = dict(system="系统", power="电源", network="网络", console="控制台", ble="蓝牙",
                  espnow="ESP-NOW", mqtt="Home Assistant", imu="运动传感器", segment="手势截取",
                  cnn="模型识别", model="模型", binding="手势绑定", light="灯光", pov="光绘",
                  button="实体按钮", config="配置", ota="固件升级", function="功能")
LEVELS = dict(info="信息", ok="成功", warn="提醒", error="错误")
CODES = dict(boot="开机", hardware="硬件初始化", reboot="重启", sleep="休眠", shutdown="关机", idle_sleep="自动休眠",
             charging="开始充电", unplugged="停止充电", battery="剩余电量", started="启动", stopped="已停止",
             ws_connected="网页连接", ws_disconnected="网页断开", tcp_connected="控制通道连接",
             tcp_disconnected="控制通道断开", connected="已连接", disconnected="断开连接",
             queued="已入队", evicted="已丢弃队列事件", submitted="已提交驱动", busy="发送通道忙",
             sent_unconfirmed="已发送，对端执行未确认", published_unconfirmed="已发布，对端执行未确认",
             publish_failed="发布失败", interrupted="执行中断", offline="未连接", not_configured="未配置",
             send_failed="发送失败", channel_blocked="无线信道不兼容", connect_failed="连接失败",
             mode="传感器模式", sample_error="采样异常", phase="动作阶段", incomplete="未形成完整片段",
             segment_white="白色状态灯 · 截取完成，尚未判断类别", invoke_failed="模型推理失败",
             recognized="通过门槛", below_threshold="低于门槛，未执行绑定", binding="读取绑定", executed="已分派",
             no_action="已触发，无绑定效果", disabled="该手势已禁用", blocked="已阻止", accepted="功能请求已接受",
             function_failed="功能失败", light_failed="灯效失败", config_error="绑定配置异常", queue_failed="入队失败",
             render="开始输出", completed="播放完成", replaced="被新效果覆盖", stop_request="请求停止效果",
             enter="进入光绘模式", settling="请稍停稳", armed="紫灯常亮，等待挥动", motion="检测到挥动",
             timeout="10 秒未挥动，已超时", played_once="光绘单次播放完成", exit="退出光绘模式",
             indicator_failed="提示灯启动失败", play_failed="播放失败", cancelled="已取消",
             session_finished="运动会话结束", session_interrupted="运动会话中断", bindings="绑定保存",
             settings="开关保存", request_denied="设备拒绝操作", requested="请求升级", maintenance="进入升级模式",
             receiving="正在接收", failed="失败", single="单击 · 退出特殊模式", double="双击 · 切换网络",
             triple="三击", long_press="长按 · 关机", got_ip="取得 IP", recovered="已恢复",
             lost_ip="失去 IP", ap_ready="热点就绪", ap_start="启动热点", connect_requested="尝试连接",
             client_join="热点客户端加入", client_leave="热点客户端离开", driver_recovered="驱动恢复",
             sta_start="启动家庭 Wi-Fi", retry="准备重连", missing_config="未配置家庭 Wi-Fi",
             settings_changed="设置变化", map="手势配置命令", config="配置命令", gesture="模拟手势命令")
MODES = dict(recognition="日常识别", idle="识别未运行", busy="暂不可用", mouse="鼠标模式", knob="旋钮模式", pov="光绘模式")
PHASES = dict(idle="无活动效果", indicator="模式指示", illumination="持续照明", playing="播放中",
              entering="进入光绘", settling="紫灯常亮，请停稳", armed="请挥动一次")
CODES.update(device_config="设备参数保存",sta_disconnected="家庭 Wi-Fi 断开", sta_scan="扫描家庭 Wi-Fi", sta_cached="使用缓存信道",
             connect_timeout="连接超时", sta_mode_failed="家庭 Wi-Fi 启动失败", ap_lost="热点已关闭",
             previous_attempt="上一轮连接", stale_retry_cancelled="已取消过期重连", init_failed="初始化失败",
             peer_failed="添加广播目标失败", invalid_gesture="手势编号错误", mouse_mode="请求鼠标模式",
             knob_mode="请求旋钮模式", mode_exit="已退出特殊模式", ap="请求热点模式", wifi="请求家庭 Wi-Fi",
             network="网络切换命令", button="按键切换", console="控制台切换")
NUMBERS = {"boot_id", "newest", "oldest", "capacity", "dropped"}
PATHS = {"trigger": "/api/gestures/trigger", "preview": "/api/gestures/preview", "stop": "/api/effects/stop"}


EVENT_KEYS = frozenset("ms seq category code count source gesture trigger_id level function light brightness duration_ms a b c confidence threshold inference_ms layer".split())


def _event_fields(row):
    return {key:value for key,value in row.items()
            if key in EVENT_KEYS and type(value) in (int,float,str)}


def _header(data, expected):
    if (data.get("runtime_version") != 1 or not re.fullmatch(r"[0-9a-fA-F]{12}", str(data.get("device_id", "")))
            or (expected and data["device_id"] != expected)):
        raise DeviceError("运行日志身份不匹配，请重新查找魔杖。")
    if any(type(data.get(k)) is not int or data[k] < 0 for k in NUMBERS):
        raise DeviceError("设备日志序号不完整")
    if data["capacity"] not in (0, 64, 256) or data["oldest"] != max(1, data["newest"]-data["capacity"]+1):
        raise DeviceError("设备日志容量或起始序号无效")


def status(client, expected=""):
    try:
        data = client.request("GET", "/api/runtime/status")
    except UnsupportedDevice as exc:
        raise UnsupportedDevice(UPGRADE) from exc
    _header(data, expected)
    for key in ("next_request_id", "bindings_revision", "uptime_ms"):
        if type(data.get(key)) is not int or data[key] < 0:
            raise DeviceError("设备未提供运行状态或绑定版本")
    if not isinstance(data.get("phase"),str) or not isinstance(data.get("mode"),str):
        raise DeviceError("运行状态响应不完整")
    for key in ("current", "prediction", "last"):
        event=data.get(key)
        if event is not None and (not isinstance(event,dict) or type(event.get("gesture")) is not int
                or type(event.get("trigger_id")) is not int or not isinstance(event.get("light"),str)
                or not isinstance(event.get("function"),str) or
                (key=="prediction" and not isinstance(event.get("confidence"),(int,float)))):
            raise DeviceError("设备返回错误的触发状态")
    # Keep the operation receipt for reconciliation only, never export arbitrary
    # extra status keys from a future firmware.
    keep = NUMBERS | {"next_request_id","runtime_version","bindings_revision","uptime_ms","firmware",
                      "event_bytes","debug_enabled","recognition_running","mode","phase","degraded","device_id"}
    result = {k:v for k,v in data.items() if k in keep and type(v) in (int,str,bool)}
    if type(data.get("remaining_ms")) is int:
        result["remaining_ms"]=data["remaining_ms"]
    for key in ("current","prediction","last"):
        if data.get(key):
            result[key]=_event_fields(data[key])
    if isinstance(data.get("receipt"),dict):
        result["receipt"]={k:v for k,v in data["receipt"].items()
                           if k in ("client_token","request_id","trigger_id","outcome","function_ok","light_ok")}
    return result


def execute(client, device, revision, operation, number=None, draft=None, *, trace=None):
    """Consume a per-boot ticket exactly once. A lost reply is read back by nonce."""
    if not device or operation not in PATHS:
        raise DeviceError("请先核对魔杖身份")
    with trace.span("device.preflight") if trace else nullcontext():
        before = status(client, device)
    if before["bindings_revision"] != revision:
        raise DeviceError(ERRORS["revision_conflict"])
    body = dict(device_id=device, boot_id=before["boot_id"], expected_revision=revision,
                request_id=before["next_request_id"], client_token=secrets.randbelow(0xffffffff)+1)
    if operation != "stop":
        if type(number) is not int or number not in range(13):
            raise DeviceError("手势编号必须是 0～12")
        body["gesture"] = number
    if operation == "preview":
        if not draft or draft["id"] != number:
            raise DeviceError("请核对试播的手势编号")
        body["binding"] = draft

    def matches(result):
        return (isinstance(result, dict) and all(result.get(k) == body[k] for k in ("request_id", "client_token"))
                and isinstance(result.get("outcome"), str) and type(result.get("trigger_id")) is int)

    try:
        with trace.span("device.request", request_id=body["request_id"]) if trace else nullcontext():
            reply = client.request("POST", PATHS[operation], body)
        if matches(reply) and reply.get("device_id") == device and reply.get("boot_id") == body["boot_id"]:
            if trace:
                trace.mark("device.receipt")
            return reply
    except DeviceError as exc:
        if exc.status and 400 <= exc.status < 500:
            reason = (exc.payload or {}).get("error")
            raise DeviceError(ERRORS.get(reason, str(exc))) from exc
    try:
        with trace.span("device.readback") if trace else nullcontext():
            after = status(client, device)
        if after["boot_id"] == body["boot_id"] and matches(after.get("receipt")):
            if trace:
                trace.mark("device.readback_matched")
            return dict(after["receipt"], boot_id=after["boot_id"], device_id=device)
    except DeviceError:
        pass
    if trace:
        trace.mark("device.readback_unconfirmed")
    raise DeviceError("未确认实机操作结果，未重发。请查看运行日志，核对后再操作。")


def read_batch(client, device, cursor):
    info = status(client, device)
    ident, boot = info["device_id"], info["boot_id"]
    after = cursor[2] if cursor[:2] == (ident, boot) else 0
    info.pop("receipt",None)
    target = info["newest"]
    rows = []
    for _ in range(22):  # bounded even if the writer runs faster than this reader
        if after >= target:
            break
        page = client.request("GET", f"/api/runtime/events?after={after}")
        _header(page, ident)
        if page["boot_id"] != boot:
            raise DeviceError("读取期间设备重启，请重新读取历史。")
        batch = page.get("events")
        if not isinstance(batch, list) or not batch or len(batch) > 12:
            raise DeviceError("设备运行记录分页异常")
        after = max(after, page["oldest"]-1)
        for item in batch:
            if (not isinstance(item, dict) or item.get("seq") != after+1 or item["seq"] > page["newest"]
                    or any(type(item.get(k)) is not int for k in ("ms", "gesture", "trigger_id"))
                    or any(not isinstance(item.get(k), str) for k in ("source", "category", "code", "level", "function", "light"))):
                raise DeviceError("运行记录不连续或格式错误，已保留原有记录。")
            after += 1
            rows.append(dict(_event_fields(item), device_id=ident, boot_id=boot))
    return info, rows


class Feed:
    def __init__(self):
        self.rows = deque(maxlen=HISTORY_LIMIT)
        self.cursor = ("", None, 0)
        self.gaps = 0

    def accept(self, info, rows):
        key = info["device_id"], info["boot_id"]
        if self.cursor[0] != key[0]:
            self.rows.clear()
            self.gaps = 0
        after = self.cursor[2] if self.cursor[:2] == key else 0
        for row in rows:
            if row["seq"] > after:
                self.gaps += row["seq"]-after-1
                self.rows.append(row)
                after = row["seq"]
        self.cursor = (*key, after)


def gesture_label(n):
    return f"{n} · {GESTURES[n]}" if isinstance(n,int) and 0 <= n < 13 else ""


def label(row):
    f, light = row.get("function","none"), row.get("light","none")
    return " · ".join([FUNCTIONS.get(f,f), "按键提示灯" if light=="button_feedback" else LIGHTS.get(light,light)])


def fields(row):
    """Device uptime remains meaningful across a network outage, unlike receipt time."""
    ms = row["ms"]
    t = f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02}.{ms%1000:03}"
    source, cat, code = row["source"], row["category"], row["code"]
    desc = CODES.get(code,code)
    a,b,c = (row.get(k,0) for k in "abc")
    if cat == "cnn":
        desc += f" · 置信度 {a/1e4:.2f}% · 门槛 {b/1e4:g}% · {c/1000:g} ms"
    elif cat == "binding" and code == "binding":
        desc += f" v{a} · {'启用' if b else '禁用'}"
        if row["light"] != "none":
            desc += f" · #{c:06X}" if row["light"] in LIGHTS else ""
    elif cat == "network":
        if code == "boot":
            desc="初始化网络"
        if a:
            desc+=f" · 原因 {a}" + {200:" 信标超时",201:" 未找到网络",202:" 认证失败"}.get(a,"")
        if b<0:
            desc+=f" · {b} dBm"
        if c:
            desc+=f" · 恢复/等待 {c} ms"
    elif cat == "segment" and code == "phase":
        desc = {0:"等待静止",1:"准备完成",2:"开始运动",3:"收尾",4:"截取完成"}.get(a,desc)
    elif cat=="light" and code in ("completed","stopped","replaced"):
        desc += " · "+{0:"装饰灯",1:"光绘",2:"持续照明",3:"模式提示灯"}.get(a,"灯带")
    elif code == "render":
        if a==3:
            desc="模式提示灯常亮" if row["function"] not in ("ble_mouse","ble_knob") else "模式提示灯"
        elif row.get("duration_ms"):
            desc += f" · {row.get('brightness',0)*100/255:.0f}% · {row['duration_ms']} ms"
    elif code == "battery":
        desc += f" {a}%"
    elif code=="mode":
        desc+=" · "+{-1:"停止",1:"查看数据",2:"手势识别",3:"鼠标",4:"旋钮",5:"光绘",6:"运动通道"}.get(a,str(a))
    elif code == "settings":
        desc += f" v{c} · 识别 {a} · 调试 {b}"
    elif cat == "ota" and code == "completed":
        desc = "写入结束，待重启核对"
    elif code=="hardware":
        desc+=f" · IMU {'正常' if a else '异常'} · 电量计 {'正常' if b else '异常'}"
    elif code=="boot":
        desc+=f" · 复位码 {a} · 容量 {b} 条 · 每条 {c} 字节"
    elif cat=="mqtt" and code in ("published_unconfirmed","publish_failed"):
        desc+=f" · 事件 {'成功' if a else '失败'} · 触发主题 {'成功' if b else '失败'}"
    elif a or b or c:
        desc += f" ({a}, {b}, {c})"
    if row.get("count",1)>1:
        desc += f" ×{row['count']}"
    trigger = f"#{row['trigger_id']}  ·  " if row["trigger_id"] else ""
    names = label(row) if row["function"]!="none" or row["light"]!="none" else ""
    return (t, SOURCES.get(source,source), CATEGORIES.get(cat,cat),
            trigger+gesture_label(row["gesture"]), names, desc)
