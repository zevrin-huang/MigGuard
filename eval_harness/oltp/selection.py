# Reference source from the paper's evaluation harness (see README.md §Scope of This Release).
"""Select archived exposures for §6 OLTP replay without using any measured latency."""

from collections import Counter, defaultdict
from random import Random

from common import LAYERS, PHASE2, REF, SEED, evidence
from candidates import ARMS, Pair, at_pass_pair, digest, final_score, load_turn, read_json

RUNS = PHASE2 / "runs"
MATRIX = PHASE2 / "holdout-v242b/holdout-matrix.json"
QUOTAS = dict(zip(LAYERS, (4, 4, 3, 3, 4, 4, 3)))
LOSS_AUDIT = ("62af94ea", "4d3da208", "af71a999")


def matrix():
    return {family: {arm: read_json(MATRIX.parent / paths[mode])
                     for arm, mode in {"migguard_repair": "migguard_repair", **ARMS}.items()}
            for family, paths in sorted(read_json(MATRIX).items())}


def index(scores):
    return {arm: {row["op_id"]: row for row in group["cases"]} for arm, group in scores.items()}


def turn(scores, cases, op, arm, score=None):
    return load_turn(RUNS, scores[arm]["configuration"], op, arm,
                     score if score is not None else final_score(cases[arm][op]))


def strong_rewrite(op):
    # Subclasses encode excess events relative to R*. Strong type change is
    # identified by native D's observed E1, independent of either model arm.
    record, _, _ = evidence(op)
    return any(event["kind"] == "E1" for event in record["D"]["events"])


def pick_per_task(pairs, quota, rng):
    grouped = defaultdict(list)
    for pair in sorted(pairs, key=lambda p: (p.op_id, p.family, p.c3.arm if p.c3 else "catalog_squawk")):
        grouped[pair.op_id].append(pair)
    order = sorted(grouped)
    rng.shuffle(order)
    return [rng.choice(grouped[op]) for op in order[:quota]], len(order)


def census():
    historical = read_json(REF / "p1_4_oltp_replay.json")
    excluded = {row["op_id"] for row in historical["accepted_pairs"]}
    pools_a, pools_b, examples = defaultdict(list), defaultdict(list), {}
    scale = defaultdict(lambda: defaultdict(list))
    missing = Counter()
    deadlock = None
    for family, scores in matrix().items():
        cases = index(scores)
        for op, row in sorted(cases["migguard_repair"].items()):
            layer = row["layer"]
            final = final_score(row)
            scale[layer][op].append((family, scores, cases, final))
            if final["class"] != "C4":
                continue
            migguard_repair = turn(scores, cases, op, "migguard_repair")
            short = digest(op.encode())[:8]
            if family.startswith("qwen") and short in LOSS_AUDIT:
                examples[short] = Pair(layer, op, family, migguard_repair, migguard_repair)
            for arm in ARMS:
                other_score = final_score(cases[arm][op])
                if arm != "catalog_squawk" and other_score["class"] != "C3":
                    continue
                try:
                    other = turn(scores, cases, op, arm)
                except (ValueError, KeyError, FileNotFoundError):
                    missing[layer, arm, other_score["class"]] += 1
                    other = None
                if op in excluded:
                    prior = next(p for p in historical["accepted_pairs"] if p["op_id"] == op)
                    if (op.startswith("pretix:") and ":0250" in op and prior["family"] == family
                            and prior["c3"]["arm"] == arm):
                        deadlock = Pair(layer, op, family, migguard_repair, other)
                    continue
                if arm == "catalog_squawk":
                    # Keep the C4 exposure even when the comparison extraction is missing.
                    pools_b[layer].append(Pair(layer, op, family, migguard_repair, other))
                if other and other.label == "C3" and (layer != "tr" or strong_rewrite(op)):
                    pools_a[layer].append(Pair(layer, op, family, migguard_repair, other))
    return pools_a, pools_b, scale, examples, deadlock, missing


def draw(pools_a, pools_b):
    # Draw B first so A eligibility never influences B's sampling frame.
    rng = Random(SEED)
    group_a, group_b, populations = [], [], {}
    for layer in LAYERS:
        chosen, n = pick_per_task(pools_b[layer], 3 if layer == "cd" else 2, rng)
        group_b.extend(chosen)
        counts = Counter(p.op_id for p in pools_b[layer])
        populations[layer] = {"B_tasks": n, "B_model_task_outputs": len(pools_b[layer]),
                              "B_draw": len(chosen), "B_models_per_sampled_task": {
                                  p.op_id: counts[p.op_id] for p in chosen}}
    used = {p.op_id for p in group_b}
    for layer in LAYERS:
        eligible = [p for p in pools_a[layer] if p.op_id not in used]
        chosen, n = pick_per_task(eligible, QUOTAS[layer], rng)
        group_a.extend(chosen)
        populations[layer].update(A_tasks=n, A_pairs=len(eligible), A_draw=len(chosen),
                                  A_quota=QUOTAS[layer])
    return group_a, group_b, populations


def publish(pair):
    return {"stratum": pair.stratum, "op_id": pair.op_id, "family": pair.family,
            "c4": pair.c4.public(), "comparison": pair.c3.public() if pair.c3 else None}


def at_pass():
    return at_pass_pair([RUNS, PHASE2 / "stage2c/runs"], [REF / "phase2_day1_detailed.json"])
