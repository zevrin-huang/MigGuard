"""One-command offline reproducibility verifier for MigGuard (PVLDB Vol. 20 EA&B).

Verifies all headline metrics reported across Sections 2-6 and Tables 1-4
directly against the released canonical result summaries in results/*.json.

Usage:
    PYTHONDONTWRITEBYTECODE=1 python -B verify_reproducibility.py
"""

import sys

sys.dont_write_bytecode = True

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
BENCHMARKS = ROOT / "benchmarks"
AUDITS = ROOT / "eval_harness" / "audits"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


CHECKS_PASSED = 0


def check(label: str, actual, expected, tol: float | None = None):
    global CHECKS_PASSED
    if tol is not None:
        ok = abs(float(actual) - float(expected)) <= tol
    else:
        ok = actual == expected
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {label:<56s} actual={actual!r} (expected={expected!r})")
    if not ok:
        raise AssertionError(f"Mismatch for {label}: got {actual!r}, expected {expected!r}")
    CHECKS_PASSED += 1


def main():
    p01 = load_json(RESULTS / "p0_1_deterministic.json")
    p02 = load_json(RESULTS / "p0_2_checkers.json")
    p03 = load_json(RESULTS / "p0_3_deep_stats.json")
    p14 = load_json(RESULTS / "p1_4_oltp_replay.json")
    r2a = load_json(RESULTS / "r2_a_reconcile.json")
    r2b = load_json(RESULTS / "r2_b_results.json")
    r2c = load_json(RESULTS / "r2_c_scale_oltp.json")
    r2d = load_json(RESULTS / "r2_d_kernel_necessity.json")

    print("=== 1. MigObs Kernel Instrumentation & Scale Invariance (§2) ===")
    check("MigObs patch added non-blank LOC", p02["f2obs_patch_loc_audit"]["total_added_nonblank_lines"], 309)
    check("MigObs patch matches PostgreSQL 16.15 C-source audit", r2a["item1_symbols"]["patch_totals"]["added_nonblank"], 309)
    nonempty = r2c["scale_summary"]["All"]["nonempty"]
    empty = r2c["scale_summary"]["All"]["empty"]
    check("Scale invariance 8-row vs 1M-row exact agreement", f"{nonempty['equal']}/{nonempty['n']}", "175/175")
    check("Empty fixture missed E2 count vs 1M-row (all 5 E2 ops)", empty["events"]["E2"]["only_1m"], 5)

    print("\n=== 2. Benchmark Cohorts & Semantic Audits (§3) ===")
    census = load_json(BENCHMARKS / "django_extraction_census.json")
    dev60 = load_json(BENCHMARKS / "django_dev_60_ids.json")
    holdout260 = load_json(BENCHMARKS / "django_holdout_260_ids.json")
    frame = load_json(BENCHMARKS / "django_frame_verification.json")
    alembic = load_json(BENCHMARKS / "alembic_38_corpus.json")
    alembic_rstar = load_json(BENCHMARKS / "alembic_38_rstar.json")
    boundary_lines = (BENCHMARKS / "boundary_450_dataset.jsonl").read_text(encoding="utf-8").splitlines()
    schema_ops = sum(r["schema_editor_operations"] for r in census["repositories"].values())
    check("Django extraction funnel (total -> schema -> eligible)", (census["operations"], schema_ops, census["eligible"]), (2682, 2004, 785))
    check("Django replay digest parity across 4 repos", all(r["django_digest"] == r["replay_digest"] for r in frame["repository_checks"].values()), True)
    check("Django evaluation split (60 dev + 260 holdout)", (len(dev60), len(holdout260)), (60, 260))
    check("Alembic cross-framework operations (prefect + mlflow)", (alembic["n"], len(alembic_rstar)), (38, 38))
    check("Boundary adversarial benchmark scripts", len(boundary_lines), 450)
    s5 = p03["s5_c2_audit"]
    check("Forward C4 semantic audit sample size", s5["sample_size"], 100)
    check("Forward C4 strict equivalence rate (95/100)", s5["primary"]["k"], 95)
    check("Forward C4 non-equivalent items all in Type Rewrite", s5["non_equivalent_by_layer"], {"tr": 5})
    rev = r2a["item6_c2"]["audit"]["summary"]
    check("Reverse C2 false-rejection audit sample size", rev["n"], 50)
    check("Reverse C2 false rejections", rev["false_rejection"]["k"], 0)

    print("\n=== 2b. 3-Family Cross-Model Blind Audit & Author Sign-Off (§3.3) ===")
    audit3 = load_json(AUDITS / "three_family_audit_summary.json")
    signoff = load_json(AUDITS / "three_family_author_signoff.json")
    f3_bin = audit3["forward"]["granularity_binary"]["three_rater"]
    f3_ht = audit3["forward"]["horvitz_thompson"]["majority_vote"]
    r3_fr = audit3["reverse"]["granularity_binary_false_rej"]["three_rater"]
    r3_4 = audit3["reverse"]["granularity_4class"]["three_rater"]
    r3_ht = audit3["reverse"]["horvitz_thompson"]["majority_vote"]["population_weighted_rates_by_subclass"]
    check("Forward 100 binary 3-way unanimous agreement", f"{f3_bin['unanimous_exact_k']}/{f3_bin['n']}", "96/100")
    check("Forward 100 binary Fleiss' kappa", round(f3_bin["fleiss_kappa"], 4), 0.7752)
    check("Forward 100 binary Gwet's AC1", round(f3_bin["gwet_ac1"], 4), 0.9697)
    check("Forward 100 majority HT non-equivalence (%)", round(f3_ht["ht_noneq_rate"] * 100, 2), 2.31)
    check("Reverse 50 false-rejection unanimous 0/50", f"{r3_fr['unanimous_exact_k']}/{r3_fr['n']} (AC1={r3_fr['gwet_ac1']:.4f})", "50/50 (AC1=1.0000)")
    check("Reverse 50 4-class 3-way unanimous agreement", f"{r3_4['unanimous_exact_k']}/{r3_4['n']}", "48/50")
    check("Reverse 50 4-class Fleiss' kappa", round(r3_4["fleiss_kappa"], 4), 0.9199)
    check("Reverse 50 4-class Gwet's AC1", round(r3_4["gwet_ac1"], 4), 0.9700)
    check("Reverse 50 majority HT true_semantic_break (%)", round(r3_ht["true_semantic_break"] * 100, 2), 87.72)
    check(
        "First-author sign-off matches majority counts",
        (
            signoff["final_forward_counts"]["equivalent_or_transient"],
            signoff["final_forward_counts"]["borderline_concurrency"],
            signoff["final_forward_counts"]["divergent_failure_domain"],
            signoff["final_reverse_counts"]["true_semantic_break"],
            signoff["final_reverse_counts"]["true_catalog_divergence"],
            signoff["final_reverse_counts"]["debatable_strictness"],
            signoff["final_reverse_counts"]["false_rejection"],
        ),
        (95, 3, 2, 40, 2, 8, 0),
    )

    print("\n=== 3. Diagnostic Checkers (1,405 Scripts) & Stock-PG v2 (§4) ===")
    stock_blk = r2b["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    mat_all = stock_blk["stratified_verifier_matrix"]["all_1405"]
    mat_can = stock_blk["stratified_verifier_matrix"]["canonical_776"]
    mat_str = stock_blk["stratified_verifier_matrix"]["stress_llm_629"]
    t4_comb = r2b["task4_closed_loop_divergence_scan"]["combined_1452"]
    check("Total diagnostic scripts evaluated", p02["suite_counts"]["all_combined"], 1405)
    check("Canonical vs Stress split", (stock_blk["partition_counts"]["canonical_776"], stock_blk["partition_counts"]["stress_llm_629"]), (776, 629))
    check("Stock-PG v2 vs MigGuard-Oracle disagreements on 1,405 ORM scripts",
          stock_blk["stock_pg_v2_residual_audit"]["full_verifier_online_pass_disagreements_count"], 0)
    check("Closed-loop Stock-PG v2 vs MigObs exact byte-for-byte matches",
          f"{t4_comb['executable_exact_byte_matches']}/{t4_comb['executable_turns_total']}", "2031/2031")
    check("Squawk + AX Canonical C3 TPR (%)", round(mat_can["squawk_pg16_ax_masked"]["c3_vs_c4_excl_tr"]["tpr"] * 100, 1), 100.0)
    check("Squawk + AX Stress C3 TPR (%)", round(mat_str["squawk_pg16_ax_masked"]["c3_vs_c4_excl_tr"]["tpr"] * 100, 1), 65.2)
    check("Squawk + AX Canonical Type-Widen FPR (%)", round(mat_can["squawk_pg16_ax_masked"]["tn_c4_fp"]["fpr"] * 100, 1), 100.0)
    check("pgfence snapshot Canonical C3 TPR (%)", round(mat_can["pgfence_snapshot_lock_core"]["c3_vs_c4_excl_tr"]["tpr"] * 100, 1), 100.0)
    check("pgfence snapshot Canonical C4 FPR* (%)", round(mat_can["pgfence_snapshot_lock_core"]["c3_vs_c4_excl_tr"]["fpr"] * 100, 1), 19.7)
    check("pgfence snapshot Stress C3 TPR (%)", round(mat_str["pgfence_snapshot_lock_core"]["c3_vs_c4_excl_tr"]["tpr"] * 100, 1), 83.5)
    check("Eugene trace Canonical crash/error rate (%)", round(mat_can["eugene_trace_scan_only"]["unsupported_or_error_rate"] * 100, 1), 13.9)
    check("migrate-safe measure Stress C3 TPR (%)", round(mat_str["migrate_safe_measure_dynamic"]["c3_vs_c4_excl_tr"]["tpr"] * 100, 1), 69.6)
    check("migrate-safe measure Silent C2 pass rate (%)", round((1 - mat_all["migrate_safe_measure_dynamic"]["c2_semantic_detection"]["incidental_flag_rate"]) * 100, 1), 60.9)

    print("\n=== 4. Boundary & Adversarial Suite (N = 450, §4.2) ===")
    steel = r2d["partition_summaries"]["all_450"]["stock_variants"]["stock_v2_txwrap_debug1_steelman"]
    check("Stock-PG v2 event-count exact match on 450 boundary scripts", steel["event_count_exact_match_count"], 334)
    check("Stock-PG v2 hazard TPR vs R* on 450 boundary scripts (%)", round(steel["hazard_vs_rstar"]["tpr"] * 100, 1), 61.4)
    check("Stock-PG v2 E4 (FK scan) TPR on 450 boundary scripts (%)", round(steel["per_event"]["E4"]["tpr"] * 100, 1), 38.0)
    check("Stock-PG v2 E5 (NOT NULL scan) TPR on 450 boundary scripts (%)", round(steel["per_event"]["E5"]["tpr"] * 100, 1), 42.2)

    print("\n=== 5. Deterministic Baselines & LLM Repair (§5) ===")
    t1 = r2b["task1_multi_stmt_ast_rules_v2"]
    dj_d2 = sum(1 for r in t1["holdout_260"]["rows"] if r["D2_v2"]["class"] == "C4")
    al_d2 = sum(1 for r in t1["alembic_38"]["rows"] if r["D2_v2"]["class"] == "C4")
    dj_zdm = sum(1 for r in p01["cohorts"]["holdout"]["items"] if r["D3"]["class"] == "C4")
    check("AST-Rules v2 Mode B (D2_v2) Django holdout C4", f"{dj_d2}/260", "245/260")
    check("AST-Rules v2 Mode B (D2_v2) Alembic C4", f"{al_d2}/38", "38/38")
    check("Django ZDM plugin holdout C4", f"{dj_zdm}/260", "260/260")
    fg = r2a["item2_fair_gate"]["primary_5family"]
    check("Mode A (ungated) 5-family MigGuard (O) C4", f"{fg['ungated']['O']['c4']}/1300", "1163/1300")
    check("Mode A (ungated) 5-family Catalog+Squawk (X) C4", f"{fg['ungated']['X']['c4']}/1300", "1055/1300")
    check("Mode B (gated) 5-family MigGuard (O) C4", f"{fg['gated_all_260']['O']['c4']}/1300", "1243/1300")
    check("Mode B (gated) 5-family Catalog+Squawk (X) C4", f"{fg['gated_all_260']['X']['c4']}/1300", "1226/1300")
    res_pool = t1["cross_llm_and_residual_analysis"]["llm_on_residual_v2_M"]["pooled"]
    check("15-op residual 5-family MigGuard (O) C4", f"{res_pool['O']['c4']}/75", "65/75")
    check("15-op residual 5-family Catalog+Squawk (X) C4", f"{res_pool['X']['c4']}/75", "54/75")
    casc = t1["cross_llm_and_residual_analysis"]["determinism_first_cascade_d2v2_plus_llm_1300"]["pooled"]["O"]["cascade_c4"]
    check("Determinism-first Cascade (AST-Rules v2 + MigGuard) C4", f"{casc}/1300", "1290/1300")

    print("\n=== 6. Concurrent 1M-5M Row fsync=on OLTP Validation (§6) ===")
    pt = r2c["paired_tests"]["60_pooled"]["write_max_ms"]
    check("Paired 1M-row OLTP comparable pairs", pt["n"], 56)
    check("Paired OLTP write_max wins / losses", (pt["wins"], pt["losses"]), (50, 6))
    check("Paired OLTP median comparator write_max (ms)", round(pt["comparison"]["median"], 1), 493.7)
    check("Paired OLTP median C4 write_max (ms)", round(pt["C4"]["median"], 1), 34.8)
    fact = {(x["layer"], x["arm"], x["regime"]): x for x in r2c["factorials"]}
    check("Global lock_timeout=100ms CIC INVALID trials (5M rows)", fact["uui", "C4", "lock_timeout_retry"]["invalid_attempt_trials"], 5)
    check("Attach-only retry CIC INVALID trials (5M rows)", fact["uui", "C4", "selective_attach"]["invalid_attempt_trials"], 0)
    deadlocks = [t for t in r2c["oltp"]["trials"] if t["cohort"] == "Deadlock" and t["arm"] == "comparison"]
    check("Const-default comparator 40P01 deadlocks", f"{sum(t['ddl']['error'] == '40P01' for t in deadlocks)}/{len(deadlocks)}", "3/3")

    print(f"\nALL {CHECKS_PASSED}/{CHECKS_PASSED} REPRODUCIBILITY CHECKS PASSED!")


if __name__ == "__main__":
    main()
