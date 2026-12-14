import sys; sys.dont_write_bytecode = True

import hashlib
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2] / "data/f2-phase2"
RESOURCES = Path(__file__).resolve().parents[2] / "data/f2-main/v24-resources"
PILOT = Path(__file__).resolve().parents[2] / "data/f2-ext-pilot"
EVIDENCE = RESOURCES / "persistent/base-v242b/frame-evidence"
CODE_SHA = "ba269087c807c5f407c7bb691769c460a9e77c3e5ab6e83e1c0732391ebdb14c"
IDS_SHA = "552a082ca06208c6ccf9757a3f450e81dcf50e71365cc24a0fe6bc3d6fd94566"
HOLDOUT_IDS_SHA = "c5b7523ce6159ef7495b8f763845c716a9e4d92623d05024734923852fdb8ea5"
PROMPTS_SHA = "e9d61c8e1e99e488c56fb0072ffc33c4c2f10e489d806f87d39a37ad33d3128d"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def inventory(root):
    root = Path(root)
    entries = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("linked frozen tree member")
        if path.is_file() and "__pycache__" not in path.relative_to(root).parts:
            entries.append((path.relative_to(root).as_posix().encode(), hashlib.sha256(path.read_bytes()).digest()))
    return digest(b"".join(k + b"\0" + v + b"\n" for k, v in sorted(entries)))


FROZEN_HASHES = {
    "code-v24": "11e0767e23638fa48e8a546138ca71011dffdd23d718a69e7ed0dc60b0812907",
    "code-v241": "8d230d700fc972437364c98537e116ff4c82bd03165bff3cb96c4d7327acc4ea",
    "code-v242": CODE_SHA,
}


# The release uses a curated module set. Live holdout registration below
# still checks all three inventories before granting access.
def bootstrap():
    return RESOURCES / "persistent/code-v242"


def first_arm(mode):
    return {"default": "default", "zero_dt_protocol": "zero_dt_protocol",
            "low_reasoning_control": "low_reasoning_control"}.get(mode, "zero_dt_prompt")


def ids_digest(ids):
    return digest(json.dumps(ids, separators=(",", ":")).encode())


def registered_ids(raw):
    ids = json.loads(raw)
    if ids_digest(ids) != IDS_SHA or len(ids) != 60 or len(set(ids)) != 60:
        raise ValueError("invalid Day-1 registration")
    return tuple(ids)


CODE = bootstrap()
IDS = registered_ids((HERE.parents[1] / "benchmarks/django_dev_60_ids.json").read_bytes())
_active_ids = ContextVar("registered_ids", default=IDS)


def add_cohort_arguments(parser):
    parser.add_argument("--cohort", choices=("day1", "holdout"), default="day1")
    parser.add_argument("--allow-holdout", action="store_true")
    parser.add_argument("--holdout-ids")
    parser.add_argument("--prereg-sha256")
    parser.add_argument("--prereg-file")
    parser.add_argument("--expected-code-sha256")
    parser.add_argument("--subset-ids")
    parser.add_argument("--limit", type=int)


def code_tree_sha256():
    from provenance import source_snapshot
    return source_snapshot()[0]


def read_file(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        raise ValueError("registration file unreadable") from None


def read_ids(path):
    try:
        value = json.loads(read_file(path))
    except (UnicodeError, ValueError):
        return None
    if isinstance(value, list) and value and all(type(i) is str and i for i in value):
        if len(value) == len(set(value)):
            return value
    return None


def cohort_options(args):
    return {key: getattr(args, key) for key in (
        "allow_holdout", "holdout_ids", "prereg_sha256", "prereg_file", "expected_code_sha256",
        "subset_ids", "limit")}


_gate_receipt = ContextVar("gate_receipt", default=None)


def gate_receipt():
    return _gate_receipt.get()



@contextmanager
def registered_cohort(name="day1", *, allow_holdout=False, holdout_ids=None, prereg_sha256=None,
                      prereg_file=None, expected_code_sha256=None, subset_ids=None, limit=None):
    receipt = None
    if name == "day1":
        if allow_holdout or any(x is not None for x in (holdout_ids, prereg_sha256, prereg_file, expected_code_sha256)):
            raise ValueError("holdout options require --cohort holdout")
        ids = IDS
        if subset_ids is not None:
            subset = read_ids(subset_ids)
            if not subset or not set(subset).issubset(IDS):
                raise ValueError("invalid Day-1 subset")
            ids = tuple(subset)
        if limit is not None and not 1 <= limit <= len(ids):
            raise ValueError("limit exceeds cohort bounds")
    elif name == "holdout":
        if subset_ids is not None or limit not in (None, 260):
            raise ValueError("holdout requires full registration and limit 260")
        if (allow_holdout is not True or not holdout_ids or not prereg_file
                or not all(re.fullmatch("[0-9a-fA-F]{64}", h or "") for h in (prereg_sha256, expected_code_sha256))):
            raise ValueError("holdout requires authorization, manifest, prereg file and both digests")
        prereg = digest(read_file(prereg_file))
        if prereg != prereg_sha256.lower():
            raise ValueError("holdout preregistration digest mismatch")
        code = code_tree_sha256()
        if code != expected_code_sha256.lower():
            raise ValueError("holdout code tree digest mismatch")
        frozen = {tree: inventory(CODE.parent / tree) for tree in FROZEN_HASHES}
        if frozen != FROZEN_HASHES:
            raise ValueError("holdout frozen tree digest mismatch")
        manifest = read_ids(holdout_ids)
        if (manifest is None or len(manifest) != 260 or not set(IDS).isdisjoint(manifest)
                or ids_digest(manifest) != HOLDOUT_IDS_SHA):
            raise ValueError("invalid holdout registration")
        ids = tuple(manifest)
        receipt = dict(prereg_sha256=prereg, code_tree_sha256=code, frozen_trees=frozen,
                       cohort_sha256=ids_digest(ids), limit=260)
    else:
        raise ValueError("unknown cohort")
    audit = _gate_receipt.set(receipt)
    token = _active_ids.set(ids)
    try:
        yield ids
    finally:
        _active_ids.reset(token)
        _gate_receipt.reset(audit)


def require_registered(op_id):
    if op_id not in _active_ids.get():
        raise ValueError("operation outside the registered cohort")
    return op_id


def require_day1(op_id):
    if op_id not in IDS:
        raise ValueError("operation outside the registered Day-1 cohort")
    return op_id


def evidence_path(op_id):
    return EVIDENCE / (digest(require_registered(op_id).encode()) + ".json")


def prompts(path=PILOT / "day1-prompts.json"):
    raw = Path(path).read_bytes()
    if digest(raw) != PROMPTS_SHA:
        raise ValueError("public prompt export differs from registration")
    return {require_day1(x["op_id"]): x["arms"]["1"]["messages"][0]["content"]
            for x in json.loads(raw)["items"]}


@dataclass(frozen=True, slots=True)
class RuntimeCase:
    op_id: str
    repository: str
    pre_sql: tuple[str, ...]
    d_sql: str
    prompt_zero_dt_prompt: str
    template_spec: int = 0
    stable_keys: tuple = ()
    scope_tables: tuple = ()
    pre_fingerprint: str = ""
    prompt_default: str | None = None

    def __post_init__(self):
        require_registered(self.op_id)


def server_boundary():
    if (Path.cwd().resolve() != ROOT.resolve() or ROOT.is_symlink()
            or os.sched_getaffinity(0) != {20, 21, 22, 23} or os.getpriority(os.PRIO_PROCESS, 0) != 19):
        raise RuntimeError("run inside data/f2-phase2 with nice 19 and CPU affinity 20-23")
