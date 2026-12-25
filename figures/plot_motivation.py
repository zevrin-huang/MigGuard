"""A schematic of lock blocking, with controlled DDL medians from replay C."""
import argparse
import json
from pathlib import Path

from plot_all import Plate, BLACK, INK, NAVY, PALE, RED, RED_SOFT, RED_TINT, SLATE, TEAL, TEAL_TINT


def timeline(p, times):
    p.title(119.88, 6.7, "(a)  Why combined ALTER TABLE stalls OLTP")
    p.text(3, 19.1, "Combined ALTER", 7.65, bold=True, align="left")
    p.text(76, 19.1, "SET NOT NULL, DROP CONSTRAINT c_nn", 7.55, align="left")

    # Successive passes of one command. Widths show ordering, not a time scale.
    p.box(3, 26, 85, 47.5, INK, PALE)
    p.text(44, 32.2, "AT_PASS_DROP", 7.5, bold=True)
    p.text(44, 41.4, "Pass 0 · drop CHECK", 7.25)
    p.box(85, 26, 231, 47.5, RED, RED_SOFT, .8)
    p.text(158, 32.2, "AccessExclusiveLock · full scan", 7.8, RED, bold=True)
    p.text(158, 41.4, f"Scan: {times[100_000]:.1f} ms (100K) → {times[5_000_000]:.1f} ms (5M)",
           7.1, INK)
    end = 236.75
    arrivals = range(93, 231, 16)
    p.arrow([(3, 48), (end, 48)])
    p.text(3, 54.6, "stalled writes", 7.4, RED, align="left")
    p.line([(85, 59.5), (231, 59.5)], SLATE, .55)
    for x in arrivals:
        p.arrow([(x, 59.5), (x, 50.3)], RED, .68, (0, (1.8, 1)), head=3)
        p.line([(x - 2.5, 50.3), (x + 2.5, 50.3)], RED, .7)

    p.text(3, 68, "Separate stmts", 7.65, bold=True, align="left")
    p.text(98, 68, "SET NOT NULL", 7.45, TEAL, bold=True)
    p.arrow([(133, 68), (151, 68)], TEAL)
    p.text(194, 68, "DROP CONSTRAINT", 7.45, TEAL, bold=True)
    p.text(3, 77.5, "proof intact", 7.35, align="left")
    p.line([(67, 77.5), (120, 77.5)], BLACK)
    p.arrow([(172, 77.5), (end, 77.5)])
    for x in (98, 194):
        p.line([(x, 73.5), (x, 81.5)], TEAL, 2.35)
    p.text(146, 77.5, "metadata only", 7.15, TEAL)
    p.text(3, 87.5, "no full scan", 7.4, TEAL, align="left")
    p.line([(85, 87.5), (231, 87.5)], SLATE, .55)
    for x in arrivals:
        p.arrow([(x, 90.8), (x, 83.5)], TEAL, .8, head=3)


def worked_trace(p):
    p.line([(3, 95), (236.75, 95)], SLATE, .5)
    p.title(119.88, 100.7, "(b)  Worked MigOracle trace (8-row fixture)")
    p.text(119.88, 110.4, "ALTER TABLE t ALTER c SET NOT NULL, DROP CONSTRAINT c_nn;", 7.15)
    p.box(3, 115.4, 236.75, 125.9, "none", RED_TINT)
    p.text(8, 120.65, "M  ·  MigObs", 7.55, RED, bold=True, align="left")
    p.text(61, 120.65, "E5=1 scan,  allowance 0", 7.55, align="left")
    p.text(231, 120.65, "→  C3 avoidable", 8, RED, bold=True, align="right")

    p.text(8, 131.7, "Feedback", 7.6, NAVY, bold=True, align="left")
    p.text(8, 140.6, "(CSEF)", 7.3, NAVY, align="left")
    p.text(61, 131.7, "[AVOIDABLE_LOCK_SCAN]  E5: split", 7.4, NAVY, bold=True, align="left")
    p.text(61, 140.6, "SET NOT NULL and DROP CONSTRAINT", 7.3, NAVY, align="left")
    p.text(8, 151.4, "M′", 7.8, TEAL, bold=True, align="left")
    p.text(61, 151.4, "ALTER TABLE t ALTER c SET NOT NULL;", 7.3, align="left")
    p.text(61, 160.3, "ALTER TABLE t DROP CONSTRAINT c_nn;", 7.3, align="left")
    p.box(3, 165, 236.75, 174.6, "none", TEAL_TINT)
    p.text(8, 169.8, "M′  ·  MigObs", 7.55, TEAL, bold=True, align="left")
    p.text(61, 169.8, "E5=0,  matches", 7.55, align="left")
    p.text(116.3, 169.8, "D", 7.55, style="italic", align="left")
    p.text(231, 169.8, "→  C4 pass", 8, TEAL, bold=True, align="right")


def build_motivation(replay, output_dir):
    cells = replay["analysis"]["C"]["cells"]
    times = {c["rows"]: c["summary"]["ddl_wall_ms"]["median"] for c in cells
             if (c["mechanism"], c["variant"]) == ("snn", "C3")}
    assert [round(times[n], 1) for n in (100_000, 5_000_000)] == [23.8, 878.3]
    p = Plate(3.33, 2.45)
    timeline(p, times)
    worked_trace(p)
    p.save("fig0_motivation", output_dir)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale-replay", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    build_motivation(json.loads(args.scale_replay.read_bytes()), args.output_dir)
