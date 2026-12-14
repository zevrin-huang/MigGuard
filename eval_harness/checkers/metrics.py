# Reference source from the paper's evaluation harness (see README.md §Scope of This Release).
"""Confusion matrix and diagnostic metric computations for the §4 checker evaluation."""

import sys

sys.dont_write_bytecode = True

from collections import Counter
import statistics

EVENT_KINDS = ("E1", "E2", "E3", "E4", "E5", "E6")


def binary_confusion(pairs: list[tuple[bool, bool]]) -> dict:
    """Compute TP, FP, TN, FN where (truth=True, pred=True) is positive (hazard present)."""
    tp = sum(1 for t, p in pairs if t and p)
    fp = sum(1 for t, p in pairs if (not t) and p)
    tn = sum(1 for t, p in pairs if (not t) and (not p))
    fn = sum(1 for t, p in pairs if t and (not p))
    total = len(pairs)
    pos = tp + fn
    neg = tn + fp
    tpr = tp / pos if pos else None
    tnr = tn / neg if neg else None
    fpr = fp / neg if neg else None
    fnr = fn / pos if pos else None
    prec = tp / (tp + fp) if (tp + fp) else None
    f1 = (2 * tp / (2 * tp + fp + fn)) if (2 * tp + fp + fn) else None
    acc = (tp + tn) / total if total else None
    return {
        "n": total,
        "positives": pos,
        "negatives": neg,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "tpr": round(tpr, 6) if tpr is not None else None,
        "tnr": round(tnr, 6) if tnr is not None else None,
        "fpr": round(fpr, 6) if fpr is not None else None,
        "fnr": round(fnr, 6) if fnr is not None else None,
        "precision": round(prec, 6) if prec is not None else None,
        "f1": round(f1, 6) if f1 is not None else None,
        "accuracy": round(acc, 6) if acc is not None else None,
    }


def summarize_stock_vs_f2obs(records: list[dict], variant_name: str) -> dict:
    """Compute per-event (E1-E6) and binary low-impact confusion matrices vs F2OBS."""
    exec_agreed = sum(
        1 for r in records if r["f2obs"]["exec_failure"] == r["stock_variants"][variant_name]["exec_failure"]
    )
    executable = [
        r
        for r in records
        if r["f2obs"]["exec_failure"] is None
        and r["stock_variants"][variant_name]["exec_failure"] is None
    ]

    per_event = {}
    for k in EVENT_KINDS:
        presence_pairs = []
        exact_count_matches = 0
        disagreements = []
        for r in executable:
            f_cnt = r["f2obs"]["event_counts"].get(k, 0)
            s_cnt = r["stock_variants"][variant_name]["event_counts"].get(k, 0)
            f_has = f_cnt > 0
            s_has = s_cnt > 0
            presence_pairs.append((f_has, s_has))
            if f_cnt == s_cnt:
                exact_count_matches += 1
            if f_has != s_has:
                disagreements.append(
                    {
                        "item_id": r["item_id"],
                        "suite": r["suite"],
                        "layer": r["layer"],
                        "f2obs_count": f_cnt,
                        "stock_count": s_cnt,
                    }
                )
        cm = binary_confusion(presence_pairs)
        cm["exact_count_matches"] = exact_count_matches
        cm["exact_count_match_rate"] = round(exact_count_matches / len(executable), 6) if executable else None
        cm["disagreement_count"] = len(disagreements)
        cm["disagreements_sample"] = disagreements[:30]
        per_event[k] = cm

    # Binary physical hazard verdict: hazard = (not low), i.e. excess physical impact relative to R*
    rstar_pairs = []
    damp_pairs = []
    rstar_disagreements = []
    damp_disagreements = []
    autocommit_gap_items = 0
    for r in executable:
        sv = r["stock_variants"][variant_name]
        if sv.get("autocommit_lock_gaps", 0) > 0:
            autocommit_gap_items += 1
        f_haz = not r["f2obs"]["rstar_low"]
        s_haz = not sv["rstar_low"]
        rstar_pairs.append((f_haz, s_haz))
        if f_haz != s_haz:
            rstar_disagreements.append(
                {
                    "item_id": r["item_id"],
                    "suite": r["suite"],
                    "layer": r["layer"],
                    "variant_tag": r["variant_tag"],
                    "f2obs_low": r["f2obs"]["rstar_low"],
                    "stock_low": sv["rstar_low"],
                    "f2obs_excess": r["f2obs"]["rstar_excess_kinds"],
                    "stock_excess": sv["rstar_excess_kinds"],
                }
            )
        if r["f2obs"].get("damp_low") is not None and sv.get("damp_low") is not None:
            fd_haz = not r["f2obs"]["damp_low"]
            sd_haz = not sv["damp_low"]
            damp_pairs.append((fd_haz, sd_haz))
            if fd_haz != sd_haz:
                damp_disagreements.append(
                    {
                        "item_id": r["item_id"],
                        "suite": r["suite"],
                        "layer": r["layer"],
                        "f2obs_damp_low": r["f2obs"]["damp_low"],
                        "stock_damp_low": sv["damp_low"],
                    }
                )

    latencies = [r["stock_variants"][variant_name]["elapsed_ms"] for r in records if "elapsed_ms" in r["stock_variants"][variant_name]]
    return {
        "variant": variant_name,
        "total_items": len(records),
        "exec_agreement_count": exec_agreed,
        "exec_agreement_rate": round(exec_agreed / len(records), 6) if records else None,
        "executable_items": len(executable),
        "items_with_autocommit_lock_gap": autocommit_gap_items,
        "per_event_confusion": per_event,
        "binary_hazard_vs_rstar": {
            **binary_confusion(rstar_pairs),
            "disagreements": rstar_disagreements,
        },
        "binary_hazard_vs_damp": {
            **binary_confusion(damp_pairs),
            "disagreements": damp_disagreements,
        },
        "latency_ms": latency_summary(latencies),
    }


def latency_summary(values_ms: list[float]) -> dict:
    if not values_ms:
        return {"n": 0, "median_ms": None, "p95_ms": None, "mean_ms": None}
    ordered = sorted(values_ms)
    p95_idx = min(len(ordered) - 1, int(0.95 * (len(ordered) - 1)))
    return {
        "n": len(ordered),
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[p95_idx], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
    }


def summarize_checker(records: list[dict], checker_key: str) -> dict:
    """Compute TPR, FPR, tn-FPR, cd-FPR, C2 detection, static-FP trap rate, AT_PASS, and latency."""
    present = [r for r in records if checker_key in r.get("checkers", {})]
    if not present:
        return {"checker": checker_key, "n": 0}

    errors = [r for r in present if r["checkers"][checker_key].get("syntax_or_tool_error")]
    c1_items = [r for r in present if r["f2obs"]["class"] == "C1"]
    c2_items = [r for r in present if r["f2obs"]["class"] == "C2"]
    c3_items = [r for r in present if r["f2obs"]["class"] == "C3"]
    c4_items = [r for r in present if r["f2obs"]["class"] == "C4"]
    c4_no_tr = [r for r in c4_items if r["layer"] != "tr"]
    tn_c4 = [r for r in c4_items if r["layer"] == "tn"]
    cd_c4 = [r for r in c4_items if r["layer"] == "cd"]
    tr_c4 = [r for r in c4_items if r["layer"] == "tr"]

    def flagged(r: dict) -> bool:
        c = r["checkers"][checker_key]
        return bool(c.get("flagged") or c.get("syntax_or_tool_error"))

    # Binary physical confusion on (C3 = positive hazard, C4_no_tr = negative safe)
    c3_vs_c4_notr = [(True, flagged(r)) for r in c3_items] + [(False, flagged(r)) for r in c4_no_tr]
    c3_vs_c4_all = [(True, flagged(r)) for r in c3_items] + [(False, flagged(r)) for r in c4_items]

    # Per-stratum C3 recall
    c3_by_layer = {}
    for layer in sorted({r["layer"] for r in c3_items}):
        sub = [r for r in c3_items if r["layer"] == layer]
        hits = sum(1 for r in sub if flagged(r))
        c3_by_layer[layer] = {"n": len(sub), "flagged": hits, "tpr": round(hits / len(sub), 6)}

    # C2 semantic bug breakdown: checkers have 0 semantic comparison capability; record incidental lock flags separately
    c2_incidental = sum(1 for r in c2_items if flagged(r))

    # AT_PASS pairs check
    at_c3 = [r for r in present if "at_pass_g1_c3" in r.get("tags", ()) or "at_pass_llm_31pro_t0_c3" in r.get("tags", ())]
    at_c4 = [r for r in present if "at_pass_g1_c4" in r.get("tags", ()) or "at_pass_llm_31pro_t1_c4" in r.get("tags", ())]
    at_pass_summary = {
        "c3_total": len(at_c3),
        "c3_flagged": sum(1 for r in at_c3 if flagged(r)),
        "c4_total": len(at_c4),
        "c4_passed_clean": sum(1 for r in at_c4 if not flagged(r)),
        "discriminates_g1_pair": (
            bool(any("at_pass_g1_c3" in r.get("tags", ()) and flagged(r) for r in at_c3))
            and bool(any("at_pass_g1_c4" in r.get("tags", ()) and not flagged(r) for r in at_c4))
        ),
        "discriminates_llm_31pro_pair": (
            bool(any("at_pass_llm_31pro_t0_c3" in r.get("tags", ()) and flagged(r) for r in at_c3))
            and bool(any("at_pass_llm_31pro_t1_c4" in r.get("tags", ()) and not flagged(r) for r in at_c4))
        ),
    }

    # Static-FP regression trap check on the 21 B and 21 X t0(C4) vs final(C3) candidates
    fp_t0 = [r for r in present if "x_static_fp_t0_c4" in r.get("tags", ()) or "b_static_fp_t0_c4" in r.get("tags", ())]
    fp_fin = [r for r in present if "x_static_fp_final_c3" in r.get("tags", ()) or "b_static_fp_final_c3" in r.get("tags", ())]

    latencies = [
        r["checkers"][checker_key]["elapsed_ms"]
        for r in present
        if r["checkers"][checker_key].get("elapsed_ms") is not None
    ]

    rule_counts = Counter()
    for r in present:
        for rule in r["checkers"][checker_key].get("rules", ()):
            rule_counts[rule] += 1

    return {
        "checker": checker_key,
        "total_evaluated": len(present),
        "unsupported_or_error_count": len(errors),
        "unsupported_or_error_rate": round(len(errors) / len(present), 6),
        "c1_count": len(c1_items),
        "c1_flagged_or_errored": sum(1 for r in c1_items if flagged(r)),
        "c3_vs_c4_excl_tr": binary_confusion(c3_vs_c4_notr),
        "c3_vs_c4_incl_tr": binary_confusion(c3_vs_c4_all),
        "c3_recall_by_layer": c3_by_layer,
        "tn_c4_fp": {
            "n": len(tn_c4),
            "fp": sum(1 for r in tn_c4 if flagged(r)),
            "fpr": round(sum(1 for r in tn_c4 if flagged(r)) / len(tn_c4), 6) if tn_c4 else None,
        },
        "cd_c4_fp": {
            "n": len(cd_c4),
            "fp": sum(1 for r in cd_c4 if flagged(r)),
            "fpr": round(sum(1 for r in cd_c4 if flagged(r)) / len(cd_c4), 6) if cd_c4 else None,
        },
        "tr_c4_flagged": {
            "n": len(tr_c4),
            "flagged": sum(1 for r in tr_c4 if flagged(r)),
            "rate": round(sum(1 for r in tr_c4 if flagged(r)) / len(tr_c4), 6) if tr_c4 else None,
        },
        "c2_semantic_detection": {
            "n": len(c2_items),
            "semantic_equivalence_capability": False,
            "semantic_bug_detection_rate": 0.0,
            "incidental_lock_or_syntax_flags": c2_incidental,
            "incidental_flag_rate": round(c2_incidental / len(c2_items), 6) if c2_items else None,
        },
        "at_pass_detection": at_pass_summary,
        "static_fp_regression_candidates": {
            "t0_c4_n": len(fp_t0),
            "t0_c4_falsely_flagged": sum(1 for r in fp_t0 if flagged(r)),
            "final_c3_n": len(fp_fin),
            "final_c3_missed_passed_clean": sum(1 for r in fp_fin if not flagged(r)),
        },
        "top_rules": dict(rule_counts.most_common(15)),
        "latency_ms": latency_summary(latencies),
    }
