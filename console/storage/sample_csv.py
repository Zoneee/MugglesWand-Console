"""Read-only validation of historic and current per-gesture feature CSVs."""
import csv
from dataclasses import dataclass
import io
import math
from pathlib import Path
import re

from console.capture.gestures import GESTURES


@dataclass(frozen=True)
class GestureStatus:
    count: int
    error: str | None = None


def validate_rows(data: bytes, gesture: int, name: str) -> int:
    """Validate every row; blank rows are errors rather than phantom samples."""
    try:
        contents = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} 不是有效的 UTF-8 CSV 文件：{exc}") from exc
    reader = csv.reader(io.StringIO(contents, newline=""), strict=True)
    count = 0
    try:
        for row in reader:
            line = reader.line_num
            if len(row) != 201:
                raise ValueError(f"{name} 第 {line} 行应为 201 列，实际为 {len(row)} 列")
            label = row[0].strip()
            if not re.fullmatch(r"[+-]?\d+", label) or int(label) != gesture:
                raise ValueError(f"{name} 第 {line} 行标签应为整数 {gesture}")
            try:
                values = [float(value) for value in row[1:]]
            except ValueError as exc:
                raise ValueError(f"{name} 第 {line} 行包含非数值数据") from exc
            if not all(math.isfinite(value) for value in values):
                raise ValueError(f"{name} 第 {line} 行包含非有限数值")
            count += 1
    except csv.Error as exc:
        raise ValueError(f"{name} 第 {reader.line_num} 行 CSV 格式错误：{exc}") from exc
    return count


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def scan_dataset(directory: Path) -> dict[int, GestureStatus]:
    """Return all 13 states without creating or changing any directory."""
    directory = Path(directory).expanduser()
    statuses = {}
    for gesture in range(len(GESTURES)):
        path = directory / f"{gesture}.csv"
        try:
            data = _read_optional(path)
            statuses[gesture] = GestureStatus(
                0 if data is None else validate_rows(data, gesture, path.name)
            )
        except (OSError, ValueError) as exc:
            statuses[gesture] = GestureStatus(0, str(exc))
    return statuses
