"""Regenerate the six vector figures and 300-dpi previews from frozen results."""
from itertools import combinations
import json
import math
from pathlib import Path
import subprocess
import sys

import fitz
import matplotlib as mpl

mpl.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.patches import Polygon, Rectangle
from matplotlib.ticker import NullLocator
from matplotlib.transforms import ScaledTranslation

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
EVAL = REPO / "results"
FIGURES = HERE / "output"
# The paper mirror shares the released data, but owns its own figures directory.
if HERE.name == "scripts" and REPO.name == "vldb-paper":
    EVAL = REPO.parents[2] / "MigGuard-artifact" / "results"
    FIGURES = REPO / "figures"

OCHRE, OCHRE_TEXT = "#c4791b", "#995b12"
TEAL_TINT, RED_TINT, RED_SOFT = "#e8f2ef", "#f8e9e6", "#fcf0ee"
LIGHT_SLATE = "#bdc7cf"
NAVY, TEAL, RED = "#1d4e78", "#1f7a6c", "#b23a2c"
INK, SLATE, PALE = "#1a1a1a", "#5f6b76", "#f4f6f8"
BLACK, WHITE = "#000000", "#ffffff"
DASH = (0, (3, 2))
mpl.rcParams.update({
    "font.family": "sans-serif",
    "font.sans-serif": ["Arial", "Liberation Sans", "Helvetica", "DejaVu Sans"],
    "mathtext.fontset": "custom", "mathtext.rm": "Arial",
    "mathtext.it": "Arial:italic", "mathtext.bf": "Arial:bold",
    "mathtext.fallback": None, "font.size": 7.5, "pdf.fonttype": 42,
    "ps.fonttype": 42, "pdf.use14corefonts": False, "text.color": INK,
    "axes.edgecolor": BLACK, "axes.linewidth": .8, "axes.labelcolor": BLACK,
    "axes.labelsize": 7.6, "axes.spines.top": False, "axes.spines.right": False,
    "axes.axisbelow": True, "grid.color": "#d8dde2", "grid.linewidth": .5,
    "grid.linestyle": ":", "lines.solid_capstyle": "butt",
    "savefig.bbox": None, "figure.facecolor": WHITE,
    **{axis + "tick." + k: v for axis in ("x", "y")
       for k, v in {"color": BLACK, "labelsize": 7.1, "direction": "out",
                    "major.size": 2.8, "major.width": .75, "major.pad": 2.2}.items()},
})


def load(name):
    return json.loads((EVAL / (name + ".json")).read_bytes())


class Plate:
    """The origin is the upper left. No automatic rescaling or page cropping."""

    def __init__(self, width=7, height=2.35):
        self.width, self.height = 72 * width, 72 * height
        self.fig = plt.figure(figsize=(width, height), dpi=300)
        self.page = self.axes(0, 0, self.width, self.height)
        self.page.set(xlim=(0, self.width), ylim=(self.height, 0))
        self.page.set_axis_off()
        self.page.set_zorder(10)

    def axes(self, left, top, right, bottom):
        w, h = self.width, self.height
        return self.fig.add_axes([left / w, 1 - bottom / h,
                                  (right - left) / w, (bottom - top) / h])

    def text(self, x, y, label, size=7.5, color=INK, *, bold=False, align="center", **kw):
        return self.page.text(x, y, label, fontsize=size, color=color, ha=align,
                              va="center", weight="bold" if bold else "normal",
                              zorder=6, **kw)

    def title(self, x, y, label, size=8.5):
        self.text(x, y, label, size, BLACK, bold=True)

    def line(self, points, color=INK, lw=.8, style="-", **kw):
        self.page.plot(*zip(*points), lw=lw, color=color, ls=style,
                       solid_joinstyle="miter", dash_joinstyle="miter", **kw)

    def box(self, left, top, right, bottom, border=INK, fill=WHITE, lw=.8, style="-"):
        self.page.add_patch(Rectangle((left, top), right - left, bottom - top,
                                     lw=lw, ec=border, fc=fill, ls=style))

    def arrow(self, points, color=BLACK, lw=.8, style="-", head=3.6):
        """Orthogonal leader with an undashed, filled triangular point."""
        (a, b), (x, y) = points[-2:]
        assert (a == x) != (b == y)
        dx = math.copysign(head, x - a) if a != x else 0
        dy = math.copysign(head, y - b) if b != y else 0
        self.line([*points[:-1], (x - .7 * dx, y - .7 * dy)], color, lw, style)
        self.page.add_patch(Polygon([(x, y), (x - dx + .46 * dy, y - dy - .46 * dx),
                                     (x - dx - .46 * dy, y - dy + .46 * dx)],
                                    fc=color, ec="none", zorder=4))

    def save(self, name, output_dir=FIGURES):
        output_dir.mkdir(parents=True, exist_ok=True)
        pdf = output_dir / (name + ".pdf")
        self.fig.savefig(pdf, metadata={"Creator": "MigGuard figures", "CreationDate": None})
        plt.close(self.fig)
        # Standalone invocations with a custom destination keep their adjacent preview.
        previews = output_dir / "preview" if output_dir.resolve() == FIGURES else output_dir
        previews.mkdir(parents=True, exist_ok=True)
        preflight(pdf, previews / (name + ".png"), self.width, self.height)


def check_marks(page):
    """Test the final PDF paths, after log transforms and point displacements."""
    labels = [(fitz.Rect(s["bbox"]), "".join(chr(c[0]) for c in s["chars"]))
              for s in page.get_texttrace()]
    markers = []
    for d in page.get_drawings():
        items = d["items"]
        rect = d["rect"]
        pad = (d["width"] or 0) / 2
        # The pale dotted grid intentionally extends behind in-plot labels.
        if d["color"] and mpl.colors.to_hex(d["color"]) == mpl.rcParams["grid.color"]:
            continue
        if d["type"] == "f" and d["fill"] == (1., 1., 1.):
            continue  # White axes and annotation backgrounds.
        # Filled point symbols and legend swatches are at most 6.5 pt across.
        symbol = d["fill"] is not None and 1 < rect.width <= 6.5 and 1 < rect.height <= 6.5
        if symbol and items[0][0] == "l" and d["lineJoin"] == 0:
            # Extents include rotation. Allow for mitered triangle, diamond and star tips.
            pad *= {3: math.sqrt(5), 4: math.sqrt(2), 10: 3.1}.get(len(items), 1)
        bounds = rect + (-pad, -pad, pad, pad)
        if symbol:
            assert page.rect.contains(bounds), bounds
            markers.append(bounds)
        for box, label in labels:
            if not bounds.intersects(box):
                continue
            if items[0][0] == "re" and not symbol:
                # Text inside a table cell or background must clear its edges.
                if (rect + (pad, pad, -pad, -pad)).contains(box):
                    continue
            elif not symbol and all(i[0] == "l" for i in items):
                path = mpl.path.Path([items[0][1], *[i[2] for i in items]])
                target = mpl.transforms.Bbox.from_extents(*box).padded(pad)
                if not path.intersects_bbox(target, filled=d["fill"] is not None):
                    continue
            raise ValueError(f"Text touches mark: {label!r} {box}, {bounds}")
    for left, right in combinations(markers, 2):
        assert not left.intersects(right), (left, right)
    return len(markers)


def preflight(pdf, png, width, height):
    """Check the actual saved page, including unclipped PDF text and font streams."""
    with fitz.open(pdf) as doc:
        assert len(doc) == 1 and not doc.metadata["creationDate"]
        assert b"/CreationDate" not in pdf.read_bytes()
        page = doc[0]
        media = doc.xref_get_key(page.xref, "MediaBox")[1]
        assert list(map(float, media.strip("[]").split())) == [0, 0, round(width, 6), round(height, 6)]
        assert abs(page.rect.width - width) < .0001 and abs(page.rect.height - height) < .0001
        assert not page.get_images(full=True) and not page.get_image_info()
        assert b"/PatternType" not in pdf.read_bytes()
        assert all("/PatternType" not in doc.xref_object(i) for i in range(1, doc.xref_length()))
        fonts = page.get_fonts(full=True)
        assert fonts
        for xref, ext, subtype, name, *_ in fonts:
            assert ext == "ttf" and subtype in ("Type0", "TrueType"), (name, subtype, ext)
            assert "Arial" in name and doc.extract_font(xref)[3], name
        assert all("Arial" in s["font"] and all(c[1] != 0 for c in s["chars"])
                   for s in page.get_texttrace())
        markers = check_marks(page)
        # An infinite clip keeps text beyond the crop box visible to the checker.
        spans = [s for block in page.get_text("dict", clip=fitz.INFINITE_RECT())["blocks"]
                 for line in block["lines"] for s in line["spans"] if s["text"].strip()]
        assert spans and all("\ufffd" not in s["text"] for s in spans)
        smallest = min(s["size"] for s in spans)
        assert smallest >= 7.05 - 1e-5, smallest
        clipped = [s["text"] for s in spans if not page.rect.contains(fitz.Rect(s["bbox"]))]
        collisions = [(s["text"], t["text"], tuple(fitz.Rect(s["bbox"]) & fitz.Rect(t["bbox"])))
                      for s, t in combinations(spans, 2)
                      if fitz.Rect(s["bbox"]).intersects(fitz.Rect(t["bbox"]))]
        # Render the PDF itself, so the preview includes exactly the same text placement.
        preview = page.get_pixmap(dpi=300, alpha=False)
        assert (preview.width, preview.height) == (round(width / 72 * 300), round(height / 72 * 300))
        preview.save(png)
        print(f"{pdf.name}  {width/72:.2f} x {height/72:.2f} in  "
              f"{len(fonts)} embedded TrueType fonts  min {smallest:.2f} pt  "
              f"{len(spans)} spans  images=0 patterns=0 clipped={len(clipped)} "
              f"overlaps={len(collisions)}  symbols={markers}  PNG=300 dpi")
        assert not clipped and not collisions, (clipped, collisions)


def architecture(checkers, audit, baselines, scale, kernel_necessity):
    audit = audit["item1_symbols"]
    boundary = kernel_necessity["partition_summaries"]["all_450"]

    loc = audit["patch_totals"]["added_nonblank"]
    assert loc == checkers["f2obs_patch_loc_audit"]["total_added_nonblank_lines"]
    rows = min(n for n in scale["scale"]["scales"] if n > 0)
    stock = baselines["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    total = stock["stratified_verifier_matrix"]["all_1405"]["stock_v2_dcatalog_damp"]["total_evaluated"]
    assert total == checkers["suite_counts"]["all_combined"]
    errors = stock["stock_pg_v2_residual_audit"]["full_verifier_online_pass_disagreements_count"]
    orm = (total - errors) / total
    steelman = boundary["stock_variants"]["stock_v2_txwrap_debug1_steelman"]
    counts = steelman["event_count_exact_match_count"] / boundary["n"]

    source = baselines["task6_cold_template_latency_and_csource"]["pg1615_c_source_audit"]
    version = source["pg_version"].split()[0]
    hazard = steelman["hazard_vs_rstar"]
    tpr = hazard["tp"] / hazard["positives"]
    p = Plate()
    p.line([(266.5, 15), (266.5, 166)], "#a6afb6", .5)
    system_layers(p, rows, loc, version, orm, counts, tpr)
    routes(p)
    p.save("fig1_architecture")


def system_layers(p, rows, loc, version, orm, counts, tpr):
    p.title(131.5, 7, "(a)  MigGuard System Architecture")
    p.box(45, 15, 205, 38, INK, PALE)
    p.text(103, 21.6, "Pre-state", 8.05, align="right", bold=True)
    p.text(108.9, 21.6, "S", 8.4, style="italic")
    p.text(117.8, 23.25, "pre", 7.1)
    p.text(126.3, 21.6, f"+ {rows}-row fixture", 8.05, align="left", bold=True)
    p.text(125, 32.5, "Native D, candidate M", 7.6)

    def layer(top, bottom, title, color=INK):
        p.box(3, top, 247, bottom, "none", PALE)
        p.text(8, top + 5, title, 7.5, color, bold=True, align="left")

    layer(44, 89, "Observation")
    layer(94.5, 127.5, "Verification")
    layer(134, 166, "Two-Stage Repair · MigRepair", TEAL)

    # A dashed branch is optional. Neither branch passes through the other observer.
    p.line([(125, 38), (125, 43)])
    left, right = 63.5, 186.5
    p.arrow([(125, 43), (left, 43), (left, 53.6)])
    p.arrow([(125, 43), (right, 43), (right, 53.6)], SLATE, .8, DASH)
    p.box(8, 54, 119, 85, NAVY, "#f1f6fa", .85)
    p.text(left, 60.3, "MigObs", 8.1, NAVY, bold=True)
    p.text(left, 70, f"{loc}-LOC PG {version} patch", 7.6)
    p.text(left, 79.4, "Events E1–E6", 7.5)
    p.box(131, 54, 242, 85, SLATE, WHITE, .75, DASH)
    p.text(170.5, 60.3, "MigObs-Lite", 8.1, INK, bold=True)
    p.text(211.5, 60.6, "(optional)", 7.1)
    p.text(right, 70, f"Unpatched PG {version}", 7.6)
    p.text(right, 79.4, "Views + DEBUG1 signals", 7.5)
    p.line([(left, 85), (left, 93.5), (125, 93.5)])
    p.line([(right, 85), (right, 93.5), (125, 93.5)], SLATE, .8, DASH)
    p.page.plot(125, 93.5, "o", ms=2.2, mec="none", mfc=INK, zorder=5)
    p.arrow([(125, 93.5), (125, 103.6)])

    p.box(8, 104, 242, 123.5)
    p.text(125, 109.7, "MigOracle", 8.1, bold=True)
    p.text(125, 118.7, "D-Catalog diff + DAMP allowances → C1–C4 & CSEF", 7.55)
    p.arrow([(125, 123.5), (125, 133.6)])
    p.box(8, 148.5, 116, 162, TEAL, TEAL_TINT)
    p.box(134, 148.5, 242, 162, TEAL, TEAL_TINT)
    p.text(62, 155.25, "Stage 1: AST-Rules", 7.6)
    p.arrow([(116, 155.25), (133.6, 155.25)])
    p.text(188, 155.25, "Stage 2: Mech-LLM", 7.6)

    # Leave a gap in the feedback path for its rotated label.
    p.line([(242, 155.25), (256, 155.25), (256, 129)], SLATE, .7)
    p.arrow([(256, 53), (256, 26.5), (205.4, 26.5)], SLATE, .7)
    p.text(256, 91, "Revised candidate M", 7.4, SLATE, rotation=90)


def routes(p):
    p.title(386, 7, "(b)  Evaluation Routes & Online Verdict Policy")
    for y, lw in [(15, 1.1), (29, .5), (81, 1.1),
                  (88, 1.1), (113.5, .5), (166, 1.1)]:
        p.line([(272, y), (500, y)], BLACK, lw)
    p.text(277, 22, "Route", 7.95, BLACK, align="left", bold=True)
    p.text(328, 22, "Summary", 7.95, BLACK, align="left", bold=True)
    for y, mode, route in [
        (36, "Mode A", "Ungated review of every draft"),
        (48.5, "Mode B", "$D$-First gate: skip repair if native SQL passes"),
        (61, "Cascade", "$D$-First → AST-Rules → Mech-LLM"),
        (73.5, "Ablation", "Replace Mech-LLM with Catalog + Squawk"),
    ]:
        p.text(277, y, mode, 7.75, BLACK, align="left", bold=True)
        p.text(328, y, route, 7.75, BLACK, align="left")

    p.text(386, 95.5, "Raw vs. DAMP verdict logic", 8.1, NAVY, bold=True)
    p.text(386, 107, "Excess = raw E1–E6 events in M − DAMP(D) allowances", 7.7)
    for y, verdict, test, tag in [
        (121, "C1", "Execution failure", "[EXEC]"),
        (133.5, "C2", "$D$-Catalog or seed diff", "[SCHEMA_DIFF]"),
        (146, "C3", "Match, excess events", "[AVOIDABLE_LOCK_SCAN]"),
        (158.5, "C4", "Match, no excess", "Pass"),
    ]:
        color = TEAL if verdict == "C4" else INK
        p.text(277, y, verdict, 7.7, color, bold=True, align="left")
        p.text(294, y, test, 7.45, color, align="left")
        p.text(379, y, "CSEF  " + tag if verdict != "C4" else tag, 7.2,
               TEAL if verdict == "C4" else NAVY, align="left")


LAYER_NAMES = {
    "snn": "SET NOT NULL", "uui": "ADD UNIQUE", "fk": "ADD FK",
    "ci": "CREATE INDEX", "tn": "Type Widen", "tr": "Type Rewrite",
    "cd": "Const Default",
}


def agreement_matrix(p, scale):
    p.title(117, 7, "(a)  Event Agreement by Operation Layer")
    data = scale["scale_summary"]
    sizes = sorted(scale["scale"]["scales"])
    pitch = 15
    columns = (("nonempty", sizes[1], 132), ("empty", sizes[0], 193))
    p.text(6, 29, "Operation layer", 7.45, BLACK, align="left", bold=True)
    p.text(87, 24, "Done/Att.", 7.35, BLACK, bold=True)
    for field in ("complete", "rows_attempted"):
        assert sum(data[k][field] for k in LAYER_NAMES) == data["All"][field]
    for i, layer in enumerate(["All", *LAYER_NAMES]):
        item = data[layer]
        p.text(87, 33.5 if not i else 39.2 + (i - .5) * pitch,
               f"{item['complete']}/{item['rows_attempted']}", 7.4, BLACK, bold=not i)
    for key, size, x in columns:
        total = data["All"][key]
        for field in ("equal", "n"):
            assert sum(data[k][key][field] for k in LAYER_NAMES) == total[field]
        p.text(x, 24, f"{size} vs. {sizes[-1]/1e6:g}M", 7.35, BLACK, bold=True)
        p.text(x, 33.5, f"{total['equal']}/{total['n']}", 7.4, BLACK, bold=True)
    # Render the adjacent misses as a single tint, avoiding anti-aliasing seams.
    miss_rows = [i for i, layer in enumerate(LAYER_NAMES)
                 if data[layer]["empty"]["events"]["E2"]["only_1m"]]
    assert miss_rows == [4, 5, 6]
    p.box(156, 39.2 + pitch * miss_rows[0], 230, 39.2 + pitch * (miss_rows[-1] + 1),
          "none", RED_TINT)
    for i, (layer, name) in enumerate(LAYER_NAMES.items()):
        y = 39.2 + (i + .5) * pitch
        p.text(6, y, name, 7.75, BLACK, align="left")
        for key, _, x in columns:
            cell = data[layer][key]
            misses = cell["events"]["E2"]["only_1m"]
            assert misses == cell["n"] - cell["equal"]
            value = f"{cell['equal']}/{cell['n']}"
            if misses:
                value += f" ({misses} E2 miss{'es' if misses > 1 else ''})"
            p.text(x, y, value, 7.25 if misses else 7.5, RED if misses else INK, bold=bool(misses))
    for y, lw in ((18.5, 1.1), (39.2, .5), (39.2 + 7 * pitch, 1.1)):
        p.line([(4, y), (230, y)], BLACK, lw)


def scale_invariance(scale, replay):
    p = Plate(7, 2.25)
    agreement_matrix(p, scale)
    rows = sorted({t["rows"] for t in replay["trials"] if t["part"] == "C"})
    analysis = replay["analysis"]["C"]
    units = [f"{n/1e6:g}M" if n >= 1e6 else f"{n/1e3:g}K" for n in rows]
    p.title(372, 7, f"(b)  Temporal Scaling ({units[0]}–{units[-1]} Rows)")
    ax = p.axes(269, 18.5, 421, 134)
    ax.set(xscale="log", yscale="log", ylabel="Latency (ms)", xlabel="Rows",
           xlim=(rows[0] * .70, rows[-1] * 1.25), ylim=(.32, 42000))
    ax.set_xticks(rows, units)
    ax.set_yticks([1, 10, 100, 1000, 10000], ["1", "10", "100", "1k", "10k"])
    ax.xaxis.set_minor_locator(NullLocator())
    ax.yaxis.set_minor_locator(NullLocator())
    ax.grid(axis="y", zorder=0)
    for mechanism, variant, name, color, mark, style, dx in [
        ("tr_bigint", "direct", "Rewrite", RED, "^", "-", 0),
        ("ci", "C3", "Index", NAVY, "s", "--", 0),
        ("snn", "C3", "NOT NULL", OCHRE, "D", "-.", 0),
        ("ci", "C4", "Index", NAVY, "s", ":", -3.6),
        ("snn", "C4", "NOT NULL", OCHRE, "D", ":", 3.6),
    ]:
        open_mark = variant == "C4"
        metric = "write_p99_ms" if open_mark else "ddl_wall_ms"
        values = {c["rows"]: c["summary"][metric]["median"] for c in analysis["cells"]
                  if (c["mechanism"], c["variant"]) == (mechanism, variant)}
        ys = [values[n] for n in rows]
        ax.plot(rows, ys, color=color, ls=style, lw=.8 if open_mark else 1.05)
        transform = ax.transData + ScaledTranslation(dx / 72, 0, p.fig.dpi_scale_trans)
        ax.plot(rows, ys, transform=transform, ls="none", marker=mark,
                ms=3.6 if open_mark else 4.3, mfc=WHITE if open_mark else color,
                mec=color if open_mark else INK, mew=.8 if open_mark else .6, zorder=3)
        if not open_mark:
            fit = next(f for f in analysis["linear_fits"] if (f["mechanism"], f["variant"],
                       f["metric"]) == (mechanism, variant, metric))
            label = f"{name} +{fit['slope_ms_per_million']:,.0f}"
            if mechanism == "tr_bigint":
                label += " ms/1M"
            ax.annotate(label, (rows[-1], ys[-1]), xytext=(4, 0), textcoords="offset points",
                        va="center", color=OCHRE_TEXT if color == OCHRE else color,
                        fontsize=7.2, weight="bold")
        elif dx > 0:
            # Clear the rightmost open diamond, including its display displacement.
            ax.annotate("C4 write p99 (open)", (rows[-1], ys[-1]), xytext=(7.7, 1),
                        textcoords="offset points", va="center", style="italic",
                        color=SLATE, fontsize=7.2)
    p.save("fig2_scale_invariance")


CHECKER_ROWS = [
    ("migguard_f2obs_dcatalog_damp", "MigOracle"),
    ("stock_v2_dcatalog_damp", "MigObs-Lite"),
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


def luminance(rgb):
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4
              for v in rgb[:3]]
    return sum(c * w for c, w in zip(linear, (.2126, .7152, .0722)))


def checker_heatmap(baselines, checkers, audit):
    stock = baselines["task3_and_5_stockpg_v2_and_migrate_safe_1405"]
    matrix = stock["stratified_verifier_matrix"]
    overall = matrix["all_1405"]
    canonical, stress = (stock["partition_counts"][k] for k in ("canonical_776", "stress_llm_629"))
    total = checkers["suite_counts"]["all_combined"]
    assert canonical + stress == total
    p = Plate(7, 2.65)
    selected = set(audit["item3_checkers"]["best_profiles"].values())
    n_c2, = {overall[k]["c2_semantic_detection"]["n"] for k, _ in CHECKER_ROWS}
    groups = [(4, 95, f"All {total:,} scripts"), (100, 213, f"Canonical (N = {canonical})"),
              (219, 332, f"Stress / LLM (N = {stress})"), (339, 500, "Silent C2 & Latency")]
    for left, right, name in groups:
        p.title((left + right) / 2, 7, name, 8.5)
        p.line([(left, 14), (right, 14)], BLACK, .75)
    p.text(5, 25.8, "Checker", 7.65, BLACK, align="left", bold=True)

    row_h, top = 10.65, 37.5
    centers = [top + row_h * (i + .5) for i in range(len(CHECKER_ROWS))]
    bottom = top + row_h * len(CHECKER_ROWS)
    for (tool, label), y in zip(CHECKER_ROWS, centers):
        p.text(5, y, label + (" †" if tool in selected else ""), 7.45, BLACK,
               align="left", bold=label in ("MigOracle", "MigObs-Lite"))

    def header(x, line1, line2):
        p.text(x, 20.8, line1, 7.25, BLACK, bold=True)
        p.text(x, 30.1, line2, 7.25, BLACK)

    # Pass rapidly through the luminance range where neither INK nor white
    # reaches 4.5:1. Check actual text colors rather than idealized black.
    colors = LinearSegmentedColormap.from_list(
        "agreement", [(0, "#dfe7ee"), (.5, "#aec5d7"), (.84, "#7089a1"),
                      (.86, "#4e6e8a"), (1, NAVY)])
    contrasts = []
    ink_lum = luminance(mpl.colors.to_rgb(INK))
    for left, key in ((100, "canonical_776"), (219, "stress_llm_629")):
        width = 113 / 4
        for col, names in enumerate([("C3", "TPR"), ("C4", "FPR*"),
                                      ("Widen", "FPR"), ("Error /", "unsup.")]):
            header(left + (col + .5) * width, *names)
        for y, (tool, _) in zip(centers, CHECKER_ROWS):
            v = matrix[key][tool]
            rates = [v["c3_vs_c4_excl_tr"]["tpr"], v["c3_vs_c4_excl_tr"]["fpr"],
                     v["tn_c4_fp"]["fpr"], v["unsupported_or_error_rate"]]
            for j, rate in enumerate(rates):
                x, strength = left + (j + .5) * width, rate if j == 0 else 1 - rate
                fill = colors(strength)
                p.box(x - width/2, y - row_h/2, x + width/2, y + row_h/2, WHITE, fill, .4)
                value = f"{100*rate:.1f}" if 0 < rate < 1 else f"{100*rate:.0f}"
                lum = luminance(fill)
                use_white = 1.05 / (lum + .05) > (lum + .05) / .05
                ratio = 1.05 / (lum + .05) if use_white else (lum + .05) / (ink_lum + .05)
                contrasts.append((ratio, value))
                p.text(x, y, value, 7.3, WHITE if use_white else INK)
    assert len(contrasts) == 88 and min(contrasts)[0] >= 4.5, sorted(contrasts)[:10]
    print(f"Heatmap contrast: {len(contrasts)} cells, minimum {min(contrasts)[0]:.2f}:1")
    divider = top + 2 * row_h
    p.line([(4, divider), (500, divider)], INK, .5, zorder=3)

    header(369, "Silent C2", "pass (%)")
    header(452, "Median latency", "ms (log scale)")
    silent = p.axes(340, top, 376, bottom)
    latency = p.axes(405, top, 475, bottom)
    for ax in (silent, latency):
        ax.set_ylim(len(CHECKER_ROWS) - .5, -.5)
        ax.set_axis_off()
    silent.set_xlim(0, 65)
    latency.set(xscale="log", xlim=(1, 4000))
    silent_rates = {}
    for row, ((tool, _), y) in enumerate(zip(CHECKER_ROWS, centers)):
        result = overall[tool]
        c2 = result["c2_semantic_detection"]
        direct = c2["semantic_equivalence_capability"]
        flags = c2["semantic_bug_detection_count"] if direct else c2["incidental_lock_or_syntax_flags"]
        rate = 100 * (1 - flags / n_c2)
        silent_rates[tool] = rate
        if rate:
            silent.barh(row, rate, height=.59, color=OCHRE, edgecolor=OCHRE_TEXT, lw=.4)
        p.text(395, y, f"{rate:.1f}" + (" (D)" if direct else ""), 7.3, align="right")
        ms = result["latency_ms"]["median_ms"]
        latency.barh(row, ms - 1, left=1, height=.59, color=SLATE, edgecolor=LIGHT_SLATE, lw=.4)
        p.text(499, y, f"{ms:.1f}" if ms < 100 else f"{ms:,.0f}", 7.3, align="right")
    for y, lw in [(top - .5, .5), (bottom + .5, .75)]:
        p.line([(4, y), (500, y)], BLACK, lw)
    # Use the same data transform as the bars, including the 60.9% maximum.
    assert max(silent_rates.values()) < silent.get_xlim()[1]
    for ax, ticks in ((silent, (0, 30, 60)), (latency, (1, 10, 100, 1000))):
        for tick in ticks:
            x = p.page.transData.inverted().transform(ax.transData.transform((tick, 0)))[0]
            p.line([(x, bottom + .5), (x, bottom + 3.4)], BLACK, .7)
            label = {60: "60%", 1000: "1k"}.get(tick, str(tick))
            p.text(x, bottom + 8.7, label, 7.1, BLACK)
    measure = "migrate_safe_measure_dynamic"
    rates = [silent_rates[k] for k in selected if k != measure]
    p.text(5, 173.8, "Darker = higher TPR or lower FPR and error rates (%). "
           "* C4 FPR excludes Type Rewrite.", 7.2, INK, align="left")
    p.text(5, 184.1, f"Silent C2 = no alert on a divergent script (n = {n_c2}). D = direct detection. "
           f"† Silent C2 for selected profiles is {min(rates):.1f}–{max(rates):.1f}% (lint/trace), "
           f"{silent_rates[measure]:.1f}% (measure).", 7.2, INK, align="left")
    p.save("fig3_checkers_heatmap")


def main():
    (FIGURES / "preview").mkdir(parents=True, exist_ok=True)
    checkers = load("p0_2_checkers")
    replay = load("p1_4_oltp_replay")
    audit = load("r2_a_reconcile")
    baselines = load("r2_b_results")
    scale = load("r2_c_scale_oltp")
    kernel_necessity = load("r2_d_kernel_necessity")
    architecture(checkers, audit, baselines, scale, kernel_necessity)
    scale_invariance(scale, replay)
    checker_heatmap(baselines, checkers, audit)
    # Invoke the standalone entry points with the same CLI as independent builds.
    analysis = EVAL / "green_oltp_replay_analysis.json"
    for script, arguments in (
        ("plot_motivation.py", ["--scale-replay", EVAL / "p1_4_oltp_replay.json"]),
        ("plot_green_fig4.py", ["--analysis-dir", EVAL]),
        ("plot_green_fig5.py", ["--oltp-analysis", analysis]),
    ):
        subprocess.run([sys.executable, "-B", Path(__file__).with_name(script),
                        *arguments, "--output-dir", FIGURES], check=True)
    for name in ("fig0_motivation", "fig1_architecture", "fig2_scale_invariance",
                 "fig3_checkers_heatmap", "fig4_generators_pareto", "fig5_oltp_locktimeout"):
        with fitz.open(FIGURES / f"{name}.pdf") as document:
            page = document[0]
            fonts = page.get_fonts()
            text = page.get_texttrace()
            if document.metadata["creationDate"] or not text or any(span["size"] < 7.05 - 1e-5 or not page.rect.contains(fitz.Rect(span["bbox"]))
                               for span in text):
                raise ValueError(f"Missing, undersized or clipped text in {name}.pdf")
            for left, right in combinations(text, 2):
                overlap = fitz.Rect(left["bbox"]) & fitz.Rect(right["bbox"])
                if not overlap.is_empty:
                    raise ValueError(f"Overlapping labels in {name}.pdf")
            if (len(document) != 1 or page.get_image_info() or not fonts
                    or not all(document.extract_font(font[0])[3] for font in fonts)
                    or any("/PatternType" in document.xref_object(i) for i in range(1, document.xref_length()))):
                raise ValueError(f"Expected one vector page with embedded fonts in {name}.pdf")
    print("PASS All six vector PDFs have embedded Arial, zero images or patterns, "
          "7.05 pt minimum and no clipped labels or text/mark collisions")


if __name__ == "__main__":
    main()
