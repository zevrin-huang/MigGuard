"""Stage budgets, request/window forecasts, and monotonic accounting (§§8–10)."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from errno import ENOSPC
from fractions import Fraction
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from threading import Lock


BASE_GPU = {"F": 0, "D1": 2700, "M": 27900}
CEILING_GPU = {"F": 0, "D1": 5400, "M": 43200}
HARD_CPU = {"F": 72_000, "D1": 14_400, "M": 240_000}
HARD_DISK = {"F": 40_000_000_000, "D1": 40_000_000_000, "M": 136_000_000_000}
WINDOW_LIMIT = 7_200
UNLOCKED_GAP = 600
GPU_CLOSE = 120
CPU_CLOSE = 1_800
CPU_RATE = 4
BUFFER = Fraction(5, 4)
FREEZE_UTILIZATION = Fraction(4, 5)


class BudgetStop(RuntimeError):
    pass


class DiskFullStop(BudgetStop):
    """The experiment filesystem rejected a write."""


class ApprovedAbort(BudgetStop):
    def __init__(self, approval, requests):
        super().__init__(approval["reason"])
        self.approval = approval
        self.requests = requests


@dataclass(frozen=True)
class FixedCost:
    admission: int
    probe: int
    load: int
    shutdown: int

    @property
    def seconds(self):
        return self.admission + self.probe + self.load + self.shutdown


@dataclass(frozen=True)
class Batch:
    stage: str
    session: str
    model: str
    slots: int
    mode: str
    request_type: str
    count: int
    price: Fraction

    @property
    def key(self):
        return self.stage, self.model, self.slots, self.mode, self.request_type


@dataclass(frozen=True)
class Window:
    session: str
    model: str
    slots: int
    mode: str
    fixed: FixedCost
    requests: tuple[Batch, ...]

    @property
    def predicted(self):
        return self.fixed.seconds + BUFFER * sum(batch.count * batch.price for batch in self.requests)


def split_windows(batches, overheads, *, close_bound):
    """Pack registered batches in fixed input order, using buffered per-window costs."""
    result = []
    current = []
    active_key = None
    fixed = None
    used = Fraction(0)

    def flush():
        if current:
            result.append(Window(*active_key, fixed, tuple(current)))
            current.clear()

    if close_bound <= 0:
        raise ValueError("termination bound must be positive")
    for batch in batches:
        if batch.count < 0 or batch.price <= 0:
            raise ValueError("invalid request counts or price")
        if not batch.count:
            continue
        key = batch.session, batch.model, batch.slots, batch.mode
        if key != active_key:
            flush()
            active_key = key
            fixed = overheads[key]
            used = Fraction(0)
        step = BUFFER * batch.price
        room = WINDOW_LIMIT - fixed.seconds - close_bound
        if room < step:
            raise BudgetStop("one buffered request exceeds the window")
        remaining = batch.count
        while remaining:
            count = min(remaining, int((room - used) // step))
            if not count:
                flush()
                used = Fraction(0)
                continue
            current.append(Batch(**(asdict(batch) | {"count": count})))
            used += count * step
            remaining -= count
    flush()
    return result


def freeze_ceiling(stage, projected):
    """Smallest whole-second GPU cap that leaves the signed 20% headroom."""
    required = math.ceil(Fraction(projected) / FREEZE_UTILIZATION)
    target = max(BASE_GPU[stage], required)
    if target > CEILING_GPU[stage]:
        raise BudgetStop(f"{stage} forecast leaves less than 20% at allowable hard top")
    return target


@dataclass(frozen=True)
class Forecast:
    gpu: Fraction
    cpu: Fraction
    disk: int

    def fits(self, stage, gpu_limit):
        return self.gpu <= gpu_limit and self.cpu <= HARD_CPU[stage] and self.disk <= HARD_DISK[stage]


def forecast(stage, windows, *, gpu_used, cpu_used, cpu_units, cpu_fixed, disk,
             independent_cpu=0, independent_disk=0):
    return Forecast(
        Fraction(str(gpu_used)) + sum(window.predicted for window in windows)
        + (GPU_CLOSE if stage != "F" else 0),
        Fraction(str(cpu_used)) + BUFFER * (sum(count * Fraction(str(price)) for count, price in cpu_units)
                                           + Fraction(str(independent_cpu))) + sum(cpu_fixed) + CPU_CLOSE,
        disk + independent_disk,
    )


def replay_reserve(completed_eligible, outstanding_regular):
    return math.ceil(Fraction(completed_eligible + outstanding_regular, 20))


def core_admission(plan, evaluates):
    """Apply preregistered pre-holdout whole-item cancellation order."""
    removed = []
    for optional in ("non_primary_t", "q14"):
        if evaluates(plan, frozenset(removed)):
            return tuple(removed)
        removed.append(optional)
    if evaluates(plan, frozenset(removed)):
        return tuple(removed)
    raise BudgetStop("required core cannot be scheduled")


def secondary_prefix(evaluates):
    admitted = []
    items = ("thinking", "robustness", "determinism")
    for i, item in enumerate(items):
        if not evaluates(item):
            return tuple(admitted), items[i:]
        admitted.append(item)
    return tuple(admitted), ()


def assert_headroom(*, stage, gpu_limit, gpu_used, cpu_used, disk_used, disk_growth,
                    poll_interval, cleanup_bound, elapsed_window=None, disk_limit=None):
    if poll_interval <= 0 or cleanup_bound <= 0:
        raise BudgetStop("missing validated poll or cleanup bound")
    wall = poll_interval + cleanup_bound
    if stage != "F" and gpu_used + wall >= gpu_limit:
        raise BudgetStop("GPU hard stop")
    if cpu_used + wall * CPU_RATE >= HARD_CPU[stage]:
        raise BudgetStop("CPU hard stop")
    stage_limit = HARD_DISK[stage]
    if disk_limit is not None:
        stage_limit = min(stage_limit, disk_limit)
    if disk_used + disk_growth >= stage_limit:
        raise BudgetStop("disk hard stop")
    if elapsed_window is not None and elapsed_window + wall >= WINDOW_LIMIT:
        raise BudgetStop("GPU window hard stop")


def disconnected_cpu(used, elapsed):
    return Fraction(used) + CPU_RATE * Fraction(elapsed)


def parent_memory_sample(group):
    """Read total resident cgroup memory, excluding file cache, and retain the raw peak."""
    stats = dict(line.split() for line in (group / "memory.stat").read_text(encoding="ascii").splitlines())
    anon, kernel = int(stats["anon"]), int(stats["kernel"])
    limit = int((group / "memory.max").read_text(encoding="ascii"))
    peak = int((group / "memory.peak").read_text(encoding="ascii"))
    if min(anon, kernel, peak) < 0 or limit <= 0:
        raise BudgetStop("invalid cgroup memory observation")
    return {"anon": anon, "kernel": kernel, "resident": anon + kernel, "memory_max": limit,
            "memory_peak": peak, "headroom": 1 - (anon + kernel) / limit}


def checked_parent_memory(group):
    try:
        evidence = parent_memory_sample(group)
    except (KeyError, OSError, ValueError) as err:
        raise BudgetStop("unable to measure cgroup anon plus kernel memory") from err
    if evidence["resident"] * 5 > 4 * evidence["memory_max"]:
        raise BudgetStop("parent cgroup anon plus kernel exceeded 80% of memory.max")
    return evidence


def memory_admission(limit_bytes, resident_bytes, swap_max, peak_groups, mode):
    if not 0 < limit_bytes <= 32 * 1024**3 or swap_max != 0:
        return False
    if not 0 < resident_bytes <= FREEZE_UTILIZATION * limit_bytes:
        return False
    group_caps = (
        {"service": 28 * 1024**3, "observer": 4 * 1024**3} if mode == "parallel"
        else {"service": 32 * 1024**3} if mode == "sequential_gpu"
        else {"observer": 16 * 1024**3} if mode == "cpu"
        else {}
    )
    return bool(group_caps) and all(0 < peak_groups.get(key, 0) <= limit
                                   for key, limit in group_caps.items())


def covered_segments(windows, attempts):
    """Account each held-lock time exactly once, charging concurrent attempts evenly.

    Each element is a tuple of start time, end time, and identifier.
    """
    costs = defaultdict(Fraction)
    ordered = sorted(windows)
    for i, (start, end, window) in enumerate(ordered):
        if end < start or end - start > WINDOW_LIMIT:
            raise ValueError("invalid GPU window duration")
        if i and start - ordered[i - 1][1] < UNLOCKED_GAP:
            raise ValueError("insufficient unlocked interval")
        related = [(a, b, attempt) for a, b, attempt in attempts if start <= a < end]
        if any(not start <= a <= b <= end for a, b, _ in related):
            raise ValueError("request attempt exceeds its GPU window")
        boundaries = sorted({start, end, *(x for a, b, _ in related for x in (a, b))})
        for a, b in zip(boundaries, boundaries[1:]):
            active = [name for x, y, name in related if x <= a and y >= b]
            if active:
                for name in active:
                    costs[("request", name)] += Fraction(b - a) / len(active)
            else:
                costs[("fixed", window)] += Fraction(b - a)
    if any(not any(start <= a <= b <= end for start, end, _ in ordered)
           for a, b, _ in attempts):
        raise ValueError("request attempt outside GPU windows")
    return dict(costs)


class AttemptTracker:
    def __init__(self):
        self.started = set()
        self.failures = defaultdict(int)
        self.lock = Lock()

    def start(self, request):
        with self.lock:
            self.started.add(request)

    def failure(self, request):
        with self.lock:
            if request not in self.started:
                raise ValueError("attempt failure has no plan request")
            self.failures[request] += 1
            count = sum(self.failures.values())
            return {"retry_left": self.failures[request] <= 2,
                    "pause": 50 * count > len(self.started),
                    "failure_attempts": count, "distinct_started": len(self.started)}


def canonical_json(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


class Ledger:
    """Single-writer append-only stage log with a verified hash chain."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = Lock()
        self.digest = "0" * 64
        self.seq = 0
        self.entries = []
        if self.path.exists():
            for raw in self.path.read_bytes().splitlines():
                item = json.loads(raw)
                hash_value = item.pop("sha256")
                if (item["previous"] != self.digest or item["sequence"] != self.seq
                        or sha256(canonical_json(item)).hexdigest() != hash_value):
                    raise ValueError("ledger verification failed")
                self.digest = hash_value
                self.seq += 1
                self.entries.append(item)

    def append(self, event, details):
        from technical import accounting_boundary

        with accounting_boundary("stage_ledger"):
            return self._append(event, details)

    def _append(self, event, details):
        with self.lock:
            item = {"sequence": self.seq, "previous": self.digest, "event": event, "details": details}
            digest = sha256(canonical_json(item)).hexdigest()
            payload = canonical_json(item | {"sha256": digest}) + b"\n"
            with self.path.open("ab", buffering=0) as sink:
                start = sink.tell()
                try:
                    if sink.write(payload) != len(payload):
                        raise OSError(ENOSPC, "incomplete stage accounting write")
                    os.fsync(sink.fileno())
                except OSError:
                    # Preserve the verified prefix when a full volume accepts only part of this line.
                    sink.truncate(start)
                    raise
            self.seq += 1
            self.digest = digest
            self.entries.append(item)
            return digest


def preflight_totals(ledgers):
    """Sum disjoint prefreeze scopes, counting each scope's CPU only once."""
    gpu = cpu = 0.0
    last_release = None
    paths = set()
    for ledger in ledgers:
        path = ledger.path.resolve()
        if path in paths:
            raise BudgetStop("preflight ledger listed twice")
        paths.add(path)
        release = [row["details"] for row in ledger.entries if row["event"] == "gpu_release"]
        acquired = sum(row["event"] == "gpu_lock" for row in ledger.entries)
        if acquired != len(release):
            raise BudgetStop("unmatched preflight lock record")
        closed = [row["details"]["cpu_seconds"] for row in ledger.entries
                  if row["event"] == "preflight_cpu_close"]
        if len(closed) > 1 or len(release) > 1:
            raise BudgetStop("ambiguous preflight scope total")
        cpu += closed[0] if closed else (release[0]["cpu_seconds"] if release else 0)
        if release:
            gpu += release[0]["seconds"]
            last_release = max(last_release or 0, release[0]["monotonic"])
    return gpu, cpu, last_release


def latest_preflight_release(ledgers):
    records = [row["details"] for ledger in ledgers for row in ledger.entries if row["event"] == "gpu_release"]
    return max(records, key=lambda stamp: (stamp.get("wall", 0), stamp["monotonic"]), default=None)


def release_wait(stamp, boot, monotonic_now, wall_now):
    if not stamp:
        return 0
    use_wall = stamp.get("boot") not in (None, boot) and "wall" in stamp
    elapsed = wall_now - stamp["wall"] if use_wall else monotonic_now - stamp["monotonic"]
    return max(0, UNLOCKED_GAP - max(0, elapsed))
