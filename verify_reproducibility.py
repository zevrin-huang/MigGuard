"""Offline verifier for the MigGuard Green experiment results and release gates."""

import argparse
import gzip
from collections import Counter, defaultdict
from math import comb, isclose
import re
from statistics import median
import hashlib
import json
from pathlib import Path
import sys

from eval_harness.checker_manifest import verify_manifest

HERE = Path(__file__).resolve().parent
ARMS = (
    "default", "zero_dt_prompt", "zero_dt_protocol", "squawk_k3",
    "catalog_only", "catalog_squawk", "migguard_repair",
)
MODELS = ("gemini-3.8-flash", "gpt-6-luna", "gpt-6.2-sol", "qwen3.8-flash", "deepseek-flash")
RESULT_FILES = (
    "green_holdout_260_scores_compact.json", "green_holdout_260_analysis.json",
    "green_alembic_38_analysis.json", "green_provenance_and_parity.json",
    "green_stage2_diagnostics.json", "p0_1_deterministic.json",
)
DESIGN_FILES = ("green_oltp_design.json", "green_oltp_firewall.json")
ARM_FIELDS = {"arm", "comparator_arm", "forward_arm", "left_arm", "right_arm", "baseline"}
ARM_MAPS = {"arms", "by_arm", "saved_by_arm", "paired_vs_migguard_repair"}
AUDIT_SPECS = {
    "main_forward": ("forward", "semantic_bug", (51, 92, .571428571428572, .9390862944162438),
                     1233, 4, .04065287915652879),
    "main_reverse": ("reverse", "false_rejection", (46, 50, None, 1.0), 603, 0, 0.0),
    "catsq_forward": ("forward", "semantic_bug", (24, 47, .6453900709219855, .9549143372407574),
                      1198, 2, .039510294936004456),
}


RELEASE_DIGESTS = {
    "benchmarks/scale_replay_scripts.json": "80764eaa52d2b4c75c463b74ee98e7ae4a657e8f6a72f2e510159f0ec5d2a588",
    "benchmarks/alembic_38_corpus.json": "9cdce05e310436551c7db88c5af0315b8a38c9e2e637a278568c4929a8ee34e2",
    "benchmarks/alembic_38_rstar.json": "48cc4bd365a3af28b196739ceb888bc7507c1572f3b688192d92daffc3925330",
    "benchmarks/boundary_450_dataset.jsonl": "63676424435f4f6e9a19a067208d6870c80f3ae3d4c29e2c76247031028170e6",
    "benchmarks/django_320_corpus.json.gz": "07039b5fad94b91968876b7e8e64116a4aa2ba8182df87f5d0e2dace29f746bf",
    "benchmarks/django_dev_60_ids.json": "8c9bb71878ac9cb219850dd996ad18450349290f82676d1d6964e7035735f8be",
    "benchmarks/django_extraction_census.json": "32d80170de1fdca5d54428aa2b12c8dacab53a1e18749ab2be2320731388e752",
    "benchmarks/django_frame_verification.json": "8c2b18976caf75416a6aa8b0564300319bd52ac31e01466c2ab8bb288e72b8a3",
    "benchmarks/django_holdout_260_ids.json": "a3bcef9515bc4b2549fd8fcc53905de38199e47ad55803923e30c0ef0ba49d41",
    "benchmarks/green_oltp_design.json": "79ebaf85457b6e6475080225475820a9ac4f056f004329660235bc773010d586",
    "benchmarks/green_oltp_firewall.json": "e338157b77afdc573f5b2366513eb1db50758ee6b6da244439f4dac5b682e5fa",
    "eval_harness/audits/green_3family_audit_summary.json": "10d89326d3d35b6fa102a069cdda1450503761876bccc776af693c9cf3b69d95",
    "eval_harness/audits/green_3family_author_signoff.json": "8ce1ec7d6a9713003ad1f600fefca241083128c416516fd61a00cd10744e45cd",
    "eval_harness/audits/green_blind_audit_150_astra.json": "b27500b19eed91f93b03320b6913866913fd88efff496c4e938a5b5799c68743",
    "eval_harness/audits/green_blind_audit_150_carbon.json": "cb4c5a32c9d641758c58584e7129176610141e11311f39a13d6aca09c97964b1",
    "eval_harness/audits/green_blind_audit_150_input.json": "c3081875c97b83e25b9c11a1392d8d1e11e0519cc6baa1021de1bc792be27570",
    "eval_harness/audits/green_blind_audit_150_key.json": "c6eaa63a33beedb66f2fd3bc4693bff00fdf3d11766d6b805832517262c4f0a1",
    "eval_harness/audits/green_blind_audit_150_opus.json": "c24248835744cbc3b27460d8f51de309d6d8e47138b997a1e2a2cf935daf4a37",
    "eval_harness/audits/green_blind_audit_50_catsq_astra.json": "0ee1d86abae2f105c3c42fd039837424ca1d83e560c6ca386a2e64762b82ba06",
    "eval_harness/audits/green_blind_audit_50_catsq_carbon.json": "00ba14df1d6227d587a431d066bc592a4027c26531dee019c029ee0942af1719",
    "eval_harness/audits/green_blind_audit_50_catsq_input.json": "42bdfa4b98447db0a3543b2c0945c3e7b348e7dfaaedf295520fe519534df3fc",
    "eval_harness/audits/green_blind_audit_50_catsq_key.json": "04c634e50b152b3ea498a3fddfa71b40c7630592cdb08eab8ade3996260d4afc",
    "eval_harness/audits/green_blind_audit_50_catsq_opus.json": "4ab990fad9d4b2b2e3d661ddf13db30fd9209835fdec71c19468a9f24998d6d5",
    "results/green_alembic_38_analysis.json": "0bf1bd98667c58508c6ecf9ee13c9cc7c52f15d2e356d241741ba946bd25aedc",
    "results/green_holdout_260_analysis.json": "134cb8bb4cb6672a9e5296c3483fb1db9b1b3a0a6ac1eb6ec7d69e778c584a97",
    "results/green_holdout_260_scores_compact.json": "ba7ad1534540afdddda8355e155cef8ec632487899b1141828182a216edb84bd",
    "results/green_oltp_raw_inventory_sha256.json": "4c52ee80a50982fbfabab9da4761c985aa3e52d16f03a2e9e0ee6fca822a3967",
    "results/green_oltp_replay.json": "9a985d76e4bd4c0a91b7286ddb77268d0581e5f1cac9c12e9c2f2734b746eb05",
    "results/green_oltp_replay_analysis.json": "fc2c4896d7cb95122b57b6e9daa86a748815ed564370bd532e6d2a81ac09c04f",
    "results/green_provenance_and_parity.json": "cdd0bb499be4cc74a6ab07614622adf3b00e025cacd7a9d357d66dc7363039ec",
    "results/green_stage2_diagnostics.json": "b2c025126f65ecff71c711cb18f5b34f835c1fddd25787d7227ba74935436b80",
    "results/green_trajectories_9980_sha256.json": "895f8b39e0cde4a6a26c04fadab04199cbee40e46f4fe640110ffa86dca3aab5",
    "results/p0_1_deterministic.json": "95c5a417fb993f6484ce9eaaed9a29db5a65ae51aed4bbe230493f1286167749",
    "results/p0_2_checkers.json": "60ffb8cfd91e0820e84b8612f9768a764b7e6d768d271f11b8c34d69e09e5a18",
    "results/p1_4_oltp_replay.json": "395f3e2d81b8ca7def51c2a40da4060887afa53e3613d1099c1bcd9fad4681bc",
    "results/posthoc_online_hardening.json": "cd37e60ed5f8ee38c79167bc8dceed9e47b0850832e486b2415413e7734004e2",
    "results/r2_a_reconcile.json": "0d9957d3447b6f54515bb3db136b889bf4fdfbd2fbcfa7e137e59dbf306f7e8c",
    "results/r2_b_results.json": "633f7cabe78e7871967c77f871577c354efab7f6f168af4447872471ac0df94b",
    "results/r2_c_scale_oltp.json": "a03f48d316972d6e5cdee5b7cded9e4010cab7e6ba862ff19ad4718e43cba9d6",
    "results/r2_d_kernel_necessity.json": "29dd139881911a5e82f457da8dd1fd6384088a4a18799a4483b9b54d7053d3ba",
    "results/r2_e_production_hazards.json": "dcefd108a5d78dbe032c4bcf9340455b8e2d948947998386ca1e0a076f1ddeea",
    "results/checkers_1405_manifest_sha256.json": "cacc4203099114374417193f3e8bf95e27419e8b16ce599d0c72893e027e3209",
    "results/ast_prescreen_and_stage1_oltp.json": "9282ecf32547d020d8512d2055ccdd38b5627616b15e2e8a0fe43d59ad70fabd",
    "results/pgfence_snapshot_repair_1300.json": "6ddee41a2fee5f789586192dbe6e5b88df38e4fc8431c7908c0e1143f51f7cda",
}
LEGACY_ARM = re.compile(r"(?<![a-z0-9])(?:arm(?:[01]|_[bcxo])|o[u]rs|f[2]_repair_loop|exec[_]catalog(?:_only|_squawk_ax)|squawk[_]ax_best|pgerror[_]best)(?![a-z0-9])", re.I)


def check(label, actual, expected):
    if actual != expected:
        raise ValueError(f"{label}: got {actual!r}, expected {expected!r}")


def lf_sha256(path):
    if path.suffix == ".gz":
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load(path):
    return json.loads(gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes())


def formal_arm_names(value, location):
    if isinstance(value, dict):
        for key, item in value.items():
            where = f"{location}.{key}"
            if (key == "arm" and location.startswith("results/ast_prescreen_and_stage1_oltp.json.experiment_B.")
                    and ".trials[" in location):
                check("Stage-1 trial arm", item in ("D", "R"), True)
            elif key in ARM_FIELDS and isinstance(item, str) and item not in ARMS:
                raise ValueError(f"Unregistered arm at {where}: {item!r}")
            if key in ARM_MAPS and isinstance(item, (dict, list)):
                unregistered = set(item) - set(ARMS)
                if unregistered:
                    raise ValueError(f"Unregistered arms at {where}: {sorted(unregistered)}")
            if key in {"O", "X", "B", "C"}:
                cohort_axis = location.endswith((".cohorts", ".groups")) and key in {"A", "B"}
                scale_axis = ("p1_4_oltp_replay.json." in location and key == "C"
                              and location.endswith((".analysis", ".completed_trials", ".requested_full_trials")))
                if not (cohort_axis or scale_axis):
                    raise ValueError(f"Unregistered shorthand at {where}")
            formal_arm_names(item, where)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            formal_arm_names(item, f"{location}[{index}]")


def verify_deterministic(compact, deterministic):
    ops = compact["holdout_ids"]
    rows = deterministic["holdout_outcomes"]
    check("Holdout operations", len(set(ops)), 260)
    check("Deterministic coverage", set(ops), set(rows))
    check("Frozen v11 sources of the deterministic projection", deterministic["source_sha256"], {
        "r2_b_results.json": "459672ec0f6d1c289f73981da02c49d491bdd02a456b5ca3a3539342e15c637c",
        "p0_1_deterministic.json": "d52ce5fa15a5076ece95695041ac52322d9955ef83496e17ce1672111c071183",
    })
    fields = ("native_orm", "pg_schema_diff_strict", "pg_schema_diff_gated",
              "ast_rules_v2_raw", "ast_rules_v2_gated", "django_zdm")
    check("Deterministic generator C4 counts",
          tuple(sum(row[field] for row in rows.values()) for field in fields),
          (124, 100, 224, 245, 245, 260))
    for local, gate in (("native_orm", "native_d_c4"), ("ast_rules_v2_gated", "deterministic_cascade_c4")):
        check(f"{local} operation-level gate",
              {op: row[local] for op, row in rows.items()},
              {op: compact["gates"][op][gate] for op in ops})


def verify_baselines(results_dir, benchmarks):
    checkers = load(results_dir / "p0_2_checkers.json")
    reconcile = load(results_dir / "r2_a_reconcile.json")
    baselines = load(results_dir / "r2_b_results.json")
    scale = load(results_dir / "r2_c_scale_oltp.json")
    boundary = load(results_dir / "r2_d_kernel_necessity.json")
    check("MigObs independently audited LOC",
          (checkers["f2obs_patch_loc_audit"]["total_added_nonblank_lines"],
           reconcile["item1_symbols"]["patch_totals"]["added_nonblank"]), (309, 309))
    nonempty, empty = (scale["scale_summary"]["All"][k] for k in ("nonempty", "empty"))
    check("8-row vs 1M event-set agreement and empty-fixture E2 misses",
          (nonempty["equal"], nonempty["n"], empty["events"]["E2"]["only_1m"]), (175, 175, 5))
    census = load(benchmarks / "django_extraction_census.json")
    schema_ops = sum(row["schema_editor_operations"] for row in census["repositories"].values())
    check("Django extraction funnel", (census["operations"], schema_ops, census["eligible"]), (2682, 2004, 785))
    frame = load(benchmarks / "django_frame_verification.json")
    check("Django replay digests", len(frame["repository_checks"]), 4)
    check("All Django replay digests match",
          all(r["django_digest"] == r["replay_digest"] for r in frame["repository_checks"].values()), True)
    check("Django dev/holdout split",
          tuple(len(load(benchmarks / f"django_{k}_ids.json")) for k in ("dev_60", "holdout_260")),
          (60, 260))
    check("Alembic registered transfers and references",
          (load(benchmarks / "alembic_38_corpus.json")["n"],
           len(load(benchmarks / "alembic_38_rstar.json"))), (38, 38))
    check("Boundary cases", len((benchmarks / "boundary_450_dataset.jsonl").read_bytes().splitlines()), 450)
    stock = baselines["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    check("Checker denominator and executable agreement",
          (checkers["suite_counts"]["all_combined"],
           stock["partition_counts"]["canonical_776"], stock["partition_counts"]["stress_llm_629"],
           stock["stock_pg_v2_residual_audit"]["full_verifier_online_pass_disagreements_count"]),
          (1405, 776, 629, 0))
    matrix = stock["stratified_verifier_matrix"]
    canonical, stress, all_scripts = (matrix[k] for k in ("canonical_776", "stress_llm_629", "all_1405"))
    profile_points = (
        canonical["squawk_pg16_ax_masked"]["c3_vs_c4_excl_tr"]["tpr"],
        stress["squawk_pg16_ax_masked"]["c3_vs_c4_excl_tr"]["tpr"],
        canonical["squawk_pg16_ax_masked"]["tn_c4_fp"]["fpr"],
        canonical["pgfence_snapshot_lock_core"]["c3_vs_c4_excl_tr"]["tpr"],
        canonical["pgfence_snapshot_lock_core"]["c3_vs_c4_excl_tr"]["fpr"],
        stress["pgfence_snapshot_lock_core"]["c3_vs_c4_excl_tr"]["tpr"],
        canonical["eugene_trace_scan_only"]["unsupported_or_error_rate"],
        1 - all_scripts["migrate_safe_measure_dynamic"]["c2_semantic_detection"]["incidental_flag_rate"],
    )
    check("Checker percentages", tuple(round(p * 100, 1) for p in profile_points),
          (100.0, 65.2, 100.0, 100.0, 19.7, 83.5, 13.9, 60.9))
    steel = boundary["partition_summaries"]["all_450"]["stock_variants"]["stock_v2_txwrap_debug1_steelman"]
    check("Boundary exact event count", steel["event_count_exact_match_count"], 334)
    check("Boundary TPRs", tuple(round(100 * p, 1) for p in (steel["hazard_vs_rstar"]["tpr"],
          *(steel["per_event"][event]["tpr"] for event in ("E4", "E5")))), (61.4, 38.0, 42.2))
    ast38 = baselines["task1_multi_stmt_ast_rules_v2"]["alembic_38"]["rows"]
    check("AST-Rules Alembic C4s", (sum(r["D2_v2"]["class"] == "C4" for r in ast38), len(ast38)), (38, 38))
    fact = {(r["layer"], r["control_variant"], r["regime"]): r for r in scale["factorials"]}
    check("CIC invalid builds",
          tuple(fact["uui", "C4", regime]["invalid_attempt_trials"] for regime in
                ("lock_timeout_retry", "selective_attach")), (5, 0))
    deadlocks = [r for r in scale["oltp"]["trials"] if r["cohort"] == "Deadlock" and r["control_variant"] == "comparison"]
    check("Historical const-default comparator deadlocks",
          (sum(r["ddl"]["error"] == "40P01" for r in deadlocks), len(deadlocks)), (3, 3))
    print("PASS Carryover scale, benchmark, checkers, boundary, deterministic transfer, and control replays")


def verify_generators(results):
    compact, holdout, alembic, receipt, diagnostics, deterministic = (
        results[name] for name in RESULT_FILES
    )
    check("Official models", tuple(compact["models"]), MODELS)
    check("Registered arms", tuple(compact["arms"]), ARMS)
    check("Snapshot agreement", len({d["snapshot_utc"] for d in (compact, holdout, alembic, receipt, diagnostics)}), 1)
    verify_deterministic(compact, deterministic)
    ops = compact["holdout_ids"]
    modes = holdout["pooled"]["registered_models"]
    sets = [modes[k]["arms"] for k in ("mode_a", "mode_b", "cascade")]
    residual = holdout["residual_ast_v2"]["arms"]
    totals = ((617, 940, 727, 1065, 1049, 1198, 1233),
              (667, 1084, 839, 1192, 1136, 1261, 1268),
              (1225, 1267, 1012, 1288, 1270, 1294, 1294),
              (0, 42, 32, 63, 45, 69, 69))
    reqs = ((0, 0, 0, 1018, 331, 1232, 587), (0, 0, 0, 226, 184, 325, 324),
            (0, 0, 0, 34, 26, 52, 57))
    for mode, (metrics, expected) in enumerate(zip([*sets, residual], totals, strict=True)):
        for i, arm in enumerate(ARMS):
            models = [m for m in MODELS if arm in compact["scores"][m]]
            check(f"{arm} registered models", len(models), 4 if arm == "zero_dt_protocol" else 5)
            cells = [(compact["gates"][op], compact["scores"][m][arm][op]) for op in ops for m in models]
            gate = "native_d_c4" if mode == 1 else "deterministic_cascade_c4"
            selected = cells if mode != 3 else [(g, r) for g, r in cells if not g[gate]]
            c4 = sum(bool((mode in (1, 2) and g[gate]) or (r and r["final"]["class"] == "C4"))
                     for g, r in selected)
            check(f"Mode {mode}, {arm}, C4 and denominator",
                  (c4, len(selected)), (metrics[arm]["c4"], metrics[arm]["n"]))
            check(f"Mode {mode}, {arm}, frozen C4", c4, expected[i])
            if mode != 3:
                requests = sum(r["final"].get("requests", 0) for g, r in selected
                               if r and (mode == 0 or not g[gate]))
                check(f"Mode {mode}, {arm}, scored repair requests",
                      (requests, metrics[arm]["repair_requests"]), (reqs[mode][i],) * 2)

    alt = alembic["pooled"]["registered_models"]["mode_a"]["arms"]
    check("Alembic coverage", [(v["n"], v["classes"]["C2"]) for v in alt.values()], [(190, 0)] * 6)
    check("Alembic C4", tuple(alt[arm]["c4"] for arm in ARMS if arm in alt), (80, 178, 188, 184, 188, 189))
    check("Sealed saved cells", sum(b["saved_cells"] for suites in receipt["coverage"].values() for b in suites.values()), 9980)
    check("First-party provider families", tuple(receipt["providers"][m]["provider"] for m in MODELS),
          ("vertex", "openai", "openai", "dashscope", "deepseek"))
    check("Scoring terminal cells", {row["arm"] for row in diagnostics["qwen_terminals"]},
          {"catalog_squawk", "squawk_k3"})
    check("Paired mode-A hypothesis improvements",
          [holdout["registered_primary"]["registered_models"][name]["baseline"] for name in ("H1", "H2", "H3")],
          ["squawk_k3", "catalog_only", "catalog_squawk"])
    check("Paired protocol arm comparison",
          holdout["protocol_disclosed_ablation"]["registered"]["paired"]["net_c4"], -20)
    guard = holdout["production_guard"]["registered_models"]["arms"]
    check("Type Rewrite guard counts", {arm: row["flagged_winners"] for arm, row in guard.items()},
          {"squawk_k3": 15, "catalog_only": 5, "catalog_squawk": 16, "migguard_repair": 4})
    for name, expected in (("django", (11999, 12006, 8836, 8838, 1716, 1718)),
                           ("alembic", (1374, 1375, 1140, 1140, 194, 194))):
        block = receipt["stock_pg_v2_parity"][name]
        pools = (block["pooled"]["all_turns"]["verdict_category_agrees"],
                 block["pooled"]["winners"]["verdict_category_agrees"],
                 block["migguard_repair"]["executable_turns"]["exact_loop_agrees"])
        check(f"{name} parity counts", tuple(b[k] for b in pools for k in ("agree", "compared")), expected)
    print("PASS Generator gates, seven core arms, transfer, provider coverage, repair requests, and parity")


def verify_audit(directory, compact_sha):
    sys.path.insert(0, str(directory))
    try:
        from record_green_signoff import adjudicate, load_audits
        from score_green_3family_audit import frozen_summary
        from build_green_audits import check_selection
    finally:
        sys.path.pop(0)
    hashes, items = load_audits(directory)
    summary = load(directory / "green_3family_audit_summary.json")
    check("20,000-draw recomputation of both audit bundles",
          json.loads(json.dumps(frozen_summary(directory))), summary)
    compact = load(HERE / "results" / RESULT_FILES[0])
    check_selection(compact, "150", "migguard_repair", 100, 50)
    check_selection(compact, "50_catsq", "catalog_squawk", 50, 0)
    print("PASS Both seeded audit draws and exact recomputed 200-item scorer summary")
    check("Audit snapshot binding", summary["source_compact_sha256"], compact_sha)
    check("Comparison snapshot binding", summary["comparison"]["source_compact_sha256"], compact_sha)
    for scope, (split, metric, agreement, n, k, expected) in AUDIT_SPECS.items():
        bundle = summary["comparison"] if scope == "catsq_forward" else summary
        block = bundle["splits"][split]
        four, binary = (block["agreement"][name] for name in ("four_class", metric))
        check(f"{scope} agreement", (four["all_three_agree"], binary["all_three_agree"],
                                     binary["fleiss_kappa"], binary["gwet_ac1"]), agreement)
        rate = block["binary_majority_rates"][metric]
        check(f"{scope} HT rate", (rate["population_N"], rate["sample_positive"], rate["ht_rate"]),
              (n, k, expected))
    delta = summary["forward_semantic_bug_rate_difference"]
    interval = delta["independent_stratified_bootstrap_95_ci"]
    check("Cross-arm HT direction", (delta["left_arm"], delta["right_arm"],
                                    round(delta["ht_left_minus_right"] * 100, 2), interval[0] < 0 < interval[1]),
          ("migguard_repair", "catalog_squawk", .11, True))
    for path in sorted(directory.glob("green_*_key.json")):
        key = load(path)
        check(f"{path.name} snapshot binding", key["source_compact_sha256"], compact_sha)
        formal_arm_names(key, path.name)
    formal_arm_names(summary, "audit_summary")
    print("PASS Frozen audit names, agreement, HT rates, and eight LF hashes")

    signoff_path = directory / "green_3family_author_signoff.json"
    signoff = load(signoff_path)
    check("Sign-off author", signoff["author"], "Zebin Huang")
    check("Sign-off hashes", signoff["lf_sha256"], hashes)
    overrides, decisions, counts = adjudicate(items, [f"{k}={v}" for k, v in signoff["overrides"].items()])
    check("Sign-off file", (signoff["items"], signoff["final_counts"], signoff["overrides"]),
          (decisions, counts, overrides))
    formal_arm_names(signoff, signoff_path.name)
    print("PASS Explicit sign-off and all adjudicated verdicts")


def verify_oltp(design_dir, results_dir, compact_sha):
    design, firewall = (load(design_dir / n) for n in DESIGN_FILES)
    for name, block in zip(DESIGN_FILES, (design, firewall), strict=True):
        formal_arm_names(block, name)
        check(f"{name} compact hash", block["source_compact_sha256"], compact_sha)
    design_sha = lf_sha256(design_dir / DESIGN_FILES[0])
    check("OLTP firewall", (firewall["pass_offline"], firewall["manifest_sha256"]), (True, design_sha))
    check("OLTP rows, paired cohorts, repeats",
          (design["rows"], [len(pairs) for pairs in design["cohorts"].values()], design["repeats"]),
          (1000000, [44, 60], 3))
    replay_path = results_dir / "green_oltp_replay.json"
    replay = load(replay_path)
    formal_arm_names(replay, replay_path.name)
    check("OLTP results binding and scale", (replay["manifest_sha256"], replay["rows"]), (design_sha, 1000000))
    expected = {(pair["pair_id"], pair[key]["arm"], repeat)
                for pairs in design["cohorts"].values() for pair in pairs
                for key in ("migguard_repair", "comparison") if pair[key]["executable"]
                for repeat in range(1, design["repeats"] + 1)}
    successful = [(row["pair_id"], row["arm"], row["repeat"]) for row in replay["trials"]]
    check("Unique successful trials", len(set(successful)), len(successful))
    failed = {(row["pair_id"], row["arm"], row["repeat"]) for row in replay["failed_trials"]}
    rejected_fixtures = {pair for pair, rows in replay["fixtures"].items()
                         if len({row["strategy"] for row in rows if "error" in row}) == 2
                         and not any("table" in row for row in rows)}
    check("OLTP trial accounting", set(successful) | failed | {t for t in expected if t[0] in rejected_fixtures},
          expected)
    published = load(results_dir / "green_oltp_replay_analysis.json")
    formal_arm_names(published, "green_oltp_replay_analysis.json")
    source_sha = replay["source_replay_lf_sha256"]
    check("OLTP analysis binding", (published["source_replay_lf_sha256"], published["manifest_sha256"]),
          (source_sha, design_sha))
    check("PostgreSQL 16.15 durability", [replay["postgres_settings"][k]["value"] for k in
          ("server_version_num", "fsync", "synchronous_commit", "full_page_writes")], ["160015", "on", "on", "on"])
    check("Analysis settings", published["postgres_settings"], replay["postgres_settings"])
    check("Raw reconciliation", (len(successful), published["raw_recheck"]["checked_trials"],
          published["raw_recheck"]["mismatches"]), (618, 618, 0))
    verify_inventory(load(results_dir / "green_oltp_raw_inventory_sha256.json"), successful, source_sha)
    verify_peak_write(design, replay, published)
    print("PASS 103/104 pairs, 618 trials, 1,236 raw stream hashes and zero frozen recheck mismatches")
    print("PASS Peak-write medians and paired tests for hazard (39/4/0, 3.92x), random (27/33/0, 0.98x) and pooled")


def verify_citation():
    import yaml

    citation = yaml.safe_load((HERE / "CITATION.cff").read_bytes())
    people = [
        ("Zebin", "Huang", None),
        ("Youhuan", "Li", "liyouhuan"),
        ("Qin", "Wang", "qinwang"),
        ("Yuncheng", "Shi", "shiyuncheng"),
        ("Yijun", "Huang", "yijunhuang.hnu@gmail.com"),
        ("Kui", "Xiong", "xiongkui"),
    ]
    software_authors = []
    for given, family, email in people:
        address = email or (family + given).lower()
        if "@" not in address:
            address += "@hnu.edu.cn"
        software_authors.append({"family-names": family, "given-names": given,
                                 "affiliation": "Hunan University", "email": address})
    paper_authors = software_authors + [
        {"family-names": "Xu", "given-names": "Quanqing",
         "affiliation": "OceanBase, Ant Group", "email": "xuquanqing.xqq@oceanbase.com"},
        {"family-names": "Yang", "given-names": "Chuanhui",
         "affiliation": "OceanBase, Ant Group", "email": "rizhao.ych@oceanbase.com"},
    ]
    check("CFF version", citation["cff-version"], "1.2.0")
    check("Software authors", citation["authors"], software_authors)
    check("Authors in manuscript order", citation["preferred-citation"]["authors"], paper_authors)
    check("Corresponding author", citation["contact"], [paper_authors[1]])
    print("PASS Six software authors, eight manuscript authors and Youhuan Li as corresponding author")


def verify_inventory(inventory, trials, source_sha):
    check("Raw inventory format", (inventory["algorithm"], inventory["byte_and_lf_parity"]),
          ("SHA-256", True))
    files = inventory["files"]
    expected = {f"replay/raw/{pair}-{arm}-{repeat}/{name}" for pair, arm, repeat in trials
                for name in ("requests.csv", "locks.jsonl")}
    check("Complete request/lock inventory", {k for k in files if k.startswith("replay/raw/")}, expected)
    check("Archive coverage", (inventory["raw_files"], inventory["checked_files"], len(files)),
          (1236, 1239, 1239))
    for name, entry in files.items():
        if entry["bytes"] <= 0 or not all(re.fullmatch("[a-f0-9]{64}", entry[k])
                                           for k in ("sha256", "lf_sha256")):
            raise ValueError(f"Invalid archive receipt for {name}")
        check(f"Transfer digests for {name}", (entry["sha256"], entry["lf_sha256"]),
              (entry["source_sha256"], entry["source_lf_sha256"]))
    check("Raw inventory binds frozen replay", files["replay/summary.json"]["lf_sha256"], source_sha)
    check("Raw stream byte count", sum(files[name]["bytes"] for name in expected), 1004504882)


def verify_oltp_streams(archive, inventory):
    """Check the optional release archive without unpacking 1 GB to disk."""
    import tarfile

    def digest(stream):
        sha = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
        return sha.hexdigest()

    with archive.open("rb") as stream:
        check("OLTP release archive SHA-256", digest(stream),
              "a049dbff42a67aab4b70838a8fb6c8fd45665c682f51d93e76895e6ea8fa547b")
        stream.seek(0)
        pending = {name: entry for name, entry in inventory["files"].items()
                   if name.startswith("replay/raw/")}
        with tarfile.open(fileobj=stream, mode="r|gz") as tar:
            for member in tar:
                if not member.isfile() or member.name not in pending:
                    raise ValueError(f"Unexpected or duplicate OLTP member: {member.name}")
                entry = pending.pop(member.name)
                check(f"Byte count for {member.name}", member.size, entry["bytes"])
                with tar.extractfile(member) as data:
                    check(f"SHA-256 for {member.name}", digest(data), entry["sha256"])
        check("Missing OLTP streams", len(pending), 0)
    print("PASS OLTP release archive and all 1,236 individual request and lock streams")


def verify_peak_write(design, replay, analysis):
    pairs = {pair["pair_id"]: pair for cohort in design["cohorts"].values() for pair in cohort}
    check("Design operation disjointness", len({p["op_id"] for p in pairs.values()}), 104)
    for pair in pairs.values():
        for candidate in (pair["comparison"], pair["migguard_repair"]):
            check("Selected candidate SQL digest", hashlib.sha256(candidate["sql"].encode()).hexdigest(),
                  candidate["sql_sha256"])
    by_pair = defaultdict(lambda: defaultdict(list))
    for trial in replay["trials"]:
        check("Trial clients, target rows and row preservation", (
            trial["reader_clients"], trial["writer_clients"], trial["rows"], trial["row_count_matches"]),
            (4, 2, 1000000, True))
        by_pair[trial["pair_id"]][trial["arm"]].append(trial["windows"]["ddl"]["requests"]["write"]["max_ns"] / 1e6)
    check("Fixture-only failure", set(pairs) - set(by_pair), {"A022"})
    check("Reconciled pair identities", {r["pair_id"] for r in analysis["pair_medians"]}, set(by_pair))
    for row in analysis["pair_medians"]:
        pair = pairs[row["pair_id"]]
        check("SQL binding", row["sql_sha256"], {
            pair[k]["arm"]: pair[k]["sql_sha256"] for k in ("comparison", "migguard_repair")})
        check("Matched fixture", row["fixture_attempts"], replay["fixtures"][row["pair_id"]])
        for arm, timings in by_pair[row["pair_id"]].items():
            check("Three repeats", len(timings), 3)
            check("DDL-window pair median", median(timings), row["window_medians"]["ddl"][arm]["write_max_ms"])
    for cohort, selected, completed, wlt, speedup in (
        ("A", 44, 43, (39, 4, 0), 3.92), ("B", 60, 60, (27, 33, 0), .98),
        ("pooled", 104, 103, (66, 37, 0), 1.28),
    ):
        block = analysis["cohorts"][cohort]
        ids = sorted(p for p in by_pair if cohort == "pooled" or p.startswith(cohort))
        check("Cohort membership", sorted(block["pair_ids"]), ids)
        check("Completed / selected", (block["completed"], block["selected"], len(ids)),
              (completed, selected, completed))
        comp = [median(by_pair[p][pairs[p]["comparison"]["arm"]]) for p in ids]
        repair = [median(by_pair[p]["migguard_repair"]) for p in ids]
        wins = sum(a > b for a, b in zip(comp, repair))
        losses = sum(a < b for a, b in zip(comp, repair))
        stats = block["metrics"]["write_max_ms"]
        check("Computed wins / losses / ties", (wins, losses, completed - wins - losses), wlt)
        check("Published wins / losses / ties", tuple(stats[k] for k in ("wins", "losses", "ties")), wlt)
        check("Cohort medians", (stats["comparator"]["median"], stats["migguard_repair"]["median"]),
              (median(comp), median(repair)))
        ratio = median(a / b for a, b in zip(comp, repair))
        check("Paired speedup", isclose(stats["paired_median_speedup"], ratio, rel_tol=1e-12), True)
        check("Published speedup", round(ratio, 2), speedup)
        n = wins + losses
        p = min(1.0, 2 * sum(comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n)
        check("Exact two-sided sign test", isclose(stats["tests"]["sign_p"], p, rel_tol=1e-12), True)
    motivation = analysis["motivation"]
    check("Cohort A hazard medians", tuple(round(motivation[k], 1) for k in ("comparator_median_ms", "c4_median_ms")),
          (425.0, 128.4))
    check("Both-arm DDL error pairs", {r["pair_id"] for r in analysis["ddl_error_audit"]["affected_pairs"]},
          {"A001", "A023", "A026", "A030", "B020", "B041"})
    check("Client-error pair", set(analysis["ddl_error_audit"]["client_error_diagnoses"]), {"B059"})


def verify_prescreen(data):
    boundary = data["boundary_predictions"]
    diagnostic = data["diagnostic_predictions"]
    for suite, rows, n, classes in (
        ("boundary", boundary, 450, {"C3": 220, "C4": 230}),
        ("diagnostic", diagnostic, 1405, {"C1": 6, "C2": 92, "C3": 437, "C4": 870}),
    ):
        check(f"{suite} scripts", len(rows), n)
        check(f"{suite} reference labels", Counter(r["truth"] for r in rows), classes)
        check(f"{suite} published labels", data[suite]["overall"]["classes"], classes)

    # Only C3 and C4 enter the binary metrics. A script can hit several rules.
    overall = data["boundary"]["overall"]
    reduced = data["leave_one_rule_out"]["alter_type"]["boundary"]["combined"]
    for label, rows, summary, predict, expected in (
        ("MigObs-Lite", boundary, overall["lite"], lambda r: r["lite"], (135, 6)),
        ("AST OR Lite", boundary, overall["combined"], lambda r: r["lite"] or r["hits"], (220, 155)),
        ("Without ALTER TYPE", boundary, reduced,
         lambda r: r["lite"] or set(r["hits"]) - {"alter_type"}, (220, 126)),
        ("Diagnostic AST OR Lite", diagnostic, data["diagnostic"]["overall"]["combined"],
         lambda r: r["lite"] or r["hits"], (437, 381)),
    ):
        flagged = Counter(r["truth"] for r in rows if predict(r))
        tp, fp = flagged["C3"], flagged["C4"]
        check(f"{label} true and false positives", (tp, fp), expected)
        classes = Counter(r["truth"] for r in rows)
        check(f"{label} confusion matrix", tuple(summary[k] for k in ("n", "tp", "fn", "fp", "tn")),
              (classes["C3"] + classes["C4"], tp, classes["C3"] - tp, fp, classes["C4"] - fp))
    print("PASS AST prescreen and MigObs-Lite on 450 boundary and 1,405 diagnostic scripts")


def verify_stage1_oltp(data):
    from random import Random

    metric = "ddl_window_peak_write_ms"
    full = "full_trial_peak_write_ms"
    protocol = data["protocol"]
    check("Stage-1 workload", tuple(protocol[k] for k in ("rows", "repeats", "seed", "clients")),
          (1000000, 3, 20261224, {"readers": 4, "writers": 2}))
    plan = json.dumps(protocol, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    check("Stage-1 selection plan", hashlib.sha256(plan.encode()).hexdigest(), data["plan_sha256"])
    frozen = load(HERE / "results/r2_b_results.json")["task1_multi_stmt_ast_rules_v2"]
    check("Stage-1 frozen rewriter", protocol["hashes"]["multi_stmt_rewriter.py"],
          frozen["freeze_receipt"]["rule_v2_sha256"])
    holdout = load(HERE / "results/p0_1_deterministic.json")["holdout_outcomes"]
    expected = {
        # n, native and rewritten peaks (ms), median D/R, wins, losses, ties, sign p
        "Django all_pairs": (20, 500.43, 203.26, 3.14, 18, 2, 0, 0.0004024505615234375),
        "Django ddl_clean": (19, 518.37, 194.21, 3.56, 17, 2, 0, 0.000728607177734375),
        "Alembic all_pairs": (15, 369.09, 3.88, 45.79, 13, 2, 0, 0.00738525390625),
        "Alembic ddl_clean": (14, 373.81, 6.79, 45.88, 13, 1, 0, 0.0018310546875),
    }

    def verify_group(label, pairs, stats):
        check(label + " n", stats["n"], len(pairs))
        if not pairs:
            return
        for field in (metric, full, "max_lock_wait_ms", "ddl_wall_ms", "full_trial_max_lock_wait_ms"):
            values = {a: median(p["medians"][field][a] for p in pairs) for a in "DR"}
            check(label + " " + field, stats["medians"][field], values)
        ratios = [p["paired_ratios"][metric] for p in pairs]
        wins, losses = sum(x > 1 for x in ratios), sum(x < 1 for x in ratios)
        n = wins + losses
        p = min(1, 2 * sum(comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n) if n else None
        check(label + " paired statistics",
              tuple(stats[k] for k in ("median_paired_speedup", "wins", "losses", "ties", "sign_p")),
              (median(ratios), wins, losses, len(pairs) - n, p))
        check(label + " full trial", stats["median_paired_full_trial_speedup"],
              median(pair["paired_ratios"][full] for pair in pairs))
        rng = Random(protocol["seed"])
        draws = sorted(median(rng.choices(ratios, k=len(pairs))) for _ in range(10000))
        bounds = []
        for percentile in (25, 975):
            i, frac = divmod(9999 * percentile, 1000)
            bounds.append((draws[i] * (1000 - frac) + draws[i + 1] * frac) / 1000)
        check(label + " bootstrap", stats["ci95"], bounds)
        if label in expected:
            peaks = stats["medians"][metric]
            check(label, (len(pairs), round(peaks["D"], 2), round(peaks["R"], 2),
                          round(median(ratios), 2), wins, losses, len(pairs) - n, p), expected[label])

    for orm, key, eligible, timed, reused in (
        ("Django", "holdout_260", (8, 30, 20, 63), (5, 5, 5, 5), 10),
        ("Alembic", "alembic_38", (4, 3, 5, 4), (4, 3, 4, 4), 11),
    ):
        cohort = data["cohorts"][orm]
        pairs = cohort["pairs"]
        frame = protocol["cohorts"][orm]["eligible"]
        pool = {r["op_id"]: r for r in frame}
        ids = {r["op_id"]: r["layer"] for r in frozen[key]["rows"]
               if r["D0"]["class"] == "C3" and r["D1_v2"]["class"] == "C4"
               and r["D1_v2"]["status"] == "rewritten" and r["D2_v2"]["status"] == "rewrite_pass"}
        check(orm + " v2 candidates", {op: r["layer"] for op, r in pool.items()}, ids)
        check(orm + " distinct candidates", len(frame), len(ids))
        strata = ("snn", "uui", "fk", "ci")
        check(orm + " eligibility", Counter(ids.values()), dict(zip(strata, eligible)))
        check(orm + " timed strata", Counter(p["layer"] for p in pairs), dict(zip(strata, timed)))
        check(orm + " accounting", sorted([r["op_id"] for r in pairs + cohort["excluded"]]
                                         + cohort["not_drawn"]), sorted(ids))
        check(orm + " raw audit", cohort["raw_audit"],
              {"trials_checked": 6 * len(pairs), "mismatch_count": 0, "mismatch_trials": []})
        if orm == "Django":
            check("Django v2 holdout", set(ids), {op for op, r in holdout.items()
                  if not r["native_orm"] and r["ast_rules_v2_raw"] and r["ast_rules_v2_gated"]})
            rng = Random(protocol["seed"])
            for layer in ("snn", "fk"):
                ranked = sorted(op for op, k in ids.items() if k == layer)
                rng.shuffle(ranked)
                check(layer + " shuffled IDs", [r["op_id"] for r in frame if r["layer"] == layer], ranked)
                skipped = {r["op_id"] for r in cohort["excluded"] if r["layer"] == layer}
                check(layer + " draw", [p["op_id"] for p in pairs if p["layer"] == layer],
                      [op for op in ranked if op not in skipped][:5])
        check(orm + " reused pairs", sum(r.get("timing") == "reused" for r in frame), reused)
        for i, pair in enumerate(pairs):
            row = pool[pair["op_id"]]
            check(orm + " layer", pair["layer"], row["layer"])
            if "prior_sha256" in row:
                check(orm + " timing source", row["timing"],
                      "reused" if row["prior_sha256"] == row["sha256"] else "retimed")
            trials = pair["trials"]
            order = "RD" if i % 2 else "DR"
            check(orm + " start", (pair["index"], pair["order"]), (i, order))
            check(orm + " trial order", [(t["arm"], t["repeat"]) for t in trials],
                  [(a, j) for j in (1, 2, 3) for a in (order if j != 2 else order[::-1])])
            check(orm + " rows", {(t["rows_before"], t["rows_after"]) for t in trials}, {(1000000, 1000000)})
            check(orm + " DDL success", pair["ddl_clean"], all(t["ddl_error"] is None for t in trials))
            for field, values in pair["medians"].items():
                check(orm + " pair " + field, values,
                      {a: median(t[field] for t in trials if t["arm"] == a) for a in "DR"})
            for field in (metric, full):
                values = pair["medians"][field]
                check(orm + " pair ratio", pair["paired_ratios"][field], values["D"] / values["R"])
        for group in ("all_pairs", "ddl_clean"):
            subset = [p for p in pairs if group == "all_pairs" or p["ddl_clean"]]
            label = f"{orm} {group}"
            verify_group(label, subset, cohort[group]["overall"])
            for axis, attr in (("by_layer", "layer"), ("by_start_order", "order")):
                for key, stats in cohort[group][axis].items():
                    verify_group(f"{label} {key}", [p for p in subset if p[attr] == key], stats)
    print("PASS Stage-1 AST-Rules v2 eligibility, order, peak writes, waits, CIs and sign tests "
          "on 20 Django and 15 Alembic million-row pairs")


def verify_pgfence(data, compact):
    arm = "catalog_pgfence_snapshot"
    pairs = data["pairs"]
    overall = data["overall"]
    check("pgfence checker", data["protocol"]["checker"], "@flvmnt/pgfence@0.9.0 --snapshot")
    check("pgfence holdout coverage", Counter((r["model"], r["op_id"]) for r in pairs),
          Counter((m, op) for m in MODELS for op in compact["holdout_ids"]))
    for row in pairs:
        op = row["op_id"]
        baseline = compact["scores"][row["model"]]["migguard_repair"][op]["final"]
        check("Mech-LLM outcome", row["migguard_repair"]["class"], baseline["class"])
        check("Residual membership", row["residual"], not compact["gates"][op]["deterministic_cascade_c4"])
        check("pgfence trigger", row["trigger"], not (row["execution"] and row["catalog"] and not row["rules"]))
        check("pgfence repair requests", row[arm]["requests"], len(row[arm]["turns"]) - 1)

    def tally(label, rows, summary, expected, deterministic=0):
        # Gated passes add one C4 each and consume no repair requests.
        c4 = deterministic + sum(r[arm]["class"] == "C4" for r in rows)
        counts = (c4, deterministic + len(rows), sum(r[arm]["requests"] for r in rows))
        check(f"pgfence {label}", counts, expected)
        check(f"pgfence {label} summary", (summary["classes"]["C4"], summary["n"], summary["requests"]), counts)
        return c4

    active = [r for r in pairs if not compact["gates"][r["op_id"]]["native_d_c4"]]
    residual = [r for r in pairs if r["residual"]]
    c4 = tally("Mode A", pairs, overall["mode_a"][arm], (1191, 1300, 1085))
    tally("Mode B", active, overall["mode_b"][arm], (1260, 1300, 605), len(pairs) - len(active))
    tally("residual", residual, overall["residual"][arm], (64, 75, 67))
    tally("cascade", residual, overall["cascade"][arm], (1289, 1300, 67), len(pairs) - len(residual))
    mech = sum(r["migguard_repair"]["class"] == "C4" for r in pairs)
    delta = 100 * (c4 - mech) / len(pairs)
    mode_a = overall["mode_a"]
    check("Mode A Mech-LLM and pgfence difference (pp)", (mech, round(delta, 2)), (1233, -3.23))
    check("Mode A comparison", (mode_a["migguard_repair"]["classes"]["C4"],
          mode_a["pgfence_vs"]["migguard_repair"]["net_pp"]), (mech, delta))
    for model, passed, calls in zip(MODELS, (257, 209, 260, 234, 231), (135, 383, 148, 171, 248), strict=True):
        rows = [r for r in pairs if r["model"] == model]
        tally(model, rows, data["per_model"][model]["mode_a"][arm], (passed, 260, calls))

    clean = [r for r in pairs if r["t0"] == "C4"]
    flagged = [r[arm] for r in clean if r["trigger"]]
    outcomes = Counter(r["class"] for r in flagged)
    alarms = (len(flagged), len(clean), sum(r["requests"] for r in flagged), len(flagged) - outcomes["C4"])
    check("pgfence false alarms, C4 drafts, extra calls and regressions", alarms, (142, 939, 407, 1))
    check("pgfence false alarm outcomes", outcomes, {"C4": 141, "C3": 1})
    summary = overall["false_alarms"][arm]
    check("pgfence published false alarms",
          tuple(summary[k] for k in ("flagged", "already_c4", "requests", "regressions")), alarms)
    check("pgfence published regressions", summary["outcomes"]["C3"], outcomes["C3"])
    print("PASS Catalog + pgfence --snapshot on 1,300 pairs, gated modes, model totals and false alarms")


def verify_corpora(benchmarks):
    frame = load(benchmarks / "django_frame_verification.json")
    records = frame["candidates"]
    check("Formal frame", (frame["state"], len(records), frame["intersection"]), ("ready", 1005, 813))
    for op, row in records.items():
        check("V1–V6", set(row["gates"]), {f"V{i}" for i in range(1, 7)})
        check(f"Joint eligibility {op}", all(row["gates"].values()), row["status"] == "passed")
    for name, total, passed in (("F0", 785, 597), ("F1", 220, 216), ("all", 1005, 813)):
        subset = [r for r in records.values() if name == "all" or r["frame"] == name]
        check(name, (len(subset), sum(r["status"] == "passed" for r in subset)), (total, passed))
        if name != "all":
            check(name + " summary", (frame[name.lower()+"_denominator"], frame[name.lower()+"_intersection"]),
                  (total, passed))
        for cell in frame[name.lower() + "_health"]:
            kind, *keys = cell["group"]
            fields = [] if kind == "all" else kind.split("-")
            group = [r for r in subset if [r[k] for k in fields] == keys]
            check(str(cell["group"]), (len(group), sum(r["status"] == "passed" for r in group)),
                  (cell["candidates"], cell["intersection"]))
            for gate in (f"V{i}" for i in range(1, 7)):
                check(gate, sum(r["gates"][gate] for r in group), cell[gate])
    census = load(benchmarks / "django_extraction_census.json")
    ops = census["records"]
    check("Unique census IDs", len({r["id"] for r in ops}), 2682)
    check("F0 witness set", {r["id"] for r in ops if r["witnesses"]},
          {k for k, r in records.items() if r["frame"] == "F0"})
    check("Census partitions", (sum(not r["schema_statement_count"] for r in ops),
          sum(bool(r["schema_statement_count"]) and not r["witnesses"] for r in ops),
          sum(bool(set(r["witnesses"]) - {"constant_default"}) for r in ops),
          sum(r["witnesses"] == ["constant_default"] for r in ops)), (678, 1219, 353, 432))
    print("PASS Formal F0 597/785, F1 216/220, joint 813/1,005 and extraction census")
    django = load(benchmarks / "django_320_corpus.json.gz")
    alembic = load(benchmarks / "alembic_38_corpus.json")["operations"]
    refs = load(benchmarks / "alembic_38_rstar.json")
    expected = {op: split for split, n in (("dev", 60), ("holdout", 260))
                for op in load(benchmarks / f"django_{split}_{n}_ids.json")}
    check("Distinct SQL cases", (len(django), len(alembic), len(expected),
          len({r["op_id"] for r in django + alembic})), (320, 38, 320, 358))
    check("Sample identities", {r["op_id"]: r["split"] for r in django}, expected)
    for row in django + alembic:
        op = row["op_id"]
        payload = {k: v for k, v in row.items() if k != "verification_sha256"}
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        check("Corpus SHA-256 " + op, hashlib.sha256(raw).hexdigest(), row["verification_sha256"])
        for key in ("pre_schema_sql", "native_sql", "reference_sql", "migration_path", "repository", "layer"):
            check(f"{key} present for {op}", bool(row[key].strip()), True)
        if op in expected:
            r = records[op]
            check(op, (row["framework"], r["status"], row["layer"], row["repository"], row["evidence_sha256"]),
                  ("django", "passed", r["layer"], r["repository"], r["evidence_sha256"]))
        else:
            check(op, (row["framework"], row["split"], row["reference_sql"]), ("alembic", "alembic", refs[op]))
    check("wger FK sample", Counter(r["split"] for r in django if r["repository"] == "wger"
                                   and r["layer"] == "fk"), {"dev": 3, "holdout": 8})
    print("PASS 320/320 eligible Django IDs and 38 Alembic cases with complete, hashed SQL triples")


def verify_hazards(results, audits):
    hazards = load(results / "r2_e_production_hazards.json")
    check("Historical trials", (hazards["loss_rows"], len(hazards["loss"]), hazards["atomic_rows"],
          len(hazards["atomic"])), (300000, 3, 1000000, 6))
    for row in hazards["loss"]:
        for key, losses in (("D", 0), ("swap", 32)):
            item = row[key]
            check("Confirmed and lost", (item["confirmed"], item["lost"], len(item["ledger"]),
                  sum(not w["preserved"] for w in item["ledger"])), (32, losses, 32, losses))
    for flag, hits, peak in [(True, [16, 24, 29], 125.1), (False, [0, 0, 0], 96.6)]:
        trials = [t for t in hazards["atomic"] if t["atomic"] == flag]
        check("Validation lock samples", sorted(t["validation_lock"]["validation_ax_samples"] for t in trials), hits)
        check("Median peak write", round(median(t["windows"]["ddl"]["requests"]["write"]["max_ns"]
                                                 for t in trials) / 1e6, 1), peak)
    scale = load(results / "r2_c_scale_oltp.json")
    trials = scale["oltp"]["trials"]
    dl = [t for t in trials if t["cohort"] == "Deadlock" and t["control_variant"] == "C4"]
    check("C4 deadlock control", (round(median(t["ddl_wall_ns"] for t in dl) / 1e6, 2),
          round(median(t["windows"]["ddl"]["requests"]["write"]["max_ns"] for t in dl) / 1e6, 2)), (2.93, 2.98))
    peaks = [t["windows"]["ddl"]["locks"]["max_waiting_connections"] for t in trials
             if t["cohort"] == "Convoy" and t["control_variant"] == "C4"]
    check("Peak C4 convoy", (len(peaks), max(peaks)), (12, 17))
    check("Invalid final indexes", sum(t["invalid_final_trials"] for t in scale["factorials"]
          if t["layer"] == "uui" and t["control_variant"] == "C4"), 0)
    missing = Counter()
    for row in scale["scale"]["results"]:
        err = row.get("setup_error") or next((v["error"] for v in row["by_rows"].values() if v["error"]), None)
        if isinstance(err, dict):
            err = err["source"] + "_" + err["sqlstate"]
        missing[err] += 1
    check("Scale exclusions", missing, {None: 175, "ambiguous_native_target": 1, "cyclic_foreign_keys": 9,
          "23505": 6, "fixture_values_rejected_23505_23505": 6, "fixture_values_rejected_22003_22003": 3,
          "postgres_23505": 3})
    compact = load(results / RESULT_FILES[0])
    signed = load(audits / "green_3family_author_signoff.json")["items"]
    for scope, file, n in [("main", "150", 4), ("catsq", "50_catsq", 2)]:
        key = load(audits / f"green_blind_audit_{file}_key.json")["items"]
        misses = [key[x["item_id"]] for x in signed.values()
                  if x["scope"] == scope and x["final_verdict"] == "divergent_failure_domain"]
        check("Audit misses", len(misses), n)
        for r in misses:
            check("Guard overlap", compact["scores"][r["model"]][r["arm"]][r["op_id"]]["guard_flags"], [])
    print("PASS Historical write loss, atomicity, convoy, deadlock, cleanup, 28 scale exclusions and audit joins")


def verify_online_hardening(results):
    replay = load(results / "posthoc_online_hardening.json")
    online = replay["check1"]
    for framework, n, counts in (
        ("Django", 260, {"zdm": 257, "ast_update": 259}),
        ("Alembic", 38, {"zdm": 33, "zdm_wrapped": 22, "ast_update": 38}),
    ):
        rows = [r for r in online["operations"] if r["framework"] == framework]
        check(f"{framework} distinct online operations", len({r["op_id"] for r in rows}), n)
        for method, passed in counts.items():
            label = f"Online {framework} {method}"
            check(label, (sum(r[method]["passed"] for r in rows), len(rows)), (passed, n))
            summary = online["summary"][framework][method]
            check(f"{label} summary", (summary["passed"], summary["n"]), (passed, n))

    groups = defaultdict(list)
    for case in replay["check2"]["cases"]:
        groups[case["group"]].append(case)
    for group, hits, n in (("Mech-LLM", 3, 4), ("Catalog + Squawk", 2, 2)):
        resets = [r for r in groups[group] if r["before"]["passed"] and not r["after"]["passed"]
                  and r["after"]["advanced_sequences"] and r["after"].get("sequence_diff")]
        check(f"{group} sequence resets", (len(resets), len(groups[group])), (hits, n))
    witnesses = [r["numeric_witness"] for r in groups["Mech-LLM"] if r["id"] == "G009"]
    check("G009 separate numeric probe", [(w["passed"], w["sqlstate"]) for w in witnesses],
          [(False, "22001")])

    strict = "additional_no_copy_credit"
    swaps = groups["swap"]
    check("Swaps rejected only after removing native changed-row credit",
          (sum(r["after"]["passed"] and not r[strict]["passed"] and "E2" in r[strict]["excess"]
               for r in swaps), len(swaps)), (3, 3))
    limits = [r["after"] for r in groups["limit"]]
    check("LIMIT 10000 single-batch AST guard",
          (sum(not r["passed"] and r.get("guard") == "reject_single_batch"
               and any(limit == 10000 for _, limit in r["limited_updates"]) for r in limits),
           len(limits)), (3, 3))
    controls = groups["control"]
    check("Audited equivalent C4 controls",
          sum(r["archived"] == "C4" and r["audit"] == "equivalent" for r in controls), 20)
    for stage in ("after", strict):
        check(f"Control false rejections ({stage})",
              (sum(not r[stage]["passed"] for r in controls), len(controls)), (0, 20))
    print("PASS Post-hoc online ZDM and AST-Rules, sequence and numeric probes, swaps, LIMIT guard and controls")


def verify_advisory(rows):
    """Replay a turn-zero stop rule using only information available to the checker."""
    totals = defaultdict(Counter)
    for row in rows:
        suite, arm = row["framework"], row["arm"]
        if arm not in ("catalog_squawk", "migguard_repair"):
            continue
        counts = totals[suite, arm]
        final = row["verdict"]
        counts["cells"] += 1
        if row["terminal_error"]:  # No saved turns or scored requests.
            check("Terminal verdict", final["class"], "C_ERROR")
            continue
        counts["calls"] += final["requests"]
        counts["passes"] += final["class"] == "C4"
        if arm != "catalog_squawk" or not row["turns"]:
            continue
        first = row["turns"][0]
        check("Initial turn", first["turn"], 0)
        decision = first["decision"]
        alerts = re.findall(r"^(?:warning|error)\[([^]]+)\]", decision["feedback"] or "", re.M)
        initial = row["best_by_budget"][0]
        if initial["class"] == "C4" and "changing-column-type" in alerts:
            counts["warned"] += 1
            counts["warned_calls"] += final["requests"]

        # loop.py ranks execution first and appends (semantic pass, -diffs, -alerts).
        # The offline class is for scoring only. Multiple warnings still trigger repair.
        rank = decision["rank"]
        if (rank[0] and rank[-3:] == [1, 0, -1] and decision["ax_warning"]
                and alerts == ["changing-column-type"]):
            counts["stops"] += 1
            counts["saved"] += final["requests"] - initial["requests"]
            counts["gain"] += (initial["class"] == "C4") - (final["class"] == "C4")

    cat, mech = (totals["django", arm] for arm in ("catalog_squawk", "migguard_repair"))
    check("Initially C4 with type warning", (cat["warned"], cat["warned_calls"]), (217, 640))
    check("Mode A Django cells and single-alert stops", (cat["cells"], mech["cells"], cat["stops"]),
          (1300, 1300, 213))
    calls = cat["calls"] - cat["saved"]
    passes = cat["passes"] + cat["gain"]
    gap = 100 * (mech["passes"] - passes) / cat["cells"]
    check("Django advisory calls", (cat["calls"], calls, mech["calls"]), (1232, 604, 587))
    check("Django advisory C4", (cat["passes"], passes, mech["passes"], round(gap, 2)),
          (1198, 1202, 1233, 2.38))
    transfer = totals["alembic", "catalog_squawk"]
    check("Alembic advisory calls", (transfer["calls"] - transfer["saved"],
                                      totals["alembic", "migguard_repair"]["calls"]), (17, 17))
    print("PASS Mode A changing-column-type advisory: 217 initial Django C4 drafts (640 calls), "
          f"1,232 -> {calls} vs 587 calls, {passes:,} vs 1,233 C4 (Mech-LLM +{gap:.2f} pp), "
          "Alembic 17 vs 17 calls")


def verify_release_asset(results, archive):
    receipt = load(results / "green_trajectories_9980_sha256.json")
    check("Release cells", (receipt["n"], receipt["by_framework"], receipt["turns"], receipt["terminal_errors"]),
          (9980, {"django": 8840, "alembic": 1140}, 13381, 2))
    check("Archive arms", set(receipt["by_arm"]), set(ARMS))
    check("Archive digest format", bool(re.fullmatch("[0-9a-f]{64}", receipt["sha256"])), True)
    if archive is None:
        print("PASS 9,980-cell release receipt (supply --trajectories PATH to verify external bytes)")
        return
    import tarfile
    check("Release asset digest", hashlib.sha256(archive.read_bytes()).hexdigest(), receipt["sha256"])
    with tarfile.open(archive) as tar:
        check("Member list", tar.getnames(), ["trajectories.jsonl"])
        data = tar.extractfile("trajectories.jsonl").read()
    check("JSONL digest", hashlib.sha256(data).hexdigest(), receipt["jsonl_sha256"])
    scores = {"django": load(results / RESULT_FILES[0])["scores"], "alembic": load(results / RESULT_FILES[2])["per_op"]}
    cells, turns, errors = set(), 0, 0
    rows = [json.loads(line) for line in data.splitlines()]
    for row in rows:
        suite, model, arm, op = key = tuple(row[k] for k in ("framework", "model", "arm", "op_id"))
        cells.add(key)
        score = scores[suite][model][arm][op]
        check("Stored verdict", (row["verdict"], row["best_by_budget"]), (score["final"], score["by_k"]))
        check("Terminal status", bool(row["terminal_error"]), not row["turns"])
        errors += int(row["terminal_error"])
        turns += len(row["turns"])
        for turn in row["turns"]:
            check("Saved candidate", isinstance(turn["candidate_sql"], str), True)
    check("Unique cells, turns, errors", (len(cells), turns, errors), (9980, 13381, 2))
    print("PASS External trajectory archive and 9,980 verdicts matched to registered scores")
    verify_advisory(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trajectories", type=Path, help="optional downloaded release tar.gz")
    parser.add_argument("--checkers-manifest", type=Path, metavar="PATH",
                        help="verify the Figure 4 archive and rebuild the checker matrices")
    parser.add_argument("--oltp-streams", type=Path, metavar="PATH",
                        help="verify the raw OLTP archive and each stream against the inventory")
    args = parser.parse_args()
    verify_citation()
    results_dir, design_dir = HERE / "results", HERE / "benchmarks"
    audits = HERE / "eval_harness" / "audits"
    data_paths = [p for directory in (results_dir, design_dir, audits)
                  for p in directory.iterdir() if p.suffix in (".json", ".jsonl", ".gz")]
    check("Release data inventory", {p.relative_to(HERE).as_posix() for p in data_paths}, set(RELEASE_DIGESTS))
    for path in data_paths:
        name = path.relative_to(HERE).as_posix()
        check(f"Release LF digest of {name}", lf_sha256(path), RELEASE_DIGESTS[name])
        if path.suffix == ".json":
            formal_arm_names(load(path), name)
        text = gzip.decompress(path.read_bytes()).decode() if path.suffix == ".gz" else path.read_text(encoding="utf-8")
        if name == "results/pgfence_snapshot_repair_1300.json":
            # The frozen census note describes a historical draft label in prose.
            text = re.sub(r"(?<=uses its identical )Arm[1]/Mech(?= draft for screening)", "shared", text, count=1)
        if LEGACY_ARM.search(text):
            raise ValueError(f"Obsolete arm identifier in {name}")
    print(f"PASS {len(data_paths)} frozen or projected data files with LF text or binary SHA-256 and formal arm IDs")
    verify_baselines(results_dir, design_dir)
    verify_corpora(design_dir)
    verify_hazards(results_dir, audits)
    verify_online_hardening(results_dir)
    verify_release_asset(results_dir, args.trajectories)
    verify_manifest(args.checkers_manifest)
    if args.checkers_manifest:
        print("PASS 1,405-script Figure 4 checker manifest and matrices "
              "(776 canonical, 629 stress, 6 C1, silent C2 denominator 92 = 6 + 86)")
    else:
        print("PASS 1,405-script Figure 4 checker manifest receipt "
              "(supply --checkers-manifest PATH to verify external bytes)")
    results = {name: load(results_dir / name) for name in RESULT_FILES}
    for path in [HERE / "README.md", *(HERE / "docs").rglob("*.md"), Path(__file__),
                 *(HERE / "src").rglob("*.py"), *(HERE / "eval_harness").rglob("*.py")]:
        if LEGACY_ARM.search(path.read_text(encoding="utf-8")):
            raise ValueError(f"Obsolete arm identifier in {path.name}")
    for path in HERE.rglob("*.py"):
        if ".git" not in path.parts:
            compile(path.read_bytes(), str(path), "exec")
    loop = (HERE / "src/repair/loop.py").read_text(encoding="utf-8")
    check("Repair policy IDs", all(f'"{arm}"' in loop for arm in ARMS), True)
    check("Repair naming", bool(re.search(r"o[u]rs\b|f[2]_repair_loop|arm[01]", loop, re.I)), False)
    observer = (HERE / "src/observers/stock_pg_observer_v2.py").read_text(encoding="utf-8")
    frozen = observer.replace("src/observers/stock_pg_observer.py",
                              "exp/F2-paper-eval/p0-2-checkers/stock_pg_observer.py", 1)
    check("Frozen observer with original docstring", hashlib.sha256(frozen.encode()).hexdigest(),
          "9c365e832aca999c0c80aaf2a04c22b0ceebe0d91f31d8b4fb7a5a152923f34b")
    print("PASS Python syntax, observer provenance and source arm naming, including the repair loop")
    compact_sha = lf_sha256(results_dir / RESULT_FILES[0])
    verify_generators(results)
    supplement = load(results_dir / "ast_prescreen_and_stage1_oltp.json")
    verify_prescreen(supplement["experiment_A"])
    verify_stage1_oltp(supplement["experiment_B"])
    verify_pgfence(load(results_dir / "pgfence_snapshot_repair_1300.json"), results[RESULT_FILES[0]])
    receipt = results["green_provenance_and_parity.json"]
    vertex = receipt["providers"][MODELS[0]]
    check("Unavailable Vertex metadata", [vertex[k] for k in (
        "response_model", "system_fingerprint", "response_id", "provider_request_id", "date_window_utc")], [None] * 5)
    check("Spend in separate currency units", receipt["spend_micro_by_currency"], {"USD": 19331176, "CNY": 8908678})
    verify_audit(audits, compact_sha)
    verify_oltp(design_dir, results_dir, compact_sha)
    if args.oltp_streams:
        verify_oltp_streams(args.oltp_streams, load(results_dir / "green_oltp_raw_inventory_sha256.json"))
    print("PASS Green release checks")


if __name__ == "__main__":
    main()
