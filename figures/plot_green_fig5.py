"""Paired OLTP replay and two controlled experiments, at final double-column size."""
import argparse
import json
from math import isclose
from pathlib import Path
from statistics import median

from plot_all import EVAL, Plate, DASH, BLACK, INK, NAVY, OCHRE, OCHRE_TEXT, RED, SLATE, TEAL, WHITE, LIGHT_SLATE, PALE
from matplotlib.ticker import NullLocator

TOP, BOTTOM = 40, 138.5
REGIMES = ("no_timeout", "lock_timeout_retry", "selective_attach")
GROUP_WIDTH = 81.5
METRIC, REPAIR = "write_max_ms", "migguard_repair"


IDENTICAL = dict(color=LIGHT_SLATE, lw=.45)
DISTINCT = dict(color=INK, lw=.8, ls=(0, (3, 1.5)))


def no_trial(p, x, y):
    p.line([(x - 3, y), (x + 3, y)], SLATE, .8)


def legend(p):
    for x, color, label in [(230, RED, "C3 comparator"), (304, TEAL, "C4"),
                            (340, OCHRE, "C4 invalid CIC"), (410, None, "No trial")]:
        if color:
            p.box(x - 3, 21.5, x + 3, 27.5, INK, color, .55)
        else:
            no_trial(p, x, 24.5)
        p.text(x + 6.5, 24.5, label, 7.5, align="left")


def log_axes(p, left, right, low, high, ticks, ylabel, bottom=BOTTOM):
    ax = p.axes(left, TOP, right, bottom)
    ax.set(yscale="log", ylim=(low, high))
    ax.set_yticks(ticks, [f"{x/1000:g}k" if x >= 1000 else f"{x:g}" for x in ticks])
    ax.yaxis.set_minor_locator(NullLocator())
    ax.set_ylabel(ylabel, labelpad=2.3)
    ax.grid(axis="y", zorder=0)
    return ax


def paired(p, replay):
    assert replay["method"]["primary_metric"] == METRIC
    assert replay["method"]["primary_window"] == "ddl"
    assert set(replay["ddl_error_audit"]["client_error_diagnoses"]) == {"B059"}
    rows = replay["design"]["rows"]
    p.title(82, 7, f"(a)  {rows/1e6:g}M-Row Paired OLTP Replay", 7.9)
    ax = log_axes(p, 28.5, 163.5, .5, 50000, [1, 10, 100, 1000, 10000],
                  "Max write latency (ms)")
    ax.set_xlim(0, 135)
    ax.axvline(67.5, color="#929ba3", lw=.65, ls=DASH)
    ticks = []
    for i, (key, label, color) in enumerate([("A", "Hazard", INK), ("B", "Quota pairs", INK)]):
        cohort = replay["cohorts"][key]
        stats = cohort["metrics"][METRIC]
        pairs = [r for r in replay["pair_medians"] if r["cohort"] == key]
        assert len(pairs) == stats["n"] == cohort["completed"]
        xs = [11 + i * 67.5, 47.5 + i * 67.5]
        ticks.extend(xs)
        values = []
        if key == "B":
            identical = [pair for pair in pairs if pair["sql_byte_identical"] is True]
            distinct = [pair for pair in pairs if pair["sql_byte_identical"] is False]
            assert (len(identical), len(distinct), len(pairs)) == (46, 14, 60)
            pairs = identical + distinct
        for pair in pairs:
            data = pair["window_medians"]["ddl"]
            ys = (data[pair["comparator_arm"]][METRIC], data[REPAIR][METRIC])
            assert ax.get_ylim()[0] < min(ys) <= max(ys) < ax.get_ylim()[1]
            values.append(ys)
            if key == "A":
                ax.plot(xs, ys, lw=.55, color=SLATE, alpha=.4, zorder=2)
            else:
                ax.plot(xs, ys, **(IDENTICAL if pair["sql_byte_identical"] else DISTINCT))

        # Keep the two arm medians distinct from the median of the paired ratios.
        medians = [stats[arm]["median"] for arm in ("comparator", REPAIR)]
        assert medians == [median(v) for v in zip(*values)]
        # B is bimodal. Its marginal medians obscure the near-parity paired ratio.
        if key == "A":
            for x, m, c in zip(xs, medians, (RED, TEAL)):
                ax.plot(x, m, ls="none", marker="o", ms=4.65, mew=1.2, mec=c, mfc=WHITE, zorder=5)
        speedup = stats["paired_median_speedup"]
        wins, losses = stats["wins"], stats["losses"]
        assert isclose(median(a / b for a, b in values), speedup)
        assert sum(a > b for a, b in values) == wins
        assert sum(a < b for a, b in values) == losses
        assert stats["ties"] == 0
        center = 28.5 + 33.75 + i * 67.5
        p.text(center, 19, f"{label}, n = {len(pairs)}", 7.3)
        p.text(center, 29.3, f"{key}: {speedup:.2f}× ({wins}/{losses})", 7.55, color, bold=True)
        p.line([(center - 30, 38), (center - 30, 35.6),
                (center + 30, 35.6), (center + 30, 38)], color, .65)
    ax.set_xticks(ticks, ["Comp.", "Mech-LLM"] * 2)
    p.page.plot(6, 155.5, "o", ms=4, mew=1, mfc=WHITE, mec=INK)
    p.text(11, 155.5, "A median", 7.15, align="left")
    p.text(51, 155.5, "A/B: Paired speedup (wins/losses)", 7.15, align="left")
    p.text(4, 164.2, "B", 7.1, INK, bold=True, align="left")
    for x, style, label in [(14, IDENTICAL, f"Identical SQL ({len(identical)})"),
                            (94, DISTINCT, f"Distinct SQL ({len(distinct)})")]:
        p.page.plot([x, x + 12], [164.2, 164.2], **style)
        p.text(x + 15, 164.2, label, 7.1, align="left")


def factorials(scale):
    """Compare every plotted summary to the raw long-reader trials."""
    raw = [r for r in scale["oltp"]["trials"] if r["cohort"] == "Factorial"]
    sizes = {}
    for layer in ("snn", "uui"):
        counts = {r["rows"] for r in raw if r["layer"] == layer}
        assert len(counts) == 1
        sizes[layer] = counts.pop()
    keys = ("layer", "control_variant", "regime")
    fact = {}
    for cell in scale["factorials"]:
        key = tuple(cell[k] for k in keys)
        trials = [r for r in raw if tuple(r[k] for k in keys) == key]
        assert key not in fact and len(trials) == cell["trials"]
        ms = median(r["windows"]["ddl"]["requests"]["write"]["max_ns"] for r in trials) / 1e6
        assert isclose(ms, cell["write_max_median_ms"])
        assert sum(r["invalid_cic_attempts"] > 0 for r in trials) == cell["invalid_attempt_trials"]
        fact[key] = cell
    global_try, local_try = (fact["uui", "C4", r] for r in REGIMES[1:])
    assert global_try["invalid_final_trials"] == local_try["invalid_final_trials"] == 0
    assert global_try["invalid_attempt_trials"] == global_try["trials"]
    assert local_try["invalid_attempt_trials"] == 0
    return sizes, fact


def compact(ms):
    if ms >= 1000:
        return f"{ms/1000:.1f}k"
    return f"{ms:.1f}" if ms < 100 else f"{ms:.0f}"


def retries(p, scale):
    sizes, fact = factorials(scale)
    p.title(264.5, 7, "(b)  Lock Timeout & Retry (Long Reader)", 7.9)
    ax = log_axes(p, 196, 359, 50, 16000, [100, 300, 1000, 3000, 10000],
                  "Median max write latency (ms)", bottom=128)
    # Give the two fully populated groups room for their paired numeric labels.
    centers = (15.5, 44.5, 69.5)
    ax.set_xlim(0, 2 * GROUP_WIDTH)
    ax.axvline(GROUP_WIDTH, color="#929ba3", lw=.65, ls=DASH)
    ax.set_xticks([])
    p.box(196, 129, 359, 138, "none", PALE)
    absent = set()
    for i, (layer, label) in enumerate([("snn", "SET NOT NULL"), ("uui", "ADD UNIQUE")]):
        center = 196 + (i + .5) * GROUP_WIDTH
        p.line([(center - 38, 154), (center + 38, 154)], INK, .55)
        p.text(center, 161.7, f"{label} ({sizes[layer]/1e6:g}M)", 7.3, BLACK, bold=True)
        for j, regime in enumerate(REGIMES):
            group = i * GROUP_WIDTH + centers[j]
            p.text(196 + group, 146, ("None", "Global", "Attach")[j], 7.1)
            for arm, delta, color in [("C3", -6.5, RED), ("C4", 6.5, TEAL)]:
                x = group + delta
                cell = fact.get((layer, arm, regime))
                if cell is None:
                    # Never draw an unobserved arm as a zero-latency bar.
                    absent.add((layer, arm, regime))
                    no_trial(p, 196 + x, 133.5)
                    continue
                ms = cell["write_max_median_ms"]
                invalid = cell["invalid_attempt_trials"]
                if invalid:
                    color = OCHRE
                floor = ax.get_ylim()[0]
                ax.bar(x, ms - floor, bottom=floor, width=10.6, fc=color,
                       edgecolor=INK, lw=.6, zorder=2)
                label_text = compact(ms) + ("*" if invalid else "")
                dx = -.8 if arm == "C3" else (1.7, 1.5 if invalid else 3.5, -.6)[j]
                ax.annotate(label_text, (x, ms), xytext=(dx, 2.1),
                            textcoords="offset points", ha="center", va="bottom",
                            color=OCHRE_TEXT if invalid else INK, weight="bold" if invalid else "normal",
                            bbox=dict(fc=WHITE, ec="none", pad=.1), size=7.05, zorder=5)
    assert absent == {("snn", "C3", REGIMES[2]), ("snn", "C4", REGIMES[2]),
                      ("uui", "C3", REGIMES[2])}
    assert len(absent) == 3 and len(ax.patches) == 9


def convoy(p, scale):
    trials = [t for t in scale["oltp"]["trials"] if t["cohort"] == "Convoy"]
    clients = {(r["reader_clients"], r["writer_clients"]) for r in trials}
    assert len(clients) == 1
    readers, writers = clients.pop()
    p.title(432, 7, f"(c)  {readers+writers}-Client Lock Convoy ({readers}R+{writers}W)", 7.9)
    ax = p.axes(421, TOP, 501, BOTTOM)
    ax.set(xlim=(0, 29), ylim=(3.5, -.5))
    ax.set_xticks([0, 6, 12, 18, 24])
    ax.grid(axis="x", zorder=0)
    layers = {"cd": "Const Default", "snn": "SET NOT NULL",
              "ci": "CREATE INDEX", "tn": "Type Widen"}
    ax.set_yticks(range(4), list(layers.values()))
    ax.tick_params(axis="y", pad=2.4)
    by_layer = {c["layer"]: c for c in scale["convoys"]}
    metric = "max_waiting_connections"
    for i, layer in enumerate(layers):
        for delta, arm, color in [(-.174, "comparison", RED), (.174, "C4", TEAL)]:
            n = by_layer[layer][arm][metric]["median"]
            assert n == median(t["windows"]["ddl"]["locks"][metric] for t in trials
                               if t["layer"] == layer and t["control_variant"] == arm)
            if n:
                ax.barh(i + delta, n, height=.292, color=color, ec=INK, lw=.6)
            if n == 24:
                y = p.page.transData.inverted().transform(ax.transData.transform((n, i + delta)))[1]
                p.text(498, y, f"{n:g}", 7.5, color, bold=True, align="right")
            else:
                ax.text(n + .85, i + delta, f"{n:g}", size=7.5, color=color, weight="bold",
                        va="center", ha="left")
    p.text(503, 161.7, "Median peak waiting sessions", 7.6, BLACK, align="right")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oltp-analysis", type=Path, required=True)
    parser.add_argument("--controlled-results", type=Path,
                        default=EVAL / "r2_c_scale_oltp.json")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    replay = json.loads(args.oltp_analysis.read_bytes())
    scale = json.loads(args.controlled_results.read_bytes())
    p = Plate()
    legend(p)
    paired(p, replay)
    retries(p, scale)
    convoy(p, scale)
    p.save("fig5_oltp_locktimeout", args.output_dir)


if __name__ == "__main__":
    main()
