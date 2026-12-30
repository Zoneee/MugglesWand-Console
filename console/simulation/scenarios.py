"""Repeatable starting states and faults for the simulation controls."""

SCENARIOS = {
    "home": "家庭网络正常",
    "hotspot": "热点正常",
    "no_device": "无设备",
    "legacy": "旧固件",
    "multiple": "多设备",
    "network_loss": "途中断网",
    "partial_save": "保存失败",
    "capture_error": "采集异常",
    "template_error": "模板安装失败",
    "upload_interrupted": "固件上传中断",
    "new_ip": "重启换 IP",
    "hidden_hotspot": "家庭网可用但热点不可见",
}

FAULTS = {
    "network_loss": "途中断网",
    "partial_save": "部分配置保存失败",
    "binding_conflict": "设备端绑定冲突",
    "capture_error": "采集异常",
    "template_error": "模板安装失败",
    "upload_interrupted": "固件上传中断",
    "receipt_lost": "升级回执丢失",
    "wrong_version": "升级后读回错误版本",
}

# Fault presets arm the failure. Network loss and an address change are
# triggered by the panel after the normal connection has been established.
PRESET_FAULTS = frozenset(SCENARIOS.keys() & FAULTS.keys()) - {"network_loss"}
