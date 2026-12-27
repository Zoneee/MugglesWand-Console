"""Read test evidence directly from compiled ESP32-S3 application and partition images."""
from hashlib import sha256
from struct import Struct


def partition_slots(path):
    entry = Struct("<HBBLL16sL")
    content = path.read_bytes()
    slots = []
    for offset in range(0, len(content) - entry.size + 1, entry.size):
        magic, kind, subtype, address, size, label, _flags = entry.unpack_from(content, offset)
        if magic in (0xffff, 0xebeb):
            break
        if magic != 0x50aa:
            raise ValueError(f"Unexpected partition table record at {offset}: 0x{magic:x}")
        if kind == 0 and subtype in (0x10, 0x11):
            slots.append({"slot": subtype - 0x10, "label": label.rstrip(b"\0").decode("ascii"),
                          "offset": address, "bytes": size})
    if sorted(slot["slot"] for slot in slots) != [0, 1]:
        raise ValueError("Expected exactly two ESP32 OTA application partitions")
    return slots


def verify_image(image, partitions, identifiers, model=None):
    from deployment import OTA_PARTITION_BYTES, _validate_firmware

    slots = partition_slots(partitions)
    _validate_firmware(image)
    content = image.read_bytes()
    for slot in slots:
        if slot["bytes"] != OTA_PARTITION_BYTES or len(content) > slot["bytes"]:
            raise ValueError(f"Firmware or Console capacity differs from OTA partition: {slot}")
    for name, value in identifiers.items():
        if not value or value.encode("ascii") + b"\0" not in content:
            raise ValueError(f"Firmware missing exact embedded {name}: {value}")
    if model is not None and model not in content:
        raise ValueError("Firmware is missing the exact trained TFLite bytes")
    return {"bytes": len(content), "sha256": sha256(content).hexdigest(), "ota_slots": slots,
            "ota_margin_bytes": min(slot["bytes"] for slot in slots) - len(content),
            "embedded": identifiers}
