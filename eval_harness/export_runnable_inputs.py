"""Check and export released MigGuard SQL without a database or lab workspace."""

import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
import shlex
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks"
TRIPLE = {"S_pre.sql": "pre_schema_sql", "D.sql": "native_sql", "R_star.sql": "reference_sql"}
PAIR = {"comparison.sql": "comparison", "migguard_repair.sql": "migguard_repair"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def index(rows, key, count, label):
    result = {row[key]: row for row in rows}
    require(len(rows) == len(result) == count, f"Expected {count} unique {label}")
    return result


def check_sql(row, name):
    sql = row["sql"]
    require(sql.strip() and sha256(sql.encode()).hexdigest() == row["sql_sha256"],
            f"Missing SQL or digest mismatch for {name}")


def operations(django_path, alembic_path):
    with gzip.open(django_path) as stream:
        django = json.load(stream)
    alembic = json.loads(alembic_path.read_bytes())["operations"]
    require((len(django), len(alembic)) == (320, 38), "Unexpected corpus sizes")
    ops = index(django + alembic, "op_id", 358, "operations")
    for op_id, row in ops.items():
        payload = {k: v for k, v in row.items() if k != "verification_sha256"}
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        require(all(row[k].strip() for k in TRIPLE.values())
                and sha256(raw.encode()).hexdigest() == row["verification_sha256"],
                f"Incomplete SQL triple or digest mismatch for {op_id}")

    return ops


def oltp_pairs(design, ops):
    require(design["rows"] == 1_000_000, "Unexpected OLTP target size")
    pairs = index([p for group in design["cohorts"].values() for p in group],
                  "pair_id", 104, "OLTP pairs")
    for pair_id, pair in pairs.items():
        op = ops[pair["op_id"]]
        native = op["native_sql"]
        require(pair["fixture_evidence_sha256"] == op["evidence_sha256"]
                and pair["fixture_targets"] and all(t in op["case_tables"] for t in pair["fixture_targets"]),
                f"Bad fixture link for {pair_id}")
        require(sha256(native.encode()).hexdigest() == pair["native_d_sha256"],
                f"Bad native SQL link for {pair_id}")
        for arm in PAIR.values():
            require(pair[arm]["executable"], f"Missing executable candidate for {pair_id} {arm}")
            check_sql(pair[arm], f"{pair_id} {arm}")
    return pairs


def scale_inputs(ops):
    bundle = json.loads((BENCH / "scale_replay_scripts.json").read_bytes())
    results = json.loads((ROOT / "results/r2_c_scale_oltp.json").read_bytes())
    expected = [r for r in results["scale"]["results"] if "sql_sha256" in r]
    scripts, controls = bundle["scripts"], bundle["controls"]
    require(len(scripts) == len(expected) == 202, "Unexpected scale inventory")
    for row, result in zip(scripts, expected):
        scores, source = result["by_rows"], result["source"]
        fields = {k: result[k] for k in ("op", "framework", "layer", "scale_variant", "sql_sha256")}
        fields.update(source_arm=source.get("arm", result["scale_variant"]), source_turn=source.get("turn"),
                      complete=all(not scores[k].get("error") for k in ("0", "8", "1000000")),
                      observed_events_0=scores["0"].get("events"),
                      observed_events_8=scores["8"].get("events"),
                      observed_events_1m=scores["1000000"].get("events"))
        require(all(row[k] == v for k, v in fields.items())
                and ops[row["op"]]["framework"] == row["framework"].lower(),
                f"Scale result mismatch for {result['op']} {result['scale_variant']}")
    complete = [r for r in scripts if r["complete"]]
    e2 = [r for r in complete if "E2" in r["observed_events_8"] and "E2" in r["observed_events_1m"]]
    summary = results["scale_summary"]["All"]
    require(len(complete) == summary["complete"] == 175
            and len({r["sql_sha256"] for r in complete}) == summary["distinct_completed_sql"] == 153
            and len(e2) == summary["nonempty"]["events"]["E2"]["present_both"] == 5,
            "Unexpected scale completion or E2 count")
    # The original convoy and deadlock turn hashes are absent from the public trial summaries.
    raw = json.dumps(controls, sort_keys=True, separators=(",", ":")).encode()
    require(sha256(raw).hexdigest() == "3e6bcc69bae60866f986b399f595aeba89a5fce8eda7e92cde90e7f41fe79eb1",
            "Control archive mismatch")
    # D and R* can share the same SQL. Collapse only identical operation/script pairs.
    by_hash = {}
    for row in scripts + controls:
        check_sql(row, row["op"])
        previous = by_hash.setdefault(row["sql_sha256"], row)
        require(row["op"] in ops and previous["op"] == row["op"], "Ambiguous scale operation")
    return by_hash, complete, e2, controls


def inputs():
    ops = operations(BENCH / "django_320_corpus.json.gz", BENCH / "alembic_38_corpus.json")
    with (BENCH / "boundary_450_dataset.jsonl").open("rb") as stream:
        probes = index([json.loads(line) for line in stream], "item_id", 450, "boundary probes")
    for item_id, row in probes.items():
        require(ops[row["op_id"]]["framework"] == row["framework"], f"Bad probe link for {item_id}")
        check_sql(row, item_id)
    pairs = oltp_pairs(json.loads((BENCH / "green_oltp_design.json").read_bytes()), ops)
    return ops, probes, pairs


def trajectories(path, ops, selected):
    receipt = json.loads((ROOT / "results/green_trajectories_9980_sha256.json").read_bytes())
    require(sha256(path.read_bytes()).hexdigest() == receipt["sha256"], "Archive SHA-256 mismatch")
    cells, matches = set(), []
    with tarfile.open(path, "r:gz") as archive:
        require(archive.getnames() == ["trajectories.jsonl"], "Unexpected archive members")
        with archive.extractfile("trajectories.jsonl") as stream:
            for line in stream:
                row = json.loads(line)
                op_id = row["op_id"]
                key = (op_id, row["model"], row["arm"])
                require(key not in cells and row["framework"] == ops[op_id]["framework"],
                        f"Duplicate or mislinked trajectory {key}")
                cells.add(key)
                if op_id == selected:
                    matches.append(line)
    require(len(cells) == receipt["n"] == 9980, "Unexpected trajectory count")
    print(f"{len(cells)} trajectories verified against the archive receipt")
    return b"".join(matches)


def export(out, op, pair, probe, attempts):
    files = {name: op[key].encode() for name, key in TRIPLE.items()}
    metadata = {k: v for k, v in op.items() if k not in TRIPLE.values()}
    if pair:
        files.update({name: pair[key]["sql"].encode() for name, key in PAIR.items()})
        metadata["pair"] = pair
    if probe:
        files["boundary.sql"] = probe["sql"].encode()
        metadata["probe"] = probe
    if attempts is not None:
        files["trajectories.jsonl"] = attempts
        print(f"{len(attempts.splitlines())} matching trajectories for {op['op_id']}")
    files["metadata.json"] = (json.dumps(metadata, indent=2, ensure_ascii=False) + "\n").encode()
    write_files(out, op["op_id"], files)


def write_files(out, op_id, files):
    out.mkdir(parents=True, exist_ok=True)
    require(not any(out.iterdir()), f"Choose an empty output directory instead of {out}")
    for name, data in files.items():
        with (out / name).open("xb") as stream:
            stream.write(data)
    print(f"{op_id} -> {out} ({', '.join(files)})")


def export_checker(out, row, options):
    from eval_harness.checkers.squawk import blank_ignore_directives

    sql = {"S_pre.sql": "pre_sql", "D.sql": "native_sql", "candidate.sql": "candidate_sql"}
    files = {name: row[field].encode() for name, field in sql.items() if row.get(field)}
    metadata = {k: v for k, v in row.items() if k not in sql.values()}
    metadata["profiles"] = options
    files["metadata.json"] = (json.dumps(metadata, ensure_ascii=False, indent=2) + "\n").encode()
    files["empty.squawk.toml"] = b""
    files["masked.sql"] = blank_ignore_directives(files["candidate.sql"])[0]
    write_files(out, row["item_id"], files)

    print("# Linux, from the artifact root. Review SQL before running in isolated disposable databases.")
    print(f"case_dir={shlex.quote(str(out))}")
    print("export LC_ALL=C.UTF-8")
    print("# Use PostgreSQL 16.15 binaries on PATH. Set PGHOST, PGPORT and PGUSER for the private cluster.")
    print("# Set TRACE_DB and MEASURE_DSN to two fresh empty databases, PGFENCE_JS to the CLI entry point.")
    print(': "${PGHOST:?}" "${PGPORT:?}" "${PGUSER:?}" "${TRACE_DB:?}" "${MEASURE_DSN:?}" "${PGFENCE_JS:?}"')
    print('psql -X -v ON_ERROR_STOP=1 -d "$TRACE_DB" -f "$case_dir/S_pre.sql"')
    print('psql -X -v ON_ERROR_STOP=1 -d "$MEASURE_DSN" -f "$case_dir/S_pre.sql"')
    # Capture both static inputs before Eugene mutates its clone.
    snapshot = ("import json, psycopg; from eval_harness.checkers.checkers_runner import "
                "export_pgfence_snapshot; print(json.dumps(export_pgfence_snapshot(psycopg.connect())))")
    print('PGDATABASE="$TRACE_DB" python -B -c ' + shlex.quote(snapshot) + ' > "$case_dir/snapshot.json"')
    schema = ("import os, shutil, types; from eval_harness.checkers.checkers_runner import "
              "export_pre_schema_sql; e = os.environ; cluster = types.SimpleNamespace("
              "socket=e['PGHOST'], port=e['PGPORT'], admin=e['PGUSER']); "
              "print(export_pre_schema_sql(shutil.which('pg_dump'), cluster, e['PGDATABASE']), end='')")
    print('PGDATABASE="$TRACE_DB" python -B -c ' + shlex.quote(schema) + ' > "$case_dir/schema.sql"')
    for profile, command in options["checker_options"].items():
        print(f"# {profile}\n{command}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--summary", action="store_true", help="check SQL and report counts (default)")
    mode.add_argument("--list-ids", choices=("ops", "boundary", "oltp", "scale"))
    mode.add_argument("--export-scale", metavar="SHA256_PREFIX", help="export setup and scale/control SQL")
    mode.add_argument("--export-op", metavar="OP_ID")
    mode.add_argument("--export-boundary", metavar="ITEM_ID")
    mode.add_argument("--export-oltp-pair", metavar="PAIR_ID")
    mode.add_argument("--export-checker-item", metavar="ITEM_ID", help="export a Figure 4 case and print replay commands")
    mode.add_argument("--ast-rules-demo", metavar="OP_ID", help="rewrite native SQL with pglast 6.17")
    mode.add_argument("--live-commands", action="store_true", help="print the README Linux example only")
    parser.add_argument("--trajectories", type=Path, metavar="TAR.GZ",
                        help="check the release archive and include matching cells in exports")
    parser.add_argument("--checkers-manifest", type=Path, metavar="PATH", help="verify the Figure 4 tar.gz")
    parser.add_argument("--out", type=Path, help="new or empty directory, required for exports")
    args = parser.parse_args()
    exporting = any((args.export_op, args.export_boundary, args.export_oltp_pair, args.export_scale,
                     args.export_checker_item))
    if exporting != (args.out is not None):
        parser.error("use --out with exactly one --export-* option")
    if args.export_checker_item and not args.checkers_manifest:
        parser.error("--export-checker-item requires --checkers-manifest PATH")
    if args.checkers_manifest and not args.export_checker_item and (
            exporting or args.list_ids or args.ast_rules_demo or args.live_commands):
        parser.error("use --checkers-manifest with a summary or --export-checker-item")
    if args.trajectories and (args.list_ids or args.ast_rules_demo or args.live_commands or args.export_scale
                              or args.export_checker_item):
        parser.error("use --trajectories with a summary, operation, boundary or OLTP export")

    try:
        if args.checkers_manifest:
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from eval_harness.checker_manifest import verify_manifest
            items, options = verify_manifest(args.checkers_manifest)
            print(f"{len(items):,} Figure 4 checker inputs verified "
                  "(776 canonical, 629 stress, 6 C1, 92 C2 including 86 stress)")
            if args.export_checker_item:
                require(args.export_checker_item in items, f"Unknown checker item {args.export_checker_item}")
                export_checker(args.out, items[args.export_checker_item], options)
                return
        if args.live_commands:
            # Keep the printed commands and the documented example identical.
            readme = (ROOT / "README.md").read_text(encoding="utf-8")
            _, marker, example = readme.partition("<!-- live-demo -->\n```bash\n")
            require(marker and "\n```" in example, "Missing README live example")
            print(example.partition("\n```")[0])
            return
        ops, probes, pairs = inputs()
        scale, complete, e2, controls = scale_inputs(ops)
        if args.list_ids:
            print(*{"ops": ops, "boundary": probes, "oltp": pairs, "scale": scale}[args.list_ids], sep="\n")
            return
        if args.export_scale:
            matches = [r for h, r in scale.items() if h.startswith(args.export_scale.lower())]
            require(len(matches) == 1, "Use a unique SHA-256 prefix from --list-ids scale")
            row = matches[0]
            write_files(args.out, row["op"], {"S_pre.sql": ops[row["op"]]["pre_schema_sql"].encode(),
                                              "candidate.sql": row["sql"].encode()})
            return
        pair = pairs[args.export_oltp_pair] if args.export_oltp_pair else None
        probe = probes[args.export_boundary] if args.export_boundary else None
        op_id = (pair or probe or {}).get("op_id", args.export_op or args.ast_rules_demo)
        if args.ast_rules_demo:
            op = ops[op_id]
            sys.path.insert(0, str(ROOT))
            try:
                from src.rewriters.multi_stmt_rewriter import rewrite
            except ImportError as exc:
                parser.error(f"AST-Rules needs pglast==6.17 ({exc}). Summary and export use only Python.")
            result = rewrite(op["native_sql"])
            print(result.status, result.rule)
            print(result.sql)
            return
        attempts = trajectories(args.trajectories, ops, op_id) if args.trajectories else None
        if exporting:
            export(args.out, ops[op_id], pair, probe, attempts)
        else:
            print(f"{len(ops)} SQL triples (320 Django, 38 Alembic)")
            print(f"{len(probes)} boundary probes")
            print(f"{len(pairs)} OLTP pairs for the 1M-row design (both SQL candidates)")
            print(f"202 scale scripts verified by SHA-256 ({len(complete)} complete, 153 distinct completed hashes)")
            print(f"{len(e2)} E2-positive scripts at 8 and 1M rows:", ", ".join(r["sql_sha256"][:12] for r in e2))
            print(f"{len(controls)} control scripts verified by SHA-256 (4 convoy, 1 deadlock, 3 write-loss pairs)")
            print("Choose IDs with --list-ids {ops,boundary,oltp,scale}. Print the Linux example with --live-commands.")
    except KeyError as exc:
        parser.error(f"Unknown ID or missing field {exc}. Use --list-ids to find released IDs.")
    except (ValueError, OSError, EOFError, tarfile.TarError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
