"""Offline integrity and Figure 4 reconstruction from the two frozen checker runs."""

from collections import Counter
from hashlib import sha256
import io
import json
from pathlib import Path
import tarfile

from eval_harness.checkers.metrics import summarize_checker, summarize_stock_vs_f2obs

RESULTS = Path(__file__).resolve().parents[1] / "results"
RECEIPT = "checkers_1405_manifest_sha256.json"
MEMBERS = ["checkers_1405_manifest.jsonl", "checker_options.json"]
ONLINE = {"migguard_f2obs_dcatalog_damp", "stock_v2_dcatalog_damp"}
MEASURE = "migrate_safe_measure_dynamic"
COHORTS = {"canonical": "canonical_776", "stress": "stress_llm_629"}


def require(condition, label):
    if not condition:
        raise ValueError(f"Checker manifest mismatch in {label}")


def result(name):
    return json.loads((RESULTS / name).read_bytes())


def item_ids(value):
    if isinstance(value, dict):
        if "item_id" in value:
            yield value["item_id"]
        for child in value.values():
            yield from item_ids(child)
    elif isinstance(value, list):
        for child in value:
            yield from item_ids(child)


def read_archive(path, receipt):
    raw = path.read_bytes()
    require(len(raw) == receipt["bytes"] and sha256(raw).hexdigest() == receipt["sha256"],
            "archive bytes or SHA-256")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        require(tar.getnames() == MEMBERS and all(m.isfile() for m in tar), "members")
        options = tar.extractfile(MEMBERS[1]).read()
        require(sha256(options).hexdigest() == receipt["checker_options_sha256"], "options SHA-256")
        digest, rows = sha256(), []
        with tar.extractfile(MEMBERS[0]) as lines:
            for line in lines:
                digest.update(line)
                rows.append(json.loads(line.decode("utf-8")))
        require(digest.hexdigest() == receipt["jsonl_sha256"], "JSONL SHA-256")
    return rows, json.loads(options)


def earlier_run(row):
    # P0-2 measured a subset of 257. R2-B reran measure on the entire collection.
    outcomes = {k: v for k, v in row["checkers"].items() if k not in ONLINE and k != MEASURE}
    if "measure" in row["p0_2"]:
        outcomes[MEASURE] = row["p0_2"]["measure"]
    return dict(row, checkers=outcomes, f2obs=row["p0_2"]["f2obs"],
                stock_variants=row["p0_2"]["stock_variants"])


def verify_matrix(groups, matrix, stock_matrix, online=False):
    require(groups.keys() == matrix.keys() == stock_matrix.keys(), "matrix partitions")
    for name, group in groups.items():
        # Rebuild the per-item disagreement lists as well as the aggregate checker scores.
        for variant, expected in stock_matrix[name].items():
            actual = summarize_stock_vs_f2obs(group, variant)
            if online:
                for field in ("concurrent_ast_assumptions", "nonconcurrent_lock_gaps"):
                    actual["items_with_" + field[:-1]] = sum(
                        r["f2obs"]["exec_failure"] is None
                        and r["stock_variants"][variant]["exec_failure"] is None
                        and r["stock_variants"][variant][field] > 0 for r in group)
            require(actual == expected, f"{name} / {variant}")
        for profile, expected in matrix[name].items():
            actual = summarize_checker(group, profile)
            if online and profile in ONLINE:
                # Online verifiers make a semantic decision. Static flags are incidental.
                c2 = actual["c2_semantic_detection"]
                hits = c2.pop("incidental_lock_or_syntax_flags")
                c2.update(semantic_equivalence_capability=True, semantic_bug_detection_count=hits,
                          semantic_bug_detection_rate=c2.pop("incidental_flag_rate"))
            require(actual == expected, f"{name} / {profile}")


def verify_manifest(path):
    receipt = result(RECEIPT)
    require(receipt["n"] == 1405 and receipt["by_cohort"] == {"canonical": 776, "stress": 629}
            and receipt["by_class"] == {"C1": 6, "C2": 92, "C3": 437, "C4": 870}
            and [receipt["by_cohort_class"][c]["C2"] for c in COHORTS] == [6, 86], "receipt")
    if path is None:
        return
    rows, options = read_archive(path, receipt)
    p0 = result("p0_2_checkers.json")
    r2 = result("r2_b_results.json")
    audit = result("r2_a_reconcile.json")["item3_checkers"]
    stock = r2["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    matrix = stock["stratified_verifier_matrix"]
    profiles = options["checker_options"].keys()
    require(profiles == matrix["all_1405"].keys() and options["best_profiles"] == audit["best_profiles"]
            and options["tool_versions"] == p0["tool_versions"], "profiles or tool versions")
    index = {r["item_id"]: r for r in rows}
    require(len(index) == len(rows) == receipt["n"], "unique IDs")
    for source in (p0, r2):
        require(set(item_ids(source)) <= index.keys(), "published item IDs")
    native_ids = {r["op_id"] for r in rows if r["variant_tag"] == "D"}
    reference_ids = {r["op_id"] for r in rows if r["variant_tag"] == "R*"}
    require(len(native_ids) == 358 and native_ids == reference_ids, "358 native/reference pairs")
    for r in rows:
        item = r["item_id"]
        require(item and r["op_id"] in native_ids and r["subsource"] and r["origin"]
                and r["expected_class"] == r["f2obs"]["class"] == r["p0_2"]["f2obs"]["class"]
                and r["cohort"] == ("stress" if r["suite"] == "llm_and_hard_cases" else "canonical")
                and set(r["checker_options"]["profiles"]) == profiles <= r["checkers"].keys(), item)
        require(all(r[k].strip() for k in ("pre_sql", "native_sql", "reference_sql", "candidate_sql"))
                and "INSERT INTO" in r["pre_sql"]
                and sha256(r["candidate_sql"].encode()).hexdigest() == r["candidate_sql_sha256"], item)
        if r["variant_tag"] in ("D", "R*"):
            require(item == f"{r['op_id']}::{r['variant_tag']}", item)
        if r["variant_tag"] in ("D", "R*", "G1a_rstar", "G1c_d_sql"):
            key = "native_sql" if r["variant_tag"] in ("D", "G1c_d_sql") else "reference_sql"
            require(r["candidate_sql"] == r[key], item)
    for key in ("cohort", "layer", "framework", "suite", "class"):
        field = "expected_class" if key == "class" else key
        require(Counter(r[field] for r in rows) == receipt["by_" + key], key)
    suites = {s: [r for r in rows if r["suite"] == s] for s in receipt["by_suite"]}
    sizes = {s: len(group) for s, group in suites.items()}
    sizes["all_combined"] = len(rows)
    require(sizes == p0["suite_counts"] == audit["suite_counts"], "suite counts")
    groups = dict(suites, all_1405=rows)
    # R2-B renames the stress suite and adds the combined canonical partition.
    del groups["llm_and_hard_cases"]
    for cohort, name in COHORTS.items():
        group = groups[name] = [r for r in rows if r["cohort"] == cohort]
        require(Counter(r["layer"] for r in group) == receipt["by_cohort_layer"][cohort]
                and Counter(r["expected_class"] for r in group) == receipt["by_cohort_class"][cohort],
                cohort)
    require({k: len(v) for k, v in groups.items()} == stock["partition_counts"], "partition counts")
    verify_matrix(groups, matrix, stock["stock_pg_v2_vs_f2obs"], online=True)
    original = {k: [earlier_run(r) for r in group] for k, group in dict(suites, all_combined=rows).items()}
    verify_matrix(original, p0["part_b_competing_checkers"], p0["part_a_stock_pg_vs_f2obs"])
    return index, options
