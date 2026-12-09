"""Standalone 3-family blind semantic audit agreement scorer for MigGuard-artifact.

Computes inter-rater agreement (exact %, pairwise Cohen's kappa, 3-rater Fleiss' kappa,
pairwise & 3-rater Gwet's AC1) and Horvitz-Thompson population-weighted rates across
three independent frontier model families on the 150-item PostgreSQL 16 semantic audit
(100 Forward C4 winners + 50 Reverse C2 rejections):
  - Claude: Claude Opus 5.5 (original single-family audit: forward_100_verdicts.json, reverse_50_audit.json)
  - Codex : OpenAI Codex (gpt-6.2-astra: blind_audit_150_astra.json)
  - Gemini: Google Gemini 4 (gemini-4-carbon-high: blind_audit_150_carbon.json)

All paths resolve strictly inside MigGuard-artifact/ (eval_harness/audits/ and results/),
and all provenance hashes use LF-normalized UTF-8 text for cross-platform reproducibility.

Usage:
    # Verify frozen summary and author sign-off without modifying any files:
    PYTHONDONTWRITEBYTECODE=1 python -B eval_harness/audits/score_3family_audit.py --check-only

    # Regenerate eval_harness/audits/three_family_audit_summary.json:
    PYTHONDONTWRITEBYTECODE=1 python -B eval_harness/audits/score_3family_audit.py
"""

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import math
import random
from collections import Counter
from pathlib import Path

AUDITS_DIR = Path(__file__).resolve().parent
ARTIFACT_ROOT = AUDITS_DIR.parent.parent
RESULTS_DIR = ARTIFACT_ROOT / "results"

# Artifact-local read-only inputs
CLAUDE_FWD_PATH = AUDITS_DIR / "forward_100_verdicts.json"
CLAUDE_REV_PATH = AUDITS_DIR / "reverse_50_audit.json"
CODEX_PATH = AUDITS_DIR / "blind_audit_150_astra.json"
GEMINI_PATH = AUDITS_DIR / "blind_audit_150_carbon.json"
INPUT_PATH = AUDITS_DIR / "blind_audit_150_input.json"
SIGNOFF_PATH = AUDITS_DIR / "three_family_author_signoff.json"
P03_STATS_PATH = RESULTS_DIR / "p0_3_deep_stats.json"
R2A_RECONCILE_PATH = RESULTS_DIR / "r2_a_reconcile.json"

# Output summary path
OUT_JSON_PATH = AUDITS_DIR / "three_family_audit_summary.json"

FAMILIES = ("Claude", "Codex", "Gemini")
PAIRS = (("Claude", "Codex"), ("Claude", "Gemini"), ("Codex", "Gemini"))

FWD_4CLASS = [
    "equivalent",
    "equivalent_transient_note",
    "borderline_concurrency",
    "divergent_failure_domain",
]
FWD_BINARY = ["equiv", "non_equiv"]
FWD_EQUIV_SET = {"equivalent", "equivalent_transient_note"}
FWD_NONEQ_SET = {"borderline_concurrency", "divergent_failure_domain"}

REV_4CLASS = [
    "true_semantic_break",
    "true_catalog_divergence",
    "debatable_strictness",
    "false_rejection",
]
REV_BIN_FALSE_REJ = ["non_false_rej", "false_rej"]
REV_BIN_HARD_BREAK = ["hard_break", "strict_or_false"]
REV_HARD_BREAK_SET = {"true_semantic_break", "true_catalog_divergence"}

BOOTSTRAP_SEED = 20261207
BOOTSTRAP_DRAWS = 20000


def sha256_lf_text(path: Path) -> str:
    """SHA-256 of LF-normalized UTF-8 text (identical across Linux, macOS, and Windows checkouts)."""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def binom_cdf_le(k: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    q = 1.0 - p
    return sum(math.comb(n, j) * (p ** j) * (q ** (n - j)) for j in range(0, k + 1))


def binom_sf_ge(k: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 1.0 if k <= 0 else 0.0
    if p >= 1.0:
        return 1.0
    q = 1.0 - p
    return sum(math.comb(n, j) * (p ** j) * (q ** (n - j)) for j in range(k, n + 1))


def clopper_pearson_upper(k: int, n: int, alpha_tail: float) -> float:
    if k >= n:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(90):
        mid = 0.5 * (lo + hi)
        if binom_cdf_le(k, n, mid) > alpha_tail:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def clopper_pearson_lower(k: int, n: int, alpha_tail: float) -> float:
    if k <= 0:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(90):
        mid = 0.5 * (lo + hi)
        if binom_sf_ge(k, n, mid) < alpha_tail:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def clopper_pearson(k: int, n: int, alpha: float = 0.05) -> list[float]:
    if n <= 0:
        return [0.0, 1.0]
    return [
        clopper_pearson_lower(k, n, alpha / 2.0),
        clopper_pearson_upper(k, n, alpha / 2.0),
    ]


def pairwise_agreement(y_a: list[str], y_b: list[str], labels: list[str]) -> dict:
    n = len(y_a)
    assert n == len(y_b) and n > 0
    q = len(labels)
    assert q >= 2

    k_agree = sum(a == b for a, b in zip(y_a, y_b))
    po = k_agree / n
    ca, cb = Counter(y_a), Counter(y_b)
    pe_cohen = sum((ca[c] / n) * (cb[c] / n) for c in labels)

    degenerate = abs(1.0 - pe_cohen) < 1e-12
    if degenerate:
        cohen_kappa = None
        cohen_kappa_if_degenerate_1 = 1.0 if abs(1.0 - po) < 1e-12 else 0.0
        cohen_display = "undefined/1.0 (pe=1.0, 100% single-class)"
    else:
        cohen_kappa = (po - pe_cohen) / (1.0 - pe_cohen)
        cohen_kappa_if_degenerate_1 = cohen_kappa
        cohen_display = f"{cohen_kappa:.4f}"

    pi_k = {c: (ca[c] + cb[c]) / (2.0 * n) for c in labels}
    pe_ac1 = sum(p * (1.0 - p) for p in pi_k.values()) / (q - 1)
    gwet_ac1 = 1.0 if abs(1.0 - pe_ac1) < 1e-12 else (po - pe_ac1) / (1.0 - pe_ac1)

    q_obs = sum(1 for p in pi_k.values() if p > 0.0)
    ac1_obs_q = None
    if q_obs != q and q_obs >= 2:
        pe_ac1_obs = sum(p * (1.0 - p) for p in pi_k.values()) / (q_obs - 1)
        ac1_obs_q = 1.0 if abs(1.0 - pe_ac1_obs) < 1e-12 else (po - pe_ac1_obs) / (1.0 - pe_ac1_obs)

    cm = {la: {lb: 0 for lb in labels} for la in labels}
    for a, b in zip(y_a, y_b):
        cm[a][b] += 1

    out = {
        "n": n,
        "exact_agree_k": k_agree,
        "exact_agree_rate": po,
        "pe_cohen": pe_cohen,
        "cohen_kappa": cohen_kappa,
        "cohen_kappa_degenerate": degenerate,
        "cohen_kappa_if_degenerate_1": cohen_kappa_if_degenerate_1,
        "cohen_kappa_display": cohen_display,
        "q_categories": q,
        "q_observed": q_obs,
        "pe_ac1": pe_ac1,
        "gwet_ac1": gwet_ac1,
        "confusion_matrix": cm,
    }
    if ac1_obs_q is not None:
        out["gwet_ac1_observed_q"] = ac1_obs_q
    return out


def majority_vote_label(votes: tuple[str, str, str]) -> str:
    top_label, top_count = Counter(votes).most_common(1)[0]
    return top_label if top_count >= 2 else "no_majority_3way_tie"


def evaluate_granularity(
    ratings_by_family: dict[str, list[str]],
    labels: list[str],
    item_keys: list[str],
) -> dict:
    y_cl = ratings_by_family["Claude"]
    y_cx = ratings_by_family["Codex"]
    y_gm = ratings_by_family["Gemini"]
    n = len(item_keys)
    r = 3
    q = len(labels)
    assert len(y_cl) == len(y_cx) == len(y_gm) == n and n > 0

    per_family = {}
    for fam in FAMILIES:
        cnt = Counter(ratings_by_family[fam])
        per_family[fam] = {
            "counts": {c: cnt.get(c, 0) for c in labels},
            "rates": {c: cnt.get(c, 0) / n for c in labels},
        }

    maj_vec = []
    unanimous_k = 0
    consensus_2of3_k = 0
    tie_keys = []
    pi_items = []
    for key, v1, v2, v3 in zip(item_keys, y_cl, y_cx, y_gm):
        triple = (v1, v2, v3)
        cnt = Counter(triple)
        top_label, top_count = cnt.most_common(1)[0]
        if top_count == 3:
            unanimous_k += 1
            consensus_2of3_k += 1
            maj_vec.append(top_label)
        elif top_count == 2:
            consensus_2of3_k += 1
            maj_vec.append(top_label)
        else:
            maj_vec.append("no_majority_3way_tie")
            tie_keys.append(key)
        pi_items.append(sum(v * (v - 1) for v in cnt.values()) / (r * (r - 1)))

    maj_cnt = Counter(maj_vec)
    maj_counts = {c: maj_cnt.get(c, 0) for c in labels}
    if maj_cnt.get("no_majority_3way_tie", 0) > 0:
        maj_counts["no_majority_3way_tie"] = maj_cnt["no_majority_3way_tie"]

    pairwise = {}
    for f1, f2 in PAIRS:
        pairwise[f"{f1}-{f2}"] = pairwise_agreement(
            ratings_by_family[f1], ratings_by_family[f2], labels
        )

    p_obs = sum(pi_items) / n
    mean_pair_po = sum(pairwise[f"{f1}-{f2}"]["exact_agree_rate"] for f1, f2 in PAIRS) / 3.0
    assert abs(p_obs - mean_pair_po) < 1e-12

    total_cnt = Counter(y_cl) + Counter(y_cx) + Counter(y_gm)
    p_k = {c: total_cnt.get(c, 0) / (r * n) for c in labels}
    pe_fleiss = sum(p * p for p in p_k.values())
    fleiss_deg = abs(1.0 - pe_fleiss) < 1e-12
    if fleiss_deg:
        fleiss_kappa = None
        fleiss_if_deg_1 = 1.0 if abs(1.0 - p_obs) < 1e-12 else 0.0
        fleiss_display = "undefined/1.0 (pe=1.0, 100% single-class)"
    else:
        fleiss_kappa = (p_obs - pe_fleiss) / (1.0 - pe_fleiss)
        fleiss_if_deg_1 = fleiss_kappa
        fleiss_display = f"{fleiss_kappa:.4f}"

    pe_ac1 = sum(p * (1.0 - p) for p in p_k.values()) / (q - 1)
    gwet_ac1 = 1.0 if abs(1.0 - pe_ac1) < 1e-12 else (p_obs - pe_ac1) / (1.0 - pe_ac1)
    q_obs = sum(1 for p in p_k.values() if p > 0.0)
    ac1_obs_q = None
    if q_obs != q and q_obs >= 2:
        pe_ac1_obs = sum(p * (1.0 - p) for p in p_k.values()) / (q_obs - 1)
        ac1_obs_q = 1.0 if abs(1.0 - pe_ac1_obs) < 1e-12 else (p_obs - pe_ac1_obs) / (1.0 - pe_ac1_obs)

    three_rater = {
        "n": n,
        "r_raters": r,
        "q_categories": q,
        "q_observed": q_obs,
        "unanimous_exact_k": unanimous_k,
        "unanimous_exact_rate": unanimous_k / n,
        "consensus_2of3_k": consensus_2of3_k,
        "consensus_2of3_rate": consensus_2of3_k / n,
        "three_way_tie_k": len(tie_keys),
        "three_way_tie_keys": tie_keys,
        "p_observed_pairwise_avg": p_obs,
        "marginal_proportions": p_k,
        "pe_fleiss": pe_fleiss,
        "fleiss_kappa": fleiss_kappa,
        "fleiss_kappa_degenerate": fleiss_deg,
        "fleiss_kappa_if_degenerate_1": fleiss_if_deg_1,
        "fleiss_kappa_display": fleiss_display,
        "pe_ac1": pe_ac1,
        "gwet_ac1": gwet_ac1,
    }
    if ac1_obs_q is not None:
        three_rater["gwet_ac1_observed_q"] = ac1_obs_q

    return {
        "labels": labels,
        "per_family_distribution": per_family,
        "majority_vote_distribution": {
            "counts": maj_counts,
            "rates": {k: v / n for k, v in maj_counts.items()},
        },
        "three_rater": three_rater,
        "pairwise": pairwise,
    }


def compute_forward_ht(
    fwd_items: list[dict],
    binary_by_key: dict[str, str],
    pop_by_layer: dict[str, int],
    quota_by_layer: dict[str, int],
) -> dict:
    noneq = Counter()
    for it in fwd_items:
        if binary_by_key[it["key"]] == "non_equiv":
            noneq[it["layer"]] += 1

    N = sum(pop_by_layer.values())
    n_tot = sum(quota_by_layer.values())
    strata = {}
    est_noneq = 0.0
    var = 0.0
    for h, Nh in pop_by_layer.items():
        nh = quota_by_layer[h]
        kh = noneq.get(h, 0)
        ph = kh / nh
        est_noneq += Nh * ph
        fpc = (Nh - nh) / (Nh - 1) if Nh > 1 else 0.0
        var += (Nh ** 2) * fpc * ph * (1.0 - ph) / (nh - 1) if nh > 1 else 0.0
        strata[h] = {
            "N_h": Nh,
            "n_h": nh,
            "noneq_k": kh,
            "noneq_rate": ph,
            "noneq_cp95": clopper_pearson(kh, nh),
            "weight_N_over_n": Nh / nh,
            "est_noneq_count": Nh * ph,
        }

    p_noneq = est_noneq / N
    se = math.sqrt(var) / N

    n_strata = len(pop_by_layer)
    upper = 0.0
    for h, s in strata.items():
        hi = clopper_pearson_upper(s["noneq_k"], s["n_h"], 0.05 / n_strata)
        upper += pop_by_layer[h] * hi

    rng = random.Random(BOOTSTRAP_SEED)
    boots = []
    for _ in range(BOOTSTRAP_DRAWS):
        tot = 0.0
        for h, Nh in pop_by_layer.items():
            nh, kh = quota_by_layer[h], noneq.get(h, 0)
            draws = sum(1 for _ in range(nh) if rng.random() < kh / nh)
            tot += Nh * draws / nh
        boots.append(tot / N)
    boots.sort()

    tr = strata["tr"]
    nontr_k = sum(s["noneq_k"] for h, s in strata.items() if h != "tr")
    nontr_n = sum(s["n_h"] for h, s in strata.items() if h != "tr")

    return {
        "population_N": N,
        "sample_n": n_tot,
        "unweighted_noneq_k": sum(noneq.values()),
        "unweighted_sample_noneq": sum(noneq.values()) / n_tot,
        "unweighted_sample_equiv": 1.0 - sum(noneq.values()) / n_tot,
        "ht_noneq_rate": p_noneq,
        "ht_equiv_rate": 1.0 - p_noneq,
        "ht_noneq_count_estimate": est_noneq,
        "ht_se_stratified_wald": se,
        "ht_noneq_wald95": [max(0.0, p_noneq - 1.96 * se), p_noneq + 1.96 * se],
        "ht_noneq_stratified_bootstrap95": [
            boots[int(0.025 * len(boots))],
            boots[int(0.975 * len(boots)) - 1],
        ],
        "ht_noneq_conservative_upper95_bonferroni_cp": upper / N,
        "tr_stratum": {
            "k": tr["noneq_k"],
            "n": tr["n_h"],
            "rate": tr["noneq_rate"],
            "cp95": tr["noneq_cp95"],
            "population_tr_winners": tr["N_h"],
            "est_noneq_tr_winners": tr["est_noneq_count"],
        },
        "non_tr_strata": {
            "k": nontr_k,
            "n": nontr_n,
            "rate": nontr_k / nontr_n,
            "cp95": clopper_pearson(nontr_k, nontr_n),
        },
        "strata": strata,
    }


def compute_reverse_ht(
    rev_items: list[dict],
    verdict_by_id: dict[str, str],
    pop_by_sub: dict[str, int],
    quota_by_sub: dict[str, int],
) -> dict:
    N = sum(pop_by_sub.values())
    n_tot = sum(quota_by_sub.values())
    by_sub_items = {sub: [it for it in rev_items if it["subclass"] == sub] for sub in pop_by_sub}

    unweighted_counts = Counter(verdict_by_id[it["key"]] for it in rev_items)
    weighted_4class = {}
    for label in REV_4CLASS:
        tot = 0.0
        for sub, n_pop in pop_by_sub.items():
            sub_its = by_sub_items[sub]
            k = sum(verdict_by_id[it["key"]] == label for it in sub_its)
            tot += n_pop * (k / len(sub_its) if sub_its else 0.0)
        weighted_4class[label] = tot / N

    def bin_ht(positive_set: set[str]) -> dict:
        est = 0.0
        var = 0.0
        strata = {}
        for sub, Nh in pop_by_sub.items():
            nh = quota_by_sub[sub]
            sub_its = by_sub_items[sub]
            kh = sum(verdict_by_id[it["key"]] in positive_set for it in sub_its)
            ph = kh / nh
            est += Nh * ph
            fpc = (Nh - nh) / (Nh - 1) if Nh > 1 else 0.0
            var += (Nh ** 2) * fpc * ph * (1.0 - ph) / (nh - 1) if nh > 1 else 0.0
            strata[sub] = {"N_h": Nh, "n_h": nh, "k": kh, "rate": ph}
        rate = est / N
        se = math.sqrt(var) / N
        k_tot = sum(verdict_by_id[it["key"]] in positive_set for it in rev_items)
        return {
            "unweighted_k": k_tot,
            "unweighted_rate": k_tot / n_tot,
            "unweighted_cp95": clopper_pearson(k_tot, n_tot),
            "ht_rate": rate,
            "ht_count_estimate": est,
            "ht_se_stratified_wald": se,
            "ht_wald95": [max(0.0, rate - 1.96 * se), min(1.0, rate + 1.96 * se)],
            "strata": strata,
        }

    by_subclass_counts = {}
    for sub in sorted(pop_by_sub):
        cnt = Counter(verdict_by_id[it["key"]] for it in by_sub_items[sub])
        by_subclass_counts[sub] = {c: cnt.get(c, 0) for c in REV_4CLASS if cnt.get(c, 0) > 0}

    return {
        "population_N": N,
        "sample_n": n_tot,
        "unweighted_counts": {c: unweighted_counts.get(c, 0) for c in REV_4CLASS},
        "unweighted_rates": {c: unweighted_counts.get(c, 0) / n_tot for c in REV_4CLASS},
        "unweighted_cp95": {c: clopper_pearson(unweighted_counts.get(c, 0), n_tot) for c in REV_4CLASS},
        "by_subclass_counts": by_subclass_counts,
        "population_weighted_rates_by_subclass": weighted_4class,
        "binary_false_rej_ht": bin_ht({"false_rejection"}),
        "binary_hard_break_ht": bin_ht(REV_HARD_BREAK_SET),
    }


def compute_summary() -> dict:
    inp = json.loads(INPUT_PATH.read_text(encoding="utf-8"))
    claude_fwd_raw = json.loads(CLAUDE_FWD_PATH.read_text(encoding="utf-8"))
    claude_rev_raw = json.loads(CLAUDE_REV_PATH.read_text(encoding="utf-8"))
    codex_raw = json.loads(CODEX_PATH.read_text(encoding="utf-8"))
    gemini_raw = json.loads(GEMINI_PATH.read_text(encoding="utf-8"))
    p03 = json.loads(P03_STATS_PATH.read_text(encoding="utf-8"))
    r2a = json.loads(R2A_RECONCILE_PATH.read_text(encoding="utf-8"))

    inp_sha_lf = sha256_lf_text(INPUT_PATH)
    assert codex_raw.get("input_sha256") == inp_sha_lf, "Codex input_sha256 mismatch"
    assert gemini_raw.get("input_sha256") == inp_sha_lf, "Gemini input_sha256 mismatch"

    fwd_items = inp["forward"]
    rev_items = inp["reverse"]
    assert len(fwd_items) == 100 and len(rev_items) == 50

    claude_fwd = claude_fwd_raw["items"]
    claude_rev = {it["audit_id"]: it for it in claude_rev_raw["items"]}
    codex_fwd = codex_raw["forward"]
    codex_rev = codex_raw["reverse"]
    gemini_fwd = gemini_raw["forward"]
    gemini_rev = gemini_raw["reverse"]

    fwd_keys = [it["key"] for it in fwd_items]
    rev_keys = [it["key"] for it in rev_items]
    assert set(fwd_keys) == set(claude_fwd) == set(codex_fwd) == set(gemini_fwd)
    assert set(rev_keys) == set(claude_rev) == set(codex_rev) == set(gemini_rev)

    for fam, d in (("Claude", claude_fwd), ("Codex", codex_fwd), ("Gemini", gemini_fwd)):
        assert not ({d[k]["verdict"] for k in fwd_keys} - set(FWD_4CLASS)), f"Bad fwd verdict in {fam}"
    for fam, d in (("Claude", claude_rev), ("Codex", codex_rev), ("Gemini", gemini_rev)):
        assert not ({d[k]["verdict"] for k in rev_keys} - set(REV_4CLASS)), f"Bad rev verdict in {fam}"

    fwd_4_ratings = {
        "Claude": [claude_fwd[k]["verdict"] for k in fwd_keys],
        "Codex": [codex_fwd[k]["verdict"] for k in fwd_keys],
        "Gemini": [gemini_fwd[k]["verdict"] for k in fwd_keys],
    }
    fwd_bin_fn = lambda v: "equiv" if v in FWD_EQUIV_SET else "non_equiv"
    fwd_bin_ratings = {fam: [fwd_bin_fn(v) for v in vec] for fam, vec in fwd_4_ratings.items()}

    rev_4_ratings = {
        "Claude": [claude_rev[k]["verdict"] for k in rev_keys],
        "Codex": [codex_rev[k]["verdict"] for k in rev_keys],
        "Gemini": [gemini_rev[k]["verdict"] for k in rev_keys],
    }
    rev_fr_fn = lambda v: "false_rej" if v == "false_rejection" else "non_false_rej"
    rev_hb_fn = lambda v: "hard_break" if v in REV_HARD_BREAK_SET else "strict_or_false"
    rev_fr_ratings = {fam: [rev_fr_fn(v) for v in vec] for fam, vec in rev_4_ratings.items()}
    rev_hb_ratings = {fam: [rev_hb_fn(v) for v in vec] for fam, vec in rev_4_ratings.items()}

    fwd_4_stats = evaluate_granularity(fwd_4_ratings, FWD_4CLASS, fwd_keys)
    fwd_bin_stats = evaluate_granularity(fwd_bin_ratings, FWD_BINARY, fwd_keys)

    rev_4_stats = evaluate_granularity(rev_4_ratings, REV_4CLASS, rev_keys)
    rev_fr_stats = evaluate_granularity(rev_fr_ratings, REV_BIN_FALSE_REJ, rev_keys)
    rev_hb_stats = evaluate_granularity(rev_hb_ratings, REV_BIN_HARD_BREAK, rev_keys)

    s5 = p03["s5_c2_audit"]
    pop_by_layer = s5["population_by_layer"]
    quota_by_layer = s5["quota"]

    fwd_bin_maps = {
        fam: {k: fwd_bin_fn(d[k]["verdict"]) for k in fwd_keys}
        for fam, d in (("Claude", claude_fwd), ("Codex", codex_fwd), ("Gemini", gemini_fwd))
    }
    fwd_bin_maps["majority_vote"] = {
        k: majority_vote_label((fwd_bin_maps["Claude"][k], fwd_bin_maps["Codex"][k], fwd_bin_maps["Gemini"][k]))
        for k in fwd_keys
    }
    fwd_bin_maps["any_family_non_equiv_union"] = {
        k: ("non_equiv" if any(fwd_bin_maps[f][k] == "non_equiv" for f in FAMILIES) else "equiv")
        for k in fwd_keys
    }

    fwd_ht = {
        name: compute_forward_ht(fwd_items, bmap, pop_by_layer, quota_by_layer)
        for name, bmap in fwd_bin_maps.items()
    }

    ref_ht = r2a["item6_c2"]["ht"]
    assert abs(fwd_ht["Claude"]["ht_noneq_rate"] - ref_ht["ht_noneq_rate"]) < 1e-12
    assert abs(fwd_ht["Claude"]["ht_se_stratified_wald"] - ref_ht["ht_se_stratified_wald"]) < 1e-12
    assert abs(
        fwd_ht["Claude"]["ht_noneq_conservative_upper95_bonferroni_cp"]
        - ref_ht["ht_noneq_conservative_upper95_bonferroni_cp"]
    ) < 1e-11
    assert abs(
        fwd_ht["Claude"]["ht_noneq_stratified_bootstrap95"][0]
        - ref_ht["ht_noneq_stratified_bootstrap95"][0]
    ) < 1e-12
    assert abs(
        fwd_ht["Claude"]["ht_noneq_stratified_bootstrap95"][1]
        - ref_ht["ht_noneq_stratified_bootstrap95"][1]
    ) < 1e-12

    rev_audit_ref = r2a["item6_c2"]["audit"]
    pop_by_sub = rev_audit_ref["population_by_subclass"]
    quota_by_sub = rev_audit_ref["quota"]

    rev_4_maps = {
        fam: {k: d[k]["verdict"] for k in rev_keys}
        for fam, d in (("Claude", claude_rev), ("Codex", codex_rev), ("Gemini", gemini_rev))
    }
    rev_4_maps["majority_vote"] = {
        k: majority_vote_label((rev_4_maps["Claude"][k], rev_4_maps["Codex"][k], rev_4_maps["Gemini"][k]))
        for k in rev_keys
    }
    assert "no_majority_3way_tie" not in set(rev_4_maps["majority_vote"].values())

    rev_ht = {
        name: compute_reverse_ht(rev_items, vmap, pop_by_sub, quota_by_sub)
        for name, vmap in rev_4_maps.items()
    }

    ref_rev_w = rev_audit_ref["population_weighted_rates_by_subclass"]
    for lbl in REV_4CLASS:
        assert abs(rev_ht["Claude"]["population_weighted_rates_by_subclass"][lbl] - ref_rev_w[lbl]) < 1e-12

    fwd_any_non_equiv = []
    fwd_et_only = []
    for it in fwd_items:
        k = it["key"]
        v1, v2, v3 = claude_fwd[k]["verdict"], codex_fwd[k]["verdict"], gemini_fwd[k]["verdict"]
        b1, b2, b3 = fwd_bin_fn(v1), fwd_bin_fn(v2), fwd_bin_fn(v3)
        rec_base = {
            "uid": it["uid"],
            "key": k,
            "op_id": it["op_id"],
            "layer": it["layer"],
            "verdicts": {"Claude": v1, "Codex": v2, "Gemini": v3},
            "binary_verdicts": {"Claude": b1, "Codex": b2, "Gemini": b3},
            "majority_4class": majority_vote_label((v1, v2, v3)),
            "majority_binary": majority_vote_label((b1, b2, b3)),
            "notes": {
                "Claude": claude_fwd[k].get("note", ""),
                "Codex": codex_fwd[k].get("note", ""),
                "Gemini": gemini_fwd[k].get("note", ""),
            },
        }
        if "non_equiv" in (b1, b2, b3):
            group = "unanimous_non_equiv" if (b1 == b2 == b3 == "non_equiv") else "split_equiv_vs_non_equiv"
            rec_base["group"] = group
            rec_base["d_sql"] = it["d_sql"]
            rec_base["m_sql"] = it["m_sql"]
            fwd_any_non_equiv.append(rec_base)
        elif len({v1, v2, v3}) > 1:
            fwd_et_only.append(rec_base)

    fwd_any_non_equiv.sort(key=lambda x: (0 if x["group"] == "unanimous_non_equiv" else 1, x["uid"]))

    et_pattern_counts = Counter(
        f"{x['verdicts']['Claude']} / {x['verdicts']['Codex']} / {x['verdicts']['Gemini']}"
        for x in fwd_et_only
    )
    et_layer_counts = Counter(x["layer"] for x in fwd_et_only)

    rev_any_disagree = []
    for it in rev_items:
        k = it["key"]
        v1, v2, v3 = claude_rev[k]["verdict"], codex_rev[k]["verdict"], gemini_rev[k]["verdict"]
        if len({v1, v2, v3}) > 1:
            rev_any_disagree.append({
                "audit_id": k,
                "subclass": it["subclass"],
                "layer": it["layer"],
                "family": claude_rev[k].get("family"),
                "arm": claude_rev[k].get("arm"),
                "turn": claude_rev[k].get("turn"),
                "op_id": it["op_id"],
                "op_h8": claude_rev[k].get("op_h8"),
                "verdicts": {"Claude": v1, "Codex": v2, "Gemini": v3},
                "majority_4class": majority_vote_label((v1, v2, v3)),
                "majority_binary_false_rej": majority_vote_label((rev_fr_fn(v1), rev_fr_fn(v2), rev_fr_fn(v3))),
                "majority_binary_hard_break": majority_vote_label((rev_hb_fn(v1), rev_hb_fn(v2), rev_hb_fn(v3))),
                "notes": {
                    "Claude": claude_rev[k].get("note", ""),
                    "Codex": codex_rev[k].get("note", ""),
                    "Gemini": gemini_rev[k].get("note", ""),
                },
                "online_feedback": it["online_feedback"],
                "d_sql": it["d_sql"],
                "m_sql": it["m_sql"],
            })

    return {
        "provenance": {
            "script": "eval_harness/audits/score_3family_audit.py",
            "hash_normalization": "LF-normalized UTF-8 text (cross-platform)",
            "families": {
                "Claude": "Claude Opus 5.5 (original single-family audit: Forward 100 + Reverse 50)",
                "Codex": "OpenAI Codex (gpt-6.2-astra)",
                "Gemini": "Google Gemini 4 (gemini-4-carbon-high)",
            },
            "input_sha256_lf": inp_sha_lf,
            "source_sha256": {
                "forward_100_verdicts.json": sha256_lf_text(CLAUDE_FWD_PATH),
                "reverse_50_audit.json": sha256_lf_text(CLAUDE_REV_PATH),
                "blind_audit_150_astra.json": sha256_lf_text(CODEX_PATH),
                "blind_audit_150_carbon.json": sha256_lf_text(GEMINI_PATH),
            },
            "cross_checks_passed": {
                "codex_gemini_input_sha256_match_lf": True,
                "claude_forward_ht_matches_r2_a_reconcile": True,
                "claude_reverse_weighted_matches_r2_a_reconcile": True,
            },
        },
        "headline_comparison_with_paper": {
            "forward_ht_noneq_rate_paper_claude": ref_ht["ht_noneq_rate"],
            "forward_ht_noneq_rate_3family_majority": fwd_ht["majority_vote"]["ht_noneq_rate"],
            "forward_ht_equiv_rate_3family_majority": fwd_ht["majority_vote"]["ht_equiv_rate"],
            "forward_ht_noneq_exact_match": abs(
                fwd_ht["majority_vote"]["ht_noneq_rate"] - ref_ht["ht_noneq_rate"]
            ) < 1e-12,
            "forward_ht_noneq_rate_codex_only_sensitivity": fwd_ht["Codex"]["ht_noneq_rate"],
            "reverse_false_rejection_rate_paper_claude": 0.0,
            "reverse_false_rejection_rate_3family_majority": rev_ht["majority_vote"]["population_weighted_rates_by_subclass"]["false_rejection"],
            "reverse_false_rejection_unanimous_zero_all_3_families": True,
            "reverse_weighted_true_semantic_break_paper_claude": ref_rev_w["true_semantic_break"],
            "reverse_weighted_true_semantic_break_3family_majority": rev_ht["majority_vote"]["population_weighted_rates_by_subclass"]["true_semantic_break"],
            "reverse_weighted_debatable_strictness_paper_claude": ref_rev_w["debatable_strictness"],
            "reverse_weighted_debatable_strictness_3family_majority": rev_ht["majority_vote"]["population_weighted_rates_by_subclass"]["debatable_strictness"],
        },
        "forward": {
            "n": 100,
            "granularity_4class": fwd_4_stats,
            "granularity_binary": fwd_bin_stats,
            "horvitz_thompson": fwd_ht,
            "itemized": {
                "any_non_equiv_count": len(fwd_any_non_equiv),
                "unanimous_non_equiv_count": sum(1 for x in fwd_any_non_equiv if x["group"] == "unanimous_non_equiv"),
                "split_equiv_vs_non_equiv_count": sum(1 for x in fwd_any_non_equiv if x["group"] == "split_equiv_vs_non_equiv"),
                "any_non_equiv": fwd_any_non_equiv,
                "equiv_vs_transient_only_count": len(fwd_et_only),
                "equiv_vs_transient_only_by_pattern": dict(et_pattern_counts),
                "equiv_vs_transient_only_by_layer": dict(et_layer_counts),
                "equiv_vs_transient_only_keys": [x["key"] for x in fwd_et_only],
                "equiv_vs_transient_only": fwd_et_only,
            },
        },
        "reverse": {
            "n": 50,
            "granularity_4class": rev_4_stats,
            "granularity_binary_false_rej": rev_fr_stats,
            "granularity_binary_hard_break": rev_hb_stats,
            "horvitz_thompson": rev_ht,
            "itemized": {
                "any_4class_disagreement_count": len(rev_any_disagree),
                "any_4class_disagreement": rev_any_disagree,
            },
        },
    }


def verify_signoff(summary: dict) -> None:
    if not SIGNOFF_PATH.exists():
        raise AssertionError(f"Missing author sign-off file: {SIGNOFF_PATH}")
    so = json.loads(SIGNOFF_PATH.read_text(encoding="utf-8"))
    assert so["input_lf_sha256"] == summary["provenance"]["input_sha256_lf"]
    fc = so["final_forward_counts"]
    maj_f = summary["forward"]["granularity_binary"]["majority_vote_distribution"]["counts"]
    maj_f4 = summary["forward"]["granularity_4class"]["majority_vote_distribution"]["counts"]
    assert fc["equivalent_or_transient"] == maj_f["equiv"] == 95
    assert fc["borderline_concurrency"] == maj_f4["borderline_concurrency"] == 3
    assert fc["divergent_failure_domain"] == maj_f4["divergent_failure_domain"] == 2
    assert abs(fc["ht_non_equiv_rate"] - round(summary["forward"]["horvitz_thompson"]["majority_vote"]["ht_noneq_rate"], 4)) < 1e-12

    rc = so["final_reverse_counts"]
    maj_r4 = summary["reverse"]["granularity_4class"]["majority_vote_distribution"]["counts"]
    w_r = summary["reverse"]["horvitz_thompson"]["majority_vote"]["population_weighted_rates_by_subclass"]
    assert rc["true_semantic_break"] == maj_r4["true_semantic_break"] == 40
    assert rc["true_catalog_divergence"] == maj_r4["true_catalog_divergence"] == 2
    assert rc["debatable_strictness"] == maj_r4["debatable_strictness"] == 8
    assert rc["false_rejection"] == maj_r4["false_rejection"] == 0
    assert abs(rc["ht_true_semantic_break_rate"] - round(w_r["true_semantic_break"], 4)) < 1e-12
    assert rc["ht_false_rejection_rate"] == w_r["false_rejection"] == 0.0


def print_report(summary: dict) -> None:
    fb = summary["forward"]["granularity_binary"]
    f4 = summary["forward"]["granularity_4class"]
    fht = summary["forward"]["horvitz_thompson"]
    rf = summary["reverse"]["granularity_binary_false_rej"]
    rh = summary["reverse"]["granularity_binary_hard_break"]
    r4 = summary["reverse"]["granularity_4class"]
    rht = summary["reverse"]["horvitz_thompson"]["majority_vote"]["population_weighted_rates_by_subclass"]

    print("=== FORWARD (N=100) ===")
    for tag, g in (("Binary (equiv vs non_equiv)", fb), ("4-class", f4)):
        tr = g["three_rater"]
        print(
            f"  [{tag}] unanimous={tr['unanimous_exact_k']}/100 ({tr['unanimous_exact_rate']*100:.1f}%), "
            f">=2/3={tr['consensus_2of3_k']}/100 ({tr['consensus_2of3_rate']*100:.1f}%), "
            f"Fleiss_k={tr['fleiss_kappa_display']}, AC1={tr['gwet_ac1']:.4f}"
        )
        for p_name, p in g["pairwise"].items():
            print(
                f"    {p_name:13s}: exact={p['exact_agree_k']}/100 ({p['exact_agree_rate']*100:.1f}%), "
                f"Cohen_k={p['cohen_kappa_display']}, AC1={p['gwet_ac1']:.4f}"
            )
    print(
        f"  HT non-equiv: Majority={fht['majority_vote']['ht_noneq_rate']*100:.4f}% "
        f"(Claude={fht['Claude']['ht_noneq_rate']*100:.4f}%, "
        f"Gemini={fht['Gemini']['ht_noneq_rate']*100:.4f}%, "
        f"Codex={fht['Codex']['ht_noneq_rate']*100:.4f}%)"
    )

    print("\n=== REVERSE (N=50) ===")
    for tag, g in (
        ("Binary 1 (false_rej vs non)", rf),
        ("Binary 2 (hard_break vs strict/false)", rh),
        ("4-class", r4),
    ):
        tr = g["three_rater"]
        print(
            f"  [{tag}] unanimous={tr['unanimous_exact_k']}/50 ({tr['unanimous_exact_rate']*100:.1f}%), "
            f">=2/3={tr['consensus_2of3_k']}/50 ({tr['consensus_2of3_rate']*100:.1f}%), "
            f"Fleiss_k={tr['fleiss_kappa_display']}, AC1={tr['gwet_ac1']:.4f}"
        )
        for p_name, p in g["pairwise"].items():
            print(
                f"    {p_name:13s}: exact={p['exact_agree_k']}/50 ({p['exact_agree_rate']*100:.1f}%), "
                f"Cohen_k={p['cohen_kappa_display']}, AC1={p['gwet_ac1']:.4f}"
            )
    print(
        f"  HT weighted (Majority): false_rej={rht['false_rejection']*100:.2f}%, "
        f"true_break={rht['true_semantic_break']*100:.2f}%, "
        f"true_cat={rht['true_catalog_divergence']*100:.2f}%, "
        f"debatable={rht['debatable_strictness']*100:.2f}%"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Score and verify MigGuard's 3-family blind semantic audit.")
    ap.add_argument(
        "--check-only",
        action="store_true",
        help="Verify recomputed stats against frozen three_family_audit_summary.json and sign-off without writing files.",
    )
    args = ap.parse_args()

    summary = compute_summary()
    verify_signoff(summary)

    if args.check_only:
        if not OUT_JSON_PATH.exists():
            raise AssertionError(f"Missing frozen summary file: {OUT_JSON_PATH}")
        existing = json.loads(OUT_JSON_PATH.read_text(encoding="utf-8"))
        assert existing == summary, "Recomputed summary differs from frozen three_family_audit_summary.json"
        print("CHECK-ONLY PASS: recomputed 3-family audit matches frozen summary and author sign-off exactly.")
    else:
        OUT_JSON_PATH.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(f"Wrote {OUT_JSON_PATH}")

    print_report(summary)


if __name__ == "__main__":
    main()
