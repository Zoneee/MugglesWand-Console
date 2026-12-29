"""Read historical traces and estimate time only for display."""
import csv
import math
from pathlib import Path
import re


def _legacy_frame(index, gx, gz, stream, flags=0):
    return {"seq": index, "t_us": index * 10000, "gx": gx, "gz": gz,
            "stream_id": stream, "dropped": 0, "flags": flags}


def legacy_attempts(directory: Path, gesture: int, include_csv=True):
    """Diagnostic only: never make these records eligible for V2 training."""
    directory = Path(directory)
    records = []
    path = directory / f"{gesture}.csv"
    if include_csv and path.is_file():
        try:
            with path.open(newline="", encoding="utf-8-sig") as handle:
                for index, row in enumerate(csv.reader(handle), 1):
                    if len(row) != 201 or int(row[0]) != gesture:
                        continue
                    values = list(map(float, row[1:]))
                    if not all(map(math.isfinite, values)):
                        continue
                    frames = [_legacy_frame(i, values[i*2], values[i*2+1], f"legacy-{index}") for i in range(100)]
                    records.append({"id": f"legacy-csv-{index}", "gesture": gesture, "mode": "legacy",
                                    "status": "legacy", "row": index, "frames": frames,
                                    "created_at": "旧版 CSV", "time_estimated": True,
                                    "reason": "旧版100帧样本；按标称100Hz显示，不可混入V2训练"})
        except (ValueError, OSError):
            pass
    paths = set(directory.glob(f"capture-{gesture}-*.log"))
    paths.update((directory / ".gesture-trainer/logs").glob(f"capture-{gesture}-*.log"))
    for path in sorted(paths):
        frames = []
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    text = line.strip()
                    if not re.match(r"^[+\-]?(?:\d|\.\d|nan|inf)", text, re.I):
                        continue
                    flags = 0
                    try:
                        values = [float(value) for value in text.split(",")]
                        if len(values) != 3 or not all(map(math.isfinite, values)) or values[2] not in range(5):
                            raise ValueError()
                        gx, gz = values[:2]
                    except ValueError:
                        gx = gz = 0.0
                        flags = 1
                    frames.append(_legacy_frame(len(frames), gx, gz, path.name, flags))
        except OSError:
            continue
        if frames:
            records.append({"id": path.name, "gesture": gesture, "mode": "legacy",
                            "status": "legacy", "frames": frames, "time_estimated": True,
                            "created_at": path.stem.replace(f"capture-{gesture}-", ""),
                            "reason": "历史录制会话，仅供诊断；缺少设备时间/序号，不能恢复精确时间或用于V2训练"})
    return records
