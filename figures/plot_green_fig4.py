"""Render the Green generator/repair panel using sealed operation-level results."""
import argparse
import json
from pathlib import Path

from plot_all import Plate, BLACK, EVAL, FIGURES, INK, NAVY, OCHRE, OCHRE_TEXT, SLATE, TEAL, WHITE
from matplotlib.lines import Line2D
from matplotlib.transforms import ScaledTranslation
import numpy as np


ARMS = {
    "default": ("Default", INK, "o"),
    "zero_dt_prompt": ("Zero-DT Prompt", INK, "o"),
    "zero_dt_protocol": ("Zero-DT + Protocol†", INK, "o"),
    "squawk_k3": ("Squawk", SLATE, "v"),
    "catalog_only": ("Catalog-Only", OCHRE, "s"),
    "catalog_squawk": ("Catalog + Squawk", NAVY, "D"),
    "migguard_repair": ("Mech-LLM", TEAL, "^"),
}
REPAIR_ARMS = ("squawk_k3", "catalog_only", "catalog_squawk", "migguard_repair")
PEERS = ("migguard_repair", "catalog_squawk")


def load(directory, name):
    return json.loads((directory / name).read_text(encoding="utf-8-sig"))


def generator_measurements(analysis_dir):
    archive = load(analysis_dir, "green_holdout_260_scores_compact.json")
    analysis = load(analysis_dir, "green_holdout_260_analysis.json")
    deterministic = load(analysis_dir, "p0_1_deterministic.json")["holdout_outcomes"]
    assert archive["snapshot_utc"] == analysis["snapshot_utc"]
    ops, models = archive["holdout_ids"], archive["models"]
    assert len(set(ops)) == len(deterministic) == analysis["registered_ops"] == 260
    assert len(set(models)) == 5 and tuple(archive["arms"]) == tuple(ARMS)
    native = np.asarray([archive["gates"][op]["native_d_c4"] for op in ops])
    cascade = np.asarray([archive["gates"][op]["deterministic_cascade_c4"] for op in ops])
    assert native.sum() == analysis["methodology"]["deterministic_native_passes"] == 124
    assert cascade.sum() == analysis["methodology"]["deterministic_cascade_passes"] == 245
    assert np.all(~native | cascade)
    assert np.array_equal(native, [deterministic[op]["native_orm"] for op in ops])
    assert np.array_equal(cascade, [deterministic[op]["ast_rules_v2_gated"] for op in ops])
    residual = ~cascade
    boot = analysis["methodology"]["bootstrap"]
    rng = np.random.default_rng(boot["seed"])
    draws = rng.integers(len(ops), size=(boot["draws"], len(ops)))

    def points(clusters, sample=draws):
        activity = np.asarray(clusters, dtype=float) * 100
        return activity.mean(), np.percentile(activity[sample].mean(axis=1), [2.5, 97.5])

    def baseline(field):
        return points([deterministic[op][field] for op in ops])

    matrix = [
        ("Native ORM", (points(native), None, None)),
        ("pg-schema-diff 1.0.9", (baseline("pg_schema_diff_strict"), baseline("pg_schema_diff_gated"), None)),
        ("AST-Rules", (baseline("ast_rules_v2_raw"), points(cascade), None)),
        ("Django ZDM", (baseline("django_zdm"), None, None)),
    ]
    pooled = analysis["pooled"]["registered_models"]
    routes = (pooled["mode_a"]["arms"], pooled["mode_b"]["arms"],
              analysis["residual_ast_v2"]["arms"], pooled["cascade"]["arms"])
    tracks, paired = {}, {}
    for arm, (label, _, _) in ARMS.items():
        registered = [m for m in models if arm in archive["scores"][m]]
        assert len(registered) == (4 if arm == "zero_dt_protocol" else 5)
        by_op = [[archive["scores"][m][arm].get(op) for m in registered] for op in ops]
        final = np.array([[bool(row and row["final"]["class"] == "C4") for row in column]
                          for column in by_op])
        gated = np.where(native[:, None], True, final)
        cascaded = np.where(cascade[:, None], True, final)
        values = (final, gated, final[residual], cascaded)
        stats = [route[arm] for route in routes]
        for route, published in zip(values, stats, strict=True):
            assert (int(route.sum()), route.size) == (published["c4"], published["n"]), arm
        intervals = [(float(route.mean()) * 100,
                      np.asarray(published["c4_op_cluster_bootstrap95"]) * 100)
                     for route, published in zip(values, stats, strict=True)]
        matrix.append((label, intervals[:3]))
        if arm == "catalog_squawk":
            peer_cascade = intervals[3][0]
        if arm == "migguard_repair":
            assert np.isclose(intervals[3][0], peer_cascade)
            cascade_point = intervals[3]
        if arm not in REPAIR_ARMS:
            continue
        def stage(row, k):
            return row["by_k"][k] if row else {"class": "C_MISSING"}

        tracks[arm] = np.array([
            (sum(stage(row, k).get("requests", 0) for column in by_op for row in column),
             sum(stage(row, k)["class"] == "C4" for column in by_op for row in column))
            for k in range(4)
        ])
        assert list(tracks[arm][-1]) == [stats[0]["repair_requests"], stats[0]["c4"]], arm
        requests = sum(row["final"].get("requests", 0)
                       for is_native, column in zip(native, by_op, strict=True)
                       if not is_native for row in column if row)
        assert requests == stats[1]["repair_requests"], arm
        if arm in PEERS:
            paired[arm] = [row for column in by_op for row in column]

    matrix.append(("Cascade (both loops)", (None, cascade_point, None)))
    bins = {True: [], False: []}
    for left, right in zip(*(paired[arm] for arm in PEERS), strict=True):
        if any(row is None or row["terminal_error"] for row in (left, right)):
            continue
        c4 = left["by_k"][0]["class"] == "C4"
        assert c4 == (right["by_k"][0]["class"] == "C4"), "Mismatch in paired initial C4"
        bins[c4].append((left["final"], right["final"]))
    assert sum(map(len, bins.values())) == 1299
    return matrix, tracks, routes[1], int(residual.sum()), bins


def accuracy(p, matrix, hard_n):
    """Overview and linear detail share row positions and the full original CIs."""
    p.title(128, 7, "(a)  C4 Accuracy by Generator and Gate")
    overview = p.axes(88, 33, 190, 162)
    detail = p.axes(199, 33, 256, 162)
    positions = np.arange(len(matrix), dtype=float)
    positions[4:] += .32
    positions[-1] += .42
    overview.set(xlim=(-5, 105), xlabel="C4 outcomes (%)")
    overview.set_xticks([0, 25, 50, 75, 100])
    overview.set_yticks(positions, [name for name, _ in matrix])
    overview.tick_params(axis="y", pad=3, labelsize=7.45)
    # The 86.15% pg-schema-diff estimate has a lower bound of 81.92%.
    detail.set(xlim=(81, 102), xlabel="≥85% detail", yticks=[])
    detail.set_xticks([85, 90, 95, 100])
    for ax in (overview, detail):
        ax.set_ylim(positions[-1] + .6, -.55)
        ax.grid(axis="x", zorder=0)
        for y in (positions[3] + .51, positions[-1] - .56):
            ax.axhline(y, color="#a2abb1", lw=.55, ls=(0, (3, 2)), zorder=1)
        for i in (0, 1, 2, 4, 5, 6, 7, 8, 9):
            ax.axhline(positions[i] + .5, color="#d8dde2", lw=.5, zorder=0)

    series = [(INK, "o", "Mode A"), (INK, "O", "Mode B"),
              (INK, "P", f"{hard_n}-op residual")]
    cascade = (INK, "*", "Cascade")
    lanes = {1: (0,), 2: (-.2, .2), 3: (-.3, 0, .3)}
    row_color = {name: c for name, c, _ in ARMS.values()}
    sizes = {"o": 2.4, "O": 2.4, "P": 2.6, "*": 4.8}

    def symbol(color, mark):
        return dict(ls="none", marker=mark.lower() if mark == "O" else mark, color=color, ms=sizes[mark],
                    mew=.7 if mark == "O" else .3, mec=color, mfc=WHITE if mark == "O" else color)

    for y, (name, results) in zip(positions, matrix, strict=True):
        available = [(series[i], r) for i, r in enumerate(results) if r is not None]
        for dy, (style, (middle, (lo, hi))) in zip(lanes[len(available)], available, strict=True):
            _, mark, _ = cascade if y == positions[-1] else style
            color = row_color.get(name, INK)
            for ax in (overview, detail):
                if ax is detail:
                    if middle < 85:
                        continue
                    floor = 81 if name == "pg-schema-diff 1.0.9" else 84
                    assert floor < lo <= middle <= hi < 102, (name, lo, middle, hi)
                ax.errorbar(middle, y + dy, xerr=[[middle-lo], [hi-middle]], fmt="none",
                            ecolor=color, capsize=.8, capthick=.65, lw=.8, zorder=2)
                ax.plot(middle, y + dy, **symbol(color, mark), zorder=3)
            if (mark == "P" and name in ("Default", "Catalog + Squawk", "Mech-LLM")) or mark == "*":
                overview.annotate(f"{middle:.1f}" if middle else "0", (lo, y + dy),
                                  xytext=(-4 if middle else 4, 0), textcoords="offset points",
                                  size=7.2, color=color,
                                  weight="bold", va="center", ha="right" if middle else "left")
    handles = [Line2D([], [], label=label, **symbol(color, mark))
               for color, mark, label in [*series, cascade]]
    p.fig.legend(handles=handles, bbox_to_anchor=(128/p.width, 1 - 21.5/p.height), loc="center",
                 frameon=False, ncol=4, fontsize=7.5, handletextpad=.3,
                 handlelength=1, columnspacing=1.65)
    p.text(128, 195, "95% cluster CIs by operation. † Four models, otherwise five.", 7.15)


def trajectories(p, tracks, gates):
    p.title(382, 7, "(b)  Mode A Repair Request Trajectories")
    p.text(382, 21.5, "Mode A by budget (filled, k = 0–3)     Mode B (open)", 7.5)
    path = p.axes(293, 30.5, 495, 114)
    path.set(xlabel="Repair requests", ylabel="C4 (%)", xlim=(-90, 1525), ylim=(65, 105))
    path.set_xticks([0, 500, 1000, 1500])
    path.set_yticks([70, 80, 90, 100])
    path.grid(axis="y", zorder=0)

    def shifted(dx):
        return path.transData + ScaledTranslation(dx / 72, 0, p.fig.dpi_scale_trans)

    starts = (-7.5, -2.5, 2.5, 7.5)
    mode_b = {"migguard_repair": -4, "catalog_squawk": 4}
    offsets = {
        "squawk_k3": ((6, -1), "left"),
        "catalog_only": ((5, -10), "left"),
        "catalog_squawk": ((0, -9), "center"),
        "migguard_repair": ((6, 1), "left"),
    }
    peer_x = {}
    for i, (arm, stage) in enumerate(tracks.items()):
        name, color, mark = ARMS[arm]
        gate = gates[arm]
        yy = stage[:, 1] / gate["n"] * 100
        path.plot(stage[:, 0], yy, lw=1.05, color=color, ls=("--", ":", "-.", "-")[i])
        for part, dx in ((slice(0, 1), starts[i]), (slice(1, None), 0)):
            path.plot(stage[part, 0], yy[part], transform=shifted(dx), ls="none",
                      marker=mark, ms=3.1, color=color, mec=INK, mew=.5, zorder=4)
        gx, gy = gate["repair_requests"], 100 * gate["c4_rate"]
        transform = shifted(mode_b.get(arm, 0))
        path.plot(gx, gy, transform=transform, ls="none", marker=mark, ms=4.1,
                  mfc=WHITE, mec=color, mew=1, zorder=5)
        if arm in PEERS:
            peer_x[arm] = transform.transform((gx, gy))[0]
            left = arm == "migguard_repair"
            path.annotate(f"{gy:.1f}%", (gx, gy), xycoords=transform,
                          xytext=(-5 if left else 5, 3), textcoords="offset points",
                          va="center", ha="right" if left else "left", size=7.2, color=color)
        offset, align = offsets[arm]
        label_text = name + (f" ({stage[-1, 0]:,})" if arm in PEERS else "")
        path.annotate(label_text, (stage[-1, 0], yy[-1]), xytext=offset,
                      textcoords="offset points", ha=align, va="center",
                      color=color if color != OCHRE else OCHRE_TEXT, size=7.35, weight="bold")
    assert [gates[arm]["repair_requests"] for arm in PEERS] == [324, 325]
    assert peer_x[PEERS[0]] < peer_x[PEERS[1]]


def requests_table(p, bins):
    for y, width in ((145, 1.1), (159, .5), (187, 1.1)):
        p.line([(265, y), (500, y)], BLACK, width)
    p.text(268, 152, "Initial state", 7.55, BLACK, align="left", bold=True)
    columns = (383, 459)
    for x, arm in zip(columns, PEERS):
        p.text(x, 152, ARMS[arm][0], 7.55, BLACK, bold=True)
    for i, (is_c4, pairs) in enumerate(bins.items()):
        y = 166.4 + 13.35 * i
        label = "Already C4" if is_c4 else "Initially non-C4"
        p.text(268, y, f"{label} ({len(pairs)})", 7.6, align="left")
        for j, x in enumerate(columns):
            rows = [pair[j] for pair in pairs]
            requests = sum(row.get("requests", 0) for row in rows)
            regressions = sum(row["class"] != "C4" for row in rows) if is_c4 else 0
            value = f"{requests:,}" + (f" (+{regressions} lost)" if regressions else "")
            p.text(x, y, value, 7.6)
    p.text(382, 195, "Paired drafts only. Nearby markers are offset.", 7.15)


def generators(analysis_dir, output_dir):
    matrix, tracks, gates, hard_n, bins = generator_measurements(analysis_dir)
    p = Plate(7, 2.8)
    accuracy(p, matrix, hard_n)
    trajectories(p, tracks, gates)
    requests_table(p, bins)
    p.save("fig4_generators_pareto", output_dir)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-dir", type=Path, default=EVAL)
    parser.add_argument("--output-dir", type=Path, default=FIGURES)
    args = parser.parse_args()
    generators(args.analysis_dir, args.output_dir)


if __name__ == "__main__":
    main()
