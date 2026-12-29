"""Framing and field validation for the protocol 2 motion stream."""
from collections.abc import Iterator
import json
import math

MAX_LINE_BYTES = 512


class ProtocolError(ValueError):
    pass


class NDJSONDecoder:
    """Bounded transport framing independent of recv packet boundaries."""
    def __init__(self):
        self.pending = bytearray()

    def feed(self, content: bytes) -> Iterator[dict]:
        self.pending.extend(content)
        while b"\n" in self.pending:
            index = self.pending.index(b"\n")
            if index + 1 > MAX_LINE_BYTES:
                raise ProtocolError("V2 数据行超过 512 字节，已停止采集。")
            line = bytes(self.pending[:index]).rstrip(b"\r")
            del self.pending[:index + 1]
            if not line:
                continue
            try:
                packet = json.loads(line.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
                if not isinstance(packet, dict) or not isinstance(packet.get("type"), str):
                    raise ValueError("missing packet type")
            except (ValueError, UnicodeError) as error:
                raise ProtocolError(f"V2 数据包损坏，已停止采集：{error}") from error
            yield packet
        if len(self.pending) >= MAX_LINE_BYTES:
            raise ProtocolError("V2 数据行超过 512 字节，已停止采集。")


def motion_frame(packet: dict) -> dict:
    names = ("stream_id", "seq", "t_us", "gx", "gz", "dropped", "flags")
    try:
        frame = {name: packet[name] for name in names}
        if not isinstance(frame["stream_id"], str) or not frame["stream_id"]:
            raise ValueError("stream_id")
        for key in ("seq", "t_us", "dropped", "flags"):
            if type(frame[key]) is not int or frame[key] < 0:
                raise ValueError(key)
            if key != "t_us" and frame[key] > 0xffffffff:
                raise ValueError(key)
        for key in ("gx", "gz"):
            if isinstance(frame[key], bool) or not isinstance(frame[key], (float, int)) or not math.isfinite(frame[key]):
                raise ValueError(key)
            frame[key] = float(frame[key])
        return frame
    except (KeyError, TypeError, ValueError) as error:
        raise ProtocolError(f"V2 运动帧字段无效：{error}") from error
