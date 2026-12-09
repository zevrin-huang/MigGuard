"""Regenerate all five vector PDF figures and 200-dpi PNG previews standalone.

Run from the artifact repository root with:
    PYTHONDONTWRITEBYTECODE=1 python -B figures/plot_all.py

Requires matplotlib, numpy, and PyMuPDF (see figures/requirements.txt).
All inputs are read exclusively from ../results/*.json (including the compact
per-operation holdout archive holdout_260_scores_compact.json used for Figure 4
operation-cluster bootstrap confidence intervals).
"""

from collections import defaultdict
import json
from pathlib import Path
import re
from statistics import median
import sys

import fitz
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.lines import Line2D
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
from matplotlib.ticker import FuncFormatter, NullLocator
import numpy as np


REPO = Path(__file__).resolve().parents[1]
EVAL = REPO / "results"
FIGURES = Path(__file__).resolve().parent / "output"
NAVY, BLUE, TEAL = "#203b56", "#0072b2", "#007b63"
ORANGE, BRICK, GRAY = "#bd6500", "#a73d32", "#52626d"
HAIR, PALE, INK = "#d3dde3", "#eef3f6", "#172a38"
LAYER_NAMES = {
    "snn": "SET NOT NULL", "uui": "ADD UNIQUE", "fk": "ADD FK",
    "ci": "CREATE INDEX", "tn": "Type widen", "tr": "Type rewrite",
    "cd": "Const. default",
}
plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 7.2, "text.color": INK,
    "axes.labelcolor": INK, "axes.edgecolor": HAIR, "axes.linewidth": .65,
    "xtick.color": GRAY, "ytick.color": GRAY, "xtick.major.size": 2.5,
    "ytick.major.size": 2.5, "xtick.labelsize": 6.8, "ytick.labelsize": 6.8,
    "axes.spines.top": False, "axes.spines.right": False,
    "grid.color": HAIR, "grid.linestyle": ":", "grid.linewidth": .55,
    "pdf.fonttype": 42, "ps.fonttype": 42,
})


def load(name):
    return json.loads((EVAL / f"{name}.json").read_text(encoding="utf-8-sig"))


def heading(fig, x, y, letter, title):
    fig.text(x, y, f"({letter})", color=BLUE, weight="bold", size=8, va="top")
    fig.text(x + .032, y, title, color=NAVY, weight="bold", size=8, va="top")


def save(fig, name):
    output = FIGURES / f"{name}.pdf"
    fig.savefig(output, metadata={"Creator": "plot_all.py", "CreationDate": None})
    plt.close(fig)
    with fitz.open(output) as document:
        page = document[0]
        assert not page.get_images(), f"Unexpected raster content in {output.name}"
        page.get_pixmap(dpi=200, alpha=False).save(FIGURES / "preview" / f"{name}.png")
        print(f"{output.name}: {page.rect.width / 72:.2f} x {page.rect.height / 72:.2f} in")


def architecture(checkers, audit, baselines, scale, kernel_necessity):
    fig = plt.figure(figsize=(7, 2.30))
    ax = fig.add_axes([0, 0, 1, 1], xlim=(0, 1), ylim=(0, 1), frame_on=False)
    ax.set_axis_off()
    heading(fig, .019, .96, "a", "Fixture-based migration oracle")
    heading(fig, .508, .96, "b", "Execution order and generation routes")
    ax.plot([.483, .483], [.05, .89], color=HAIR, lw=.75)

    def box(x, y, w, h, title, subtitle, color=NAVY, fill=PALE):
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=.003,rounding_size=.012",
                                   fc=fill, ec=color, lw=.7, mutation_aspect=2.7))
        multi = "\n" in subtitle
        ax.text(x + w / 2, y + h * (.76 if multi else .72), title, ha="center", va="center", color=color,
                size=7.4, weight="bold")
        ax.text(x + w / 2, y + h * (.32 if multi else .30), subtitle, ha="center", va="center", color=INK,
                size=6.15 if multi else 6.45, linespacing=1.18)

    def arrow(x, y, x2, y2, color=GRAY, dashed=False):
        ax.add_patch(FancyArrowPatch((x, y), (x2, y2), arrowstyle="-|>", lw=.8,
                                    mutation_scale=7, color=color, linestyle="--" if dashed else "-"))

    stock = baselines["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    audit_stock = stock["stock_pg_v2_residual_audit"]
    n = stock["stratified_verifier_matrix"]["all_1405"]["stock_v2_dcatalog_damp"]["total_evaluated"]
    agreement = n - audit_stock["full_verifier_online_pass_disagreements_count"]
    boundary = kernel_necessity["partition_summaries"]["all_450"]
    steelman = boundary["stock_variants"]["stock_v2_txwrap_debug1_steelman"]
    boundary_match = steelman["event_count_exact_match_count"] / boundary["n"]
    loc = audit["item1_symbols"]["patch_totals"]["added_nonblank"]
    assert loc == checkers["f2obs_patch_loc_audit"]["total_added_nonblank_lines"]
    seed_rows = min(rows for rows in scale["scale"]["scales"] if rows > 0)
    box(.097, .732, .270, .128, rf"$S_{{\mathrm{{pre}}}}$ + {seed_rows}-row seed", "Native D and candidate SQL")
    box(.038, .456, .178, .184, "MigObs", f"{loc}-LOC reference patch", BLUE, "#eaf5fa")
    box(.230, .456, .242, .184, "Stock-PG v2",
        f"Zero kernel LOC\n{agreement / n:.0%} ORM • {boundary_match:.0%} exact boundary", TEAL, "#edf6f2")
    for x in (.127, .351):
        arrow(.232, .73, x, .643)
        arrow(x, .453, .232, .373)
    box(.097, .220, .270, .150, "D-Catalog + DAMP", "Post-state equivalence • physical events")
    arrow(.232, .216, .232, .141)
    ax.text(.232, .100, "C1–C4 verdict and repair feedback", ha="center", va="center",
            color=NAVY, weight="bold", size=7.3)
    arrow(.092, .102, .025, .102, dashed=True)
    ax.plot([.022, .022], [.102, .797], ls="--", color=GRAY, lw=.77)
    arrow(.022, .797, .094, .797, dashed=True)

    observed = audit["item1_symbols"]["empirical_at_passes"]["observed"]
    attrs = next(row for row in observed if row["subtype"] == "AT_SetNotNull")
    drop = baselines["task6_cold_template_latency_and_csource"]["pg1615_c_source_audit"][
        "pristine_REL_16_15_symbols"]["AT_PASS_DROP_macro"]
    drop_pass = re.search(r"AT_PASS_DROP\s+(\d+)", drop[0]["code"])[1]
    ax.text(.515, .848, "Combined ALTER TABLE", weight="bold", color=BRICK, size=7.3)
    box(.515, .641, .210, .151, "AT_PASS_DROP", f"Pass {drop_pass} • helper CHECK gone", BRICK, "#faf0ed")
    box(.756, .641, .213, .151, attrs["pass_name"], f"Pass {attrs['cur_pass']} • SET NOT NULL scans", BRICK, "#faf0ed")
    arrow(.729, .717, .752, .717, BRICK)
    ax.text(.515, .558, "Separate statements", weight="bold", color=TEAL, size=7.3)
    box(.515, .351, .210, .151, "SET NOT NULL", "Validated CHECK proves it", TEAL, "#edf6f2")
    box(.756, .351, .213, .151, "DROP CHECK", "Run after SET NOT NULL", TEAL, "#edf6f2")
    arrow(.729, .427, .752, .427, TEAL)
    ax.plot([.515, .97], [.275, .275], color=HAIR, lw=.65)
    for y, mode, route in [(.194, "Mode A", "Arbitrary candidate SQL → oracle"),
                           (.092, "Cascade", "Native D → AST rules → LLM on residuals")]:
        ax.text(.518, y, mode, color=BLUE, weight="bold", size=7.3, va="center")
        ax.text(.600, y, route, color=INK, size=7.0, va="center")
    save(fig, "fig1_architecture")


def scale_invariance(scale, replay):
    fig = plt.figure(figsize=(7, 2.25))
    heading(fig, .014, .969, "a", "Event agreement by operation layer")
    heading(fig, .455, .969, "b", "Temporal scaling (100K–5M rows)")
    matrix = fig.add_axes([.155, .168, .267, .586])
    matrix.set(xlim=(0, 2), ylim=(7, 0))
    matrix.set_xticks([.5, 1.5])
    matrix.xaxis.tick_top()
    matrix.set_yticks(np.arange(7) + .5, list(LAYER_NAMES.values()))
    matrix.tick_params(length=0, pad=4)
    counts = scale["scale_summary"]
    sizes = sorted(scale["scale"]["scales"])
    matrix.set_xticklabels([f"{sizes[1]} vs. {sizes[-1] / 1e6:g}M", f"{sizes[0]} vs. {sizes[-1] / 1e6:g}M"])
    for i, layer in enumerate(LAYER_NAMES):
        for j, key in enumerate(("nonempty", "empty")):
            metrics = counts[layer][key]
            mismatch = metrics["events"]["E2"]["only_1m"]
            color = BRICK if mismatch else TEAL
            fill = "#fbeaea" if mismatch else "#eaf4ef"
            edge = "#e5b4b0" if mismatch else "none"
            matrix.add_patch(plt.Rectangle((j + .03, i + .05), .94, .90, ec=edge, lw=.6 if mismatch else 0, fc=fill))
            text = f"{metrics['equal']}/{metrics['n']}"
            if mismatch:
                text += f" ({mismatch} E2)"
            matrix.text(j + .5, i + .5, text, ha="center", va="center", color=color,
                        size=6.6 if mismatch else 7.2, weight="bold")
    for spine in matrix.spines.values():
        spine.set_visible(False)
    m = counts["All"]["nonempty"]
    fig.text(.019, .082, f"Nonempty agreement  {m['equal']}/{m['n']} ({m['equal'] / m['n']:.0%})",
             color=TEAL, weight="bold", size=7.2)
    fig.text(.019, .022, "E2 counts missed tuple writes on empty fixtures.", color=GRAY, size=6.3)

    ax = fig.add_axes([.530, .195, .443, .540])
    ax.set(xscale="log", yscale="log", ylabel="Measured time (ms)", xlabel="Rows")
    ax.grid(axis="y")
    analysis = replay["analysis"]["C"]
    trials = [row for row in replay["trials"] if row["part"] == "C"]
    rows = sorted({t["rows"] for t in trials})
    ax.set_xticks(rows, [f"{n / 1e6:g}M" if n >= 1e6 else f"{n / 1e3:g}K" for n in rows])
    ax.set_xlim(rows[0] * .70, rows[-1] * 1.35)
    ax.set_ylim(.32, 42000)
    ax.xaxis.set_minor_locator(NullLocator())
    ax.yaxis.set_minor_locator(NullLocator())
    ax.set_yticks([1, 10, 100, 1000, 10000], ["1", "10", "100", "1k", "10k"])
    handles = []
    for mechanism, variant, title, color, marker, ls, xscale_mul in [
        ("tr_bigint", "direct", "Rewrite (direct)", BRICK, "^", "-", 1.0),
        ("ci", "C3", "Index (C3)", BLUE, "s", "--", 1.0),
        ("snn", "C3", "NOT NULL (C3)", ORANGE, "D", "-.", 1.0),
        ("ci", "C4", "Index (C4)", BLUE, "s", ":", 0.90),
        ("snn", "C4", "NOT NULL (C4)", ORANGE, "D", ":", 1.11),
    ]:
        is_c4 = variant == "C4"
        metric = "write_p99_ms" if is_c4 else "ddl_wall_ms"
        cells = {c["rows"]: c["summary"][metric]["median"] for c in analysis["cells"]
                 if (c["mechanism"], c["variant"]) == (mechanism, variant)}
        xs = [n * xscale_mul for n in rows]
        ax.plot(xs, [cells[n] for n in rows], color=color, ls=ls, lw=1.15,
                marker=marker, markersize=3.4 if is_c4 else 3.5,
                markerfacecolor="white" if is_c4 else color, zorder=4 if is_c4 else 3)
        if is_c4:
            continue
        fit = next(f for f in analysis["linear_fits"] if (f["mechanism"], f["variant"], f["metric"]) ==
                   (mechanism, variant, metric))
        handles.append(Line2D([], [], color=color, ls=ls, lw=1.15, marker=marker, markersize=3.3,
                              label=f"{title}  +{fit['slope_ms_per_million']:,.0f}"))
    fig.legend(handles=handles, bbox_to_anchor=(.978, .866), loc="center right", ncol=3,
               frameon=False, fontsize=6.1, handlelength=1.5, handletextpad=.4, columnspacing=.65)
    fig.text(.530, .768, "Median DDL wall-time slopes (ms per million rows)", color=GRAY, size=6.2)
    ax.text(.28, .24, "C4 write p99 (dotted: Index □, NOT NULL ◇)", transform=ax.transAxes, color=GRAY, size=6.05)
    save(fig, "fig2_scale_invariance")


CHECKER_ROWS = [
    ("migguard_f2obs_dcatalog_damp", "MigGuard-Oracle"),
    ("stock_v2_dcatalog_damp", "Stock-PG v2"),
    ("squawk_pg16_ax_masked", "Squawk + AX"),
    ("squawk_pg16_ax_raw", "Squawk + AX (raw)"),
    ("eugene_lint_scan_only", "Eugene lint / scan"),
    ("eugene_trace_scan_only", "Eugene trace / scan"),
    ("pgfence_lock_core", "pgfence / lock"),
    ("pgfence_snapshot_lock_core", "pgfence / snapshot"),
    ("migrate_safe_lint_danger_only", "migrate-safe lint"),
    ("migrate_safe_lint_schema_danger", "migrate-safe / schema"),
    ("migrate_safe_measure_dynamic", "migrate-safe measure"),
]


def checker_heatmap(baselines, checkers, audit):
    stock = baselines["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    matrix = stock["stratified_verifier_matrix"]
    overall = matrix["all_1405"]
    canonical, stress = (stock["partition_counts"][k] for k in ("canonical_776", "stress_llm_629"))
    total = checkers["suite_counts"]["all_combined"]
    assert canonical + stress == total
    fig = plt.figure(figsize=(7, 2.65))
    fig.text(.012, .955, f"All {total:,} scripts", size=8, weight="bold", color=NAVY)
    fig.text(.220, .955, f"Canonical (N = {canonical})", size=7.8, weight="bold", color=NAVY)
    fig.text(.463, .955, f"Stress / LLM (N = {stress})", size=7.8, weight="bold", color=NAVY)
    fig.text(.723, .955, "C2 pass / latency", size=7.8, weight="bold", color=NAVY)
    colors = LinearSegmentedColormap.from_list("ink", ["#f0f4f7", "#aac8d7", "#285471"])
    y_bounds = [.134, .682]
    n = len(CHECKER_ROWS)
    selected = set(audit["item3_checkers"]["best_profiles"].values())
    row_labels = [f"{label} †" if tool in selected else label for tool, label in CHECKER_ROWS]

    def amount(rate):
        value = rate * 100
        return f"{value:.1f}" if 0 < value < 100 else f"{value:.0f}"

    for p, key in enumerate(("canonical_776", "stress_llm_629")):
        ax = fig.add_axes([.222 + p * .242, y_bounds[0], .223, y_bounds[1]])
        ax.set(xlim=(0, 4), ylim=(n - .5, -.5))
        ax.set_xticks(np.arange(4) + .5, ["C3\nTPR", "C4\nFPR*", "Widen\nFPR", "Crash"])
        ax.xaxis.tick_top()
        ax.set_yticks(range(n), row_labels if p == 0 else [""] * n)
        ax.tick_params(length=0, pad=3, labelsize=6.8)
        for spine in ax.spines.values():
            spine.set_visible(False)
        for row, (tool, _) in enumerate(CHECKER_ROWS):
            v = matrix[key][tool]
            rates = [v["c3_vs_c4_excl_tr"]["tpr"], v["c3_vs_c4_excl_tr"]["fpr"],
                     v["tn_c4_fp"]["fpr"], v["unsupported_or_error_rate"]]
            for col, rate in enumerate(rates):
                strength = rate if col == 0 else 1 - rate
                ax.add_patch(plt.Rectangle((col + .02, row - .46), .96, .92,
                                           fc=colors(strength), ec="none"))
                ax.text(col + .5, row, amount(rate), ha="center", va="center", size=6.7,
                        color="white" if strength >= .78 else INK)

    silent = fig.add_axes([.718, y_bounds[0], .091, y_bounds[1]], xlim=(0, 1), ylim=(n - .5, -.5))
    time = fig.add_axes([.836, y_bounds[0], .142, y_bounds[1]], xlim=(1, 450000), ylim=(n - .5, -.5), xscale="log")
    for ax, title in ((silent, "Silent C2\npass (%)"), (time, "Median ms\n(log scale)")):
        ax.set_title(title, size=6.8, pad=3, color=INK)
        ax.set_yticks([])
        ax.tick_params(which="both", bottom=False, labelbottom=False)
        ax.spines[:].set_visible(False)
    for row, (tool, _) in enumerate(CHECKER_ROWS):
        v = overall[tool]
        c2 = v["c2_semantic_detection"]
        if not c2["semantic_equivalence_capability"]:
            rate = 1 - c2["incidental_lock_or_syntax_flags"] / c2["n"]
            silent.barh(row, rate, height=.58, color="#eac8ad", edgecolor=ORANGE, linewidth=.5)
            silent.text(.97, row, f"{100 * rate:.1f}", ha="right", va="center", size=6.6)
        else:
            silent.text(.55, row, "0.0 (D)", ha="center", va="center", size=6.3, color=TEAL, weight="bold")
        ms = v["latency_ms"]["median_ms"]
        time.barh(row, ms - 1, left=1, height=.53, color="#b5cfdf", edgecolor=BLUE, linewidth=.5)
        time.text(440000, row, f"{ms:.1f}" if ms < 100 else f"{ms:,.0f}", ha="right", va="center", size=6.6)
    silent_rates = [100 * (1 - overall[key]["c2_semantic_detection"]["incidental_flag_rate"])
                    for key in selected if key != "migrate_safe_measure_dynamic"]
    fig.text(.012, .025, "Heatmap cells show % (darker is better). *C4 FPR excludes Type Rewrite advisories.\n"
             "Silent C2 pass (%) shows 92 C2 bugs passing without incidental flags; MigGuard/Stock-PG v2 enforce D-Catalog (0.0%).\n"
             f"† Best lock-focused profile per tool (lint/trace silent C2: {min(silent_rates):.1f}%–{max(silent_rates):.1f}%; measure: 60.9%).",
             size=6.35, color=GRAY, linespacing=1.15)
    save(fig, "fig3_checkers_heatmap")


ARMS = {
    "Arm0": ("Default", GRAY, "o"),
    "B": ("Squawk", ORANGE, "v"),
    "C": ("Catalog only", "#77528c", "s"),
    "X": ("Catalog + Squawk", BRICK, "D"),
    "O": ("MigGuard", TEAL, "^"),
}


def generator_measurements(audit, baselines, deterministic, deep):
    # Read the compact per-operation holdout archive shipped in results/.
    compact = load("holdout_260_scores_compact")
    fams = compact["families"]
    ops = list(compact["holdout_ids"])
    archived = compact["scores"]

    def is_missing(r):
        return r is None or bool(r.get("missing"))

    def is_c4(r):
        return int(not is_missing(r) and r.get("final_class") == "C4")

    study = audit["item2_fair_gate"]["primary_5family"]
    rules = baselines["task1_multi_stmt_ast_rules_v2"]
    residual = rules["cross_llm_and_residual_analysis"]
    diff = baselines["task2_pg_schema_diff"]["holdout_260"]["rows"]
    plugin = deterministic["cohorts"]["holdout"]["items"]
    by_arm = {a: [[archived[f][a].get(op) for f in fams] for op in ops] for a in ARMS}
    native = {r["op_id"]: r["D0"]["class"] == "C4" for r in rules["holdout_260"]["rows"]}
    assert sum(native.values()) == audit["item2_fair_gate"]["native_pass_ops"]
    native_mask = np.array([native[op] for op in ops])
    residual_rows = residual["residual_v2_details"]
    residual_ids = {r["op_id"] for r in residual_rows}
    residual_mask = np.array([op in residual_ids for op in ops])
    rng = np.random.default_rng(audit["seed"])
    full_draws = rng.integers(len(ops), size=(10000, len(ops)))
    reduced_draws = rng.integers(len(residual_ids), size=(10000, len(residual_ids)))

    def comparison_set(rows, key):
        per_op = {r["op_id"]: r[key]["class"] == "C4" for r in rows}
        return np.array([per_op[op] for op in ops])

    def points(clusters, draws):
        activity = np.asarray(clusters, dtype=float) * 100
        point = activity.mean()
        interval = np.percentile(activity[draws].mean(axis=1), [2.5, 97.5])
        return point, interval

    matrix = [
        ("Native ORM", [points(native_mask, full_draws), None, None]),
        ("pg-schema-diff v1.0.9", [points(comparison_set(diff, "PSD_strict"), full_draws),
                                  points(comparison_set(diff, "PSD_gated"), full_draws), None]),
        ("AST-Rules v2", [points(comparison_set(rules["holdout_260"]["rows"], "D1_v2"), full_draws),
                          points(comparison_set(rules["holdout_260"]["rows"], "D2_v2"), full_draws), None]),
        ("Django ZDM", [points(comparison_set(plugin, "D3"), full_draws), None, None]),
    ]
    tracks = {}
    for arm, (label, _, _) in ARMS.items():
        op_counts = np.array([sum(is_c4(r) for r in family_rows) for family_rows in by_arm[arm]])
        n_model = len(fams)
        raw = op_counts / n_model
        gated = np.where(native_mask, 1, raw)
        hard = raw[residual_mask]
        stats = [study["ungated"][arm]["c4"], study["gated_all_260"][arm]["c4"],
                 residual["llm_on_residual_v2_M"]["pooled"][arm]["c4"]]
        assert [round(r.sum() * n_model) for r in (raw, gated, hard)] == stats, (arm, stats)
        matrix.append((label, [points(raw, full_draws), points(gated, full_draws), points(hard, reduced_draws)]))
        if arm == "O":
            cascade = np.where(residual_mask, raw, 1)
            reference = residual["determinism_first_cascade_d2v2_plus_llm_1300"]["pooled"][arm]["cascade_c4"]
            assert round(cascade.sum() * n_model) == reference
        if arm == "Arm0":
            continue
        stage = np.array([[sum(r["by_k"][k]["requests"] for family in by_arm[arm] for r in family
                               if not is_missing(r)),
                           sum(r["by_k"][k]["class"] == "C4" for family in by_arm[arm] for r in family
                               if not is_missing(r))]
                          for k in range(1 + max(len(r["by_k"]) - 1 for rs in by_arm[arm] for r in rs
                                                 if not is_missing(r)))])
        endpoint = study["ungated"][arm]
        assert list(stage[-1]) == [endpoint["repair_requests"], endpoint["c4"]]
        tracks[arm] = stage
    matrix.append(("AST + MigGuard", [None, points(cascade, full_draws), None]))
    request_bins = deep["s2_tokens_efficiency"]["django_dual_mode"]["5fam"]
    return matrix, tracks, study, residual["residual_v2_M"], request_bins


def generators(audit, baselines, deterministic, deep):
    matrix, tracks, study, hard_n, request_bins = generator_measurements(audit, baselines, deterministic, deep)
    fig = plt.figure(figsize=(7, 2.50))
    heading(fig, .014, .970, "a", "C4 by generator and gate")
    heading(fig, .533, .970, "b", "Repair request trajectories")
    ax = fig.add_axes([.204, .209, .287, .535])
    ax.set(xlim=(-5, 105), ylim=(len(matrix) - .4, -.65), xlabel="C4 outcomes (%)")
    ax.set_xticks([0, 25, 50, 75, 100])
    ax.set_yticks(range(len(matrix)), [name for name, _ in matrix])
    ax.tick_params(axis="y", length=0, pad=4)
    ax.grid(axis="x")
    ax.axhspan(3.5, 8.5, fc=PALE, alpha=.56, zorder=-9)
    series = [(BLUE, "o", -.26, "Mode A"), (TEAL, "s", 0, "Mode B"),
              (BRICK, "D", .26, f"{hard_n}-op residual")]
    for y, (_, results) in enumerate(matrix):
        is_cascade = y == len(matrix) - 1
        for (color, mark, dy, _), result in zip(series, results):
            if result is None:
                continue
            middle, (lo, hi) = result
            c_use = ORANGE if is_cascade else color
            m_use = "*" if is_cascade else mark
            ms_use = 4.8 if is_cascade else 2.8
            ax.errorbar(middle, y + dy, xerr=np.array([[max(0, middle - lo)], [max(0, hi - middle)]]),
                        color=c_use, marker=m_use, markersize=ms_use, capsize=1.2, lw=.8,
                        markeredgewidth=.65, markerfacecolor="white" if m_use == "o" else c_use, zorder=4)
            if (color == BRICK and matrix[y][0] in ("Default", "Catalog + Squawk", "MigGuard")) or is_cascade:
                ax.text(1.02, y + dy, f"{middle:.1f}" if middle else "0", transform=ax.get_yaxis_transform(),
                        ha="left", va="center", color=c_use, size=6.3, weight="bold")
    handles = [Line2D([], [], ls="", marker=mark, color=color, markersize=3.2, label=label,
                      markerfacecolor="white" if mark == "o" else color) for color, mark, _, label in series]
    handles.append(Line2D([], [], ls="", marker="*", color=ORANGE, markersize=4.8, label="Cascade"))
    fig.legend(handles=handles, bbox_to_anchor=(.014, .879), loc="center left", frameon=False,
               ncol=4, fontsize=6.25, handletextpad=.2, handlelength=.75, columnspacing=.75)
    fig.text(.013, .035, "95% operation-cluster bootstrap intervals. LLM results pool all five families.",
             color=GRAY, size=6.0)

    path = fig.add_axes([.586, .460, .394, .381])
    path.set(xlabel="Repair requests", ylabel="C4 (%)")
    path.set_xticks([0, 500, 1000, 1500])
    path.set_yticks([40, 60, 80, 100])
    path.set_ylim(35, 105)
    path.set_xlim(-45, 1880)
    path.grid(axis="y")
    # Small visual dodge only for near-coincident Mode B points (645 vs 647 reqs) so both open symbols stay legible
    mode_b_dodge = {"X": -24, "O": +24}
    for i, (arm, stage) in enumerate(tracks.items()):
        _, color, mark = ARMS[arm]
        total = study["ungated"][arm]["pairs"]
        path.plot(stage[:, 0], stage[:, 1] / total * 100, lw=1.0, color=color,
                  marker=mark, markersize=3.0, ls=("--", ":", "-.", "-")[i])
        gate = study["gated_all_260"][arm]
        gx = gate["repair_requests"] + mode_b_dodge.get(arm, 0)
        gy = 100 * gate["c4_rate"]
        path.scatter(gx, gy, marker=mark,
                     s=16, facecolor="white", edgecolor=color, linewidth=.9, zorder=5)
        plateau = stage[-1, 1] / total * 100
        label = {"B": "Squawk", "C": "Catalog", "X": "Cat. + Sq.", "O": "MigGuard"}[arm]
        if arm == "C":
            # Annotate Catalog cleanly in open space left of its Mode B point
            path.annotate(label, (gx, gy), xytext=(-7, 0), textcoords="offset points",
                          ha="right", va="center", color=color, size=6.2)
        else:
            offset, align = {"B": ((-2, -10), "right"),
                             "X": ((12.5, -11.0), "right"), "O": ((6, -1), "left")}[arm]
            path.annotate(label, (stage[-1, 0], plateau), xytext=offset, textcoords="offset points",
                          ha=align, va="center" if arm == "O" else "baseline", color=color, size=6.3)
    path.annotate("Mode B: 95.6% vs. 94.3%", (695, 99.8), xytext=(4, 0), textcoords="offset points",
                  ha="left", va="center", color=GRAY, size=6.05)
    fig.text(.588, .869, "Lines: Mode A by repair budget   •   Open symbols: Mode B", color=GRAY, size=6.1)

    by_t0 = fig.add_axes([.763, .060, .218, .205])
    by_t0.set(xlim=(0, 1), ylim=(1.65, -.65), frame_on=False)
    by_t0.set_axis_off()
    for i, key in enumerate(("t0_C4", "t0_not_C4")):
        block = request_bins[key]
        pair_count = block["O"]["pairs"]
        label = "Already C4" if key == "t0_C4" else "Initially non-C4"
        by_t0.text(-.80, i, f"{label} ({pair_count})", ha="left", va="center", size=6.55)
        for j, arm in enumerate(("O", "X")):
            v = block[arm]["repair_requests"]
            bar_color = ARMS[arm][1]
            regression = block[arm].get("c4_lost_from_t0", 0)
            text = f"{v:,}" + (f" (+{regression} regressions)" if regression else "")
            by_t0.text(.015 if j == 0 else .39, i, text, va="center", ha="left", color=bar_color, size=6.55)
        by_t0.plot([-.80, 1], [i + .42, i + .42], color=HAIR, lw=.65, clip_on=False)
    fig.text(.586, .281, "Initial state", size=6.35, weight="bold")
    fig.text(.766, .281, "MigGuard", color=TEAL, size=6.35, weight="bold")
    fig.text(.848, .281, "Catalog + Squawk", color=BRICK, size=6.35, weight="bold")
    save(fig, "fig4_generators_pareto")


def comparable_pairs(scale, replay):
    trial_data = scale["oltp"]
    old = []
    for pair in replay["analysis"]["A"]["pairs"]:
        stats = [pair["metrics_by_class"][name].get("write_max_ms") for name in ("C3", "C4")]
        if all(stat and stat["n"] == 3 for stat in stats):
            old.append((pair["stratum"], *(stat["median"] for stat in stats)))
    by_arm = defaultdict(list)
    for trial in trial_data["trials"]:
        if (trial["cohort"] not in ("A", "B") or trial["ddl"]["error"] or not trial["row_count_matches"]
                or any(stats["non_lock_errors"] for stats in trial["windows"]["trial"]["requests"].values())):
            continue
        value = trial["windows"]["ddl"]["requests"]["write"]["max_ns"]
        if value is not None:
            by_arm[trial["cohort"], trial["op"], trial["arm"]].append(value / 1e6)
    pool = list(old)
    for cohort in ("A", "B"):
        for pair in trial_data["selection"][cohort]:
            samples = [by_arm[cohort, pair["op_id"], arm] for arm in ("comparison", "C4")]
            if all(len(values) == 3 for values in samples):
                pool.append((pair["stratum"], *(median(values) for values in samples)))
    n_selected = len(replay["analysis"]["A"]["pairs"]) + sum(len(trial_data["selection"][a]) for a in ("A", "B"))
    stats = scale["paired_tests"]["60_pooled"]["write_max_ms"]
    assert len(pool) == stats["n"], (len(pool), stats["n"])
    assert np.isclose(median(p[1] for p in pool), stats["comparison"]["median"])
    assert np.isclose(median(p[2] for p in pool), stats["C4"]["median"])
    return n_selected, pool, stats


def oltp(scale, replay):
    n_selected, pool, stats = comparable_pairs(scale, replay)
    fig = plt.figure(figsize=(7, 2.40))
    heading(fig, .013, .971, "a", "Paired OLTP at 1M rows")
    heading(fig, .382, .971, "b", "Lock timeout and retry")
    heading(fig, .754, .971, "c", "Lock convoy")
    ax = fig.add_axes([.078, .282, .263, .418])
    ax.set(xlim=(-.22, 1.22), yscale="log", ylabel="Max write latency (ms)")
    ax.set_xticks([0, 1], ["Comparator", "C4"])
    ax.set_yticks([1, 10, 100, 1000, 10000], ["1", "10", "100", "1k", "10k"])
    ax.yaxis.set_minor_locator(NullLocator())
    ax.grid(axis="y")
    for _, other, c4 in pool:
        loss = c4 > other
        ax.plot([0, 1], [other, c4], marker="." if loss else "", markersize=2,
                color=BRICK if loss else BLUE, ls="--" if loss else "-",
                lw=.65 if loss else .52, alpha=.58 if loss else .22)
    left, right = (stats[k]["median"] for k in ("comparison", "C4"))
    ax.plot([0, 1], [left, right], "o-", color=NAVY, ms=4.2, lw=1.75, mfc="white", zorder=5)
    slope_handles = [
        Line2D([], [], color=BLUE, ls="-", lw=.9, alpha=.65, label=f"{stats['wins']} wins"),
        Line2D([], [], color=BRICK, ls="--", lw=.8, alpha=.8, label=f"{stats['losses']} losses"),
        Line2D([], [], color=NAVY, ls="-", lw=1.5, marker="o", ms=3.2, mfc="white", label="median"),
    ]
    fig.legend(handles=slope_handles, bbox_to_anchor=(.013, .748), loc="center left", ncol=3,
               frameon=False, fontsize=6.0, handlelength=1.15, handletextpad=.3, columnspacing=.65)
    fig.text(.014, .868, f"{n_selected} pairs ({stats['n']} comparable)  •  sign test",
             size=6.45, color=GRAY)
    mantissa, exponent = f"{stats['tests']['sign_p']:.2e}".split("e")
    fig.text(.014, .812, rf"Median {left:,.1f} → {right:,.1f} ms  ($p={mantissa}\times10^{{{int(exponent)}}}$)",
             size=6.45, color=NAVY, weight="bold")
    at_pass = next(row for row in pool if row[0] == "at_pass_31pro")
    widen_regression = median(
        pair["metrics_by_class"]["C3"]["write_max_ms"]["median"]
        for pair in replay["analysis"]["A"]["pairs"]
        if pair["stratum"] == "tn" and "write_max_ms" in pair["metrics_by_class"]["C3"]
    )
    deadlock_trials = [t for t in scale["oltp"]["trials"] if t["cohort"] == "Deadlock" and t["arm"] == "comparison"]
    deadlock = sum(t["ddl"]["error"] == "40P01" for t in deadlock_trials)
    fig.text(.014, .052, f"AT_PASS  {at_pass[1]:.1f} → {at_pass[2]:.1f} ms\n"
             f"Type Widen FP regression median {widen_regression / 1000:.1f} s\n"
             f"Const. default deadlock  {deadlock}/{len(deadlock_trials)} comparator trials (40P01)",
             color=GRAY, size=6.3, linespacing=1.30)

    fact = {(x["layer"], x["arm"], x["regime"]): x for x in scale["factorials"]}
    raw = [x for x in scale["oltp"]["trials"] if x["cohort"] == "Factorial"]
    def row_unit(layer):
        rows = {r["rows"] for r in raw if r["layer"] == layer}
        assert len(rows) == 1
        return f"{rows.pop()/1e6:g}M rows"

    table = fig.add_axes([.374, .248, .348, .612], xlim=(0, 1), ylim=(-.11, 1.04), frame_on=False)
    table.set_axis_off()
    table.text(.0, 1.02, "Median max write latency (ms)", color=GRAY, size=6.5)
    columns = [.38, .63, .88]
    regimes = ["no_timeout", "lock_timeout_retry", "selective_attach"]
    for xpos, label in zip(columns, ["None", "Global\nretry", "Attach-only\nretry"]):
        table.text(xpos, .86, label, ha="center", va="center", color=GRAY, size=6.4, linespacing=1.05)
    for i, layer in enumerate(("snn", "uui")):
        top = .705 - i * .447
        table.text(0, top, f"{LAYER_NAMES[layer]} / {row_unit(layer)}", color=NAVY, weight="bold", size=6.75, va="center")
        table.plot([0, .99], [top - .050, top - .050], color=HAIR, lw=.63)
        for j, arm in enumerate(("C3", "C4")):
            y = top - .145 - j * .133
            table.text(.055, y, arm, size=6.65, va="center", color=NAVY, weight="bold")
            for xpos, regime in zip(columns, regimes):
                v = fact.get((layer, arm, regime))
                if v is None:
                    table.text(xpos, y, "—", ha="center", va="center", color=GRAY, size=6.4)
                    continue
                ms = v["write_max_median_ms"]
                value = f"{ms:,.1f}" if ms < 200 else f"{ms:,.0f}"
                is_invalid = v.get("invalid_attempt_trials", 0) > 0
                is_attach_uui = layer == "uui" and arm == "C4" and regime == "selective_attach"
                safe_win = arm == "C4" and regime != "no_timeout" and not is_invalid and not is_attach_uui
                if is_invalid:
                    bg, fg, wt = "#fbeaea", BRICK, "bold"
                elif safe_win:
                    bg, fg, wt = "#eaf4ef", TEAL, "bold"
                elif is_attach_uui:
                    bg, fg, wt = "#e7eff5", NAVY, "bold"
                else:
                    bg, fg, wt = PALE, INK, "normal"
                display = f"{value}*" if is_invalid else value
                table.add_patch(plt.Rectangle((xpos - .104, y - .052), .208, .104, color=bg, lw=0))
                table.text(xpos, y, display, ha="center", va="center", size=7.0, weight=wt, color=fg)
    global_try, local_try = (fact["uui", "C4", regime] for regime in regimes[1:])
    g_bad, l_bad = (v["invalid_attempt_trials"] for v in (global_try, local_try))
    uui_sel_lwait = median(
        t["windows"]["ddl"]["locks"]["max_age_ns_by_kind"].get("relation", 0) / 1e6
        for t in raw if t["layer"] == "uui" and t["arm"] == "C4" and t["regime"] == "selective_attach"
    )
    uui_c3_lwait = median(
        t["windows"]["ddl"]["locks"]["max_age_ns_by_kind"].get("relation", 0) / 1e6
        for t in raw if t["layer"] == "uui" and t["arm"] == "C3" and t["regime"] == "lock_timeout_retry"
    )
    fig.text(.374, .160, f"*CIC INVALID: Global {g_bad}/{global_try['trials']}  •  Attach-only {l_bad}/{local_try['trials']}",
             color=BRICK, size=6.3)
    fig.text(.374, .052, f"Attach-only lock wait {uui_sel_lwait:.1f} vs. {uui_c3_lwait:.1f} ms (C3);\n"
             f"840 ms write_max incl. concurrent index I/O.",
             color=GRAY, size=6.0, linespacing=1.28)

    convoys = scale["convoys"]
    trials = [r for r in scale["oltp"]["trials"] if r["cohort"] == "Convoy"]
    high_clients = trials[0]["reader_clients"], trials[0]["writer_clients"]
    low_key = next(k for k in convoys[0] if re.fullmatch(r"\d+R\d+W", k))
    low = tuple(map(int, re.findall(r"\d+", low_key)))
    order = ["cd", "snn", "ci", "tn"]
    by_layer = {c["layer"]: c for c in convoys}
    short_names = {"cd": "Const. def.", "snn": "SET NOT NULL", "ci": "CREATE IDX", "tn": "Type widen"}
    comp_vals = [by_layer[k]["comparison"]["max_waiting_connections"]["median"] for k in order]
    c4_vals = [by_layer[k]["C4"]["max_waiting_connections"]["median"] for k in order]
    low_max = max(by_layer[k][low_key]["comparison"]["max_waiting_connections"]["median"] for k in order)
    high_max = max(comp_vals)

    convoy = fig.add_axes([.842, .282, .142, .456])
    ys = np.arange(len(order))
    h = 0.34
    convoy.barh(ys - h / 2, comp_vals, height=h, color=BLUE, label="Comparator (C3)")
    convoy.barh(ys + h / 2, c4_vals, height=h, color=TEAL, label="C4")
    for y_i, (cv, c4v) in enumerate(zip(comp_vals, c4_vals)):
        convoy.text(cv + .7, y_i - h / 2, f"{cv:g}", va="center", ha="left", color=BLUE, size=6.3, weight="bold")
        convoy.text(c4v + .7, y_i + h / 2, f"{c4v:g}", va="center", ha="left", color=TEAL, size=6.3, weight="bold")
    convoy.set_yticks(ys, [short_names[k] for k in order], fontsize=6.3)
    convoy.invert_yaxis()
    convoy.set_xlim(0, max(comp_vals) * 1.24)
    convoy.set_xticks([0, 12, 24])
    convoy.set_xlabel("Peak waiting sessions", fontsize=6.4)
    convoy.tick_params(axis="y", length=0, pad=3)
    convoy.grid(axis="x")
    bar_handles = [
        Line2D([], [], color=BLUE, lw=4.5, label="Comparator (C3)"),
        Line2D([], [], color=TEAL, lw=4.5, label="C4"),
    ]
    fig.legend(handles=bar_handles, bbox_to_anchor=(.752, .812), loc="center left", ncol=2,
               frameon=False, fontsize=6.1, handlelength=.7, handletextpad=.5, columnspacing=.9)
    fig.text(.754, .868, f"At {high_clients[0]}R+{high_clients[1]}W concurrency", size=6.45, color=GRAY)
    fig.text(.754, .054, f"Peak ({low[0]}R+{low[1]}W → {high_clients[0]}R+{high_clients[1]}W):\n"
             f"{low_max:g} → {high_max:g} waiting sessions", color=NAVY,
             weight="bold", size=6.25, linespacing=1.28)
    save(fig, "fig5_oltp_locktimeout")


def main():
    (FIGURES / "preview").mkdir(parents=True, exist_ok=True)
    checkers = load("p0_2_checkers")
    deep = load("p0_3_deep_stats")
    replay = load("p1_4_oltp_replay")
    audit = load("r2_a_reconcile")
    baselines = load("r2_b_results")
    scale = load("r2_c_scale_oltp")
    kernel_necessity = load("r2_d_kernel_necessity")
    deterministic = load("p0_1_deterministic")
    architecture(checkers, audit, baselines, scale, kernel_necessity)
    scale_invariance(scale, replay)
    checker_heatmap(baselines, checkers, audit)
    generators(audit, baselines, deterministic, deep)
    oltp(scale, replay)


if __name__ == "__main__":
    main()
