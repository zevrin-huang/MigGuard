"""Content-addressed source snapshots and atomic experiment artifacts."""
from hashlib import sha256
from io import BytesIO
import json
from os import fsync, replace, walk
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile, ZipInfo

from guard import HERE, digest


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())


def configuration_id(settings):
    return fingerprint({k: v for k, v in settings.items() if k not in {"limit", "cap_usd"}})


def source_snapshot(root=None):
    if root is None:
        root = HERE.parents[1]
        files = [root / "benchmarks" / name for name in
                 ("django_dev_60_ids.json", "django_holdout_260_ids.json")]
    else:
        root = Path(root)
        files = [root / "day1-ids.json", root / "day1-probe10-ids.json"]
    for directory, children, members in walk(root):
        children[:] = [name for name in children if name not in
                       {"runs", "budgets", "__pycache__", ".pytest_cache", ".venv", ".git"}]
        files.extend(Path(directory) / name for name in members if name.endswith(".py"))
    stream, h = BytesIO(), sha256()
    with ZipFile(stream, "w") as archive:
        for path in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
            name = path.relative_to(root).as_posix()
            raw = path.read_bytes()
            archive.writestr(ZipInfo(name), raw)  # fixed epoch, no machine paths or mtimes
            h.update(name.encode() + b"\0" + sha256(raw).digest() + b"\n")
    return h.hexdigest(), stream.getvalue()


def atomic_write(path, raw):
    tmp = NamedTemporaryFile("wb", dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(raw)
            tmp.flush()
            fsync(tmp.fileno())
        replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def write_json(path, value, *, indent=None):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=indent)
    atomic_write(path, (raw + "\n").encode())


def archive_sources(out, raw):
    path = out / "sources.zip"
    if path.exists():
        if digest(path.read_bytes()) != digest(raw):
            raise ValueError("source archive conflicts with configuration")
    else:
        atomic_write(path, raw)
