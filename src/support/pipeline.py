"""Frozen helpers used by the standalone replay modules."""
from dataclasses import fields, is_dataclass
import os
from pathlib import Path
from resources import canonical_json
from score import EvidenceError


def encode(value):
    if is_dataclass(value):
        return {field.name: encode(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, dict):
        return {key if isinstance(key, str) else repr(key): encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [encode(item) for item in sorted(value, key=repr)]
    if isinstance(value, bytes):
        return {"utf8_hex": value.hex()}
    if hasattr(value, "ancestors") or callable(value):
        return encode(value())
    return value


def write_once(path, data):
    path = Path(path)
    blob = canonical_json(encode(data)) + b"\n"
    if path.exists():
        if path.read_bytes() != blob:
            raise EvidenceError(f"conflicting immutable evidence {path.name}")
        return
    pending = path.with_suffix(path.suffix + ".part")
    with pending.open("wb") as output:
        output.write(blob)
        output.flush()
        os.fsync(output.fileno())
    pending.replace(path)
