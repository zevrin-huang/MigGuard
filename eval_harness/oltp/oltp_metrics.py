"""Per-window summaries, exact paired tests, and row-scale least squares."""

from collections import Counter, defaultdict
from math import comb
from statistics import median


def percentile(values, percent):
    """Linear interpolation, expressed in integer nanosecond arithmetic."""
    if not values:
        return None
    values = sorted(values)
    index, remainder = divmod((len(values) - 1) * percent, 100)
    weighted = values[index] * (100 - remainder)
    if remainder:
        weighted += values[index + 1] * remainder
    return weighted / 100


def requests_in_window(requests, start_ns, end_ns):
    output = {}
    for role in ("read", "write"):
        rows = [r for r in requests if r["role"] == role and
                r["end_ns"] > start_ns and r["start_ns"] < end_ns]
        durations = [r["end_ns"] - r["start_ns"] for r in rows]
        result = {
            "ops": len(rows), "ok": sum(r["sqlstate"] == "" for r in rows),
            "max_ns": max(durations, default=None),
            "gt_100ms": sum(d > 100_000_000 for d in durations),
            "gt_500ms": sum(d > 500_000_000 for d in durations),
            "lock_timeouts": sum(r["sqlstate"] == "55P03" for r in rows),
            "non_lock_errors": sum(r["sqlstate"] not in ("", "55P03") for r in rows),
        }
        for p in (50, 95, 99):
            result[f"p{p}_ns"] = percentile(durations, p)
        output[role] = result
    return output


def locks_in_window(samples, start_ns, end_ns):
    totals = Counter()
    ages = defaultdict(int)
    modes = Counter()
    maximum = count = 0
    max_age = 0
    for sample in samples:
        if not start_ns <= sample["ns"] < end_ns:
            continue
        count += 1
        pids = set()
        for lock in sample["locks"]:
            if lock["granted"] and lock["kind"] == "relation":
                modes[(lock["role"], lock["mode"])] += 1
            if not lock["granted"]:
                kind, age = lock["kind"], lock["age_ns"]
                totals[kind] += 1
                if age is not None:
                    ages[kind] = max(ages[kind], age)
        for wait in sample["waiting"]:
            pids.add(wait["backend"])
            if wait["age_ns"] is not None:
                max_age = max(max_age, wait["age_ns"])
        maximum = max(maximum, len(pids))
    return {
        "samples": count, "waiting_samples": dict(totals), "max_age_ns_by_kind": dict(ages),
        "max_waiting_connections": maximum, "max_wait_age_ns": max_age,
        "granted_relation_modes": {f"{role}/{mode}": n for (role, mode), n in sorted(modes.items())},
    }


def paired_tests(differences):
    """Two-sided exact sign and signed-rank tests, dropping zero differences."""
    differences = [d for d in differences if d != 0]
    ordered = sorted(differences, key=abs)
    n = len(ordered)
    positive = sum(d > 0 for d in ordered)
    sign_tail = sum(comb(n, k) for k in range(min(positive, n - positive) + 1))
    distribution = Counter({0: 1})
    positive_ranks = 0
    i = 0
    while i < n:
        end = i + 1
        while end < n and abs(ordered[end]) == abs(ordered[i]):
            end += 1
        rank2 = i + 1 + end
        for value in ordered[i:end]:
            if value > 0:
                positive_ranks += rank2
            distribution.update({total + rank2: count for total, count in distribution.items()})
        i = end
    smaller = min(positive_ranks, (n * (n + 1)) - positive_ranks)
    wilcoxon_tail = sum(count for total, count in distribution.items() if total <= smaller)
    return {
        "nonzero_pairs": n, "positive_pairs": positive, "sign_p": min(1, 2 * sign_tail / 2**n),
        "wilcoxon_w": smaller / 2, "wilcoxon_p": min(1, 2 * wilcoxon_tail / 2**n),
    }


def median_iqr(values):
    if not values:
        raise ValueError("at least one observation is required")
    return {"median": median(values), "iqr": percentile(values, 75) - percentile(values, 25)}


def fit_scale(points):
    """OLS on per-scale medians, with x expressed in millions of rows."""
    if len(points) < 2:
        raise ValueError("at least two distinct scales are required")
    ordered = sorted(points)
    x = [rows / 1_000_000 for rows, _ in ordered]
    y = [value for _, value in ordered]
    mean_x, mean_y = sum(x) / len(x), sum(y) / len(y)
    sxx = sum((a - mean_x) ** 2 for a in x)
    if not sxx:
        raise ValueError("row scales must vary")
    slope = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y)) / sxx
    intercept = mean_y - slope * mean_x
    total = sum((b - mean_y) ** 2 for b in y)
    residual = sum((b - intercept - slope * a) ** 2 for a, b in zip(x, y))
    adjacent = [(y[i] - y[i - 1]) / (x[i] - x[i - 1]) for i in range(1, len(x))
                if x[i] != x[i - 1]]
    envelope_slope = max(0, slope, *adjacent)
    envelope_intercept = max(value - envelope_slope * rows for rows, value in zip(x, y))
    return {
        "slope_ms_per_million": slope, "intercept_ms": intercept,
        "r2": 1 - residual / total if total else None,
        "projection_50m_ms": intercept + slope * 50,
        "projection_100m_ms": intercept + slope * 100,
        "conservative_50m_ms": envelope_intercept + envelope_slope * 50,
        "conservative_100m_ms": envelope_intercept + envelope_slope * 100,
    }
