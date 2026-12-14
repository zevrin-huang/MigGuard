"""Validate the released Green design or replay it on disposable stock PostgreSQL 16.15."""

import argparse
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmarks"
sys.path.insert(0, str(ROOT))
from eval_harness.export_runnable_inputs import operations, oltp_pairs, require
from verify_reproducibility import RELEASE_DIGESTS, lf_sha256


def resolve(args):
    for path, name in ((args.design, "green_oltp_design.json"),
                       (args.django_corpus, "django_320_corpus.json.gz"),
                       (args.alembic_corpus, "alembic_38_corpus.json")):
        require(lf_sha256(path) == RELEASE_DIGESTS["benchmarks/" + name], f"Digest mismatch for {name}")
    design = json.loads(args.design.read_bytes())
    ops = operations(args.django_corpus, args.alembic_corpus)
    pairs = oltp_pairs(design, ops)
    require(args.pair_id is None or args.pair_id in pairs, f"Unknown pair {args.pair_id}")
    selected = [(cohort, pair, ops[pair["op_id"]])
                for cohort, group in design["cohorts"].items() for pair in group
                if args.pair_id is None or pair["pair_id"] == args.pair_id]
    design["rows"] = args.rows or design["rows"]
    design["repeats"] = args.repeats or design["repeats"]
    return design, selected


def run_pair(cluster, output, state, row, cohort, op, design):
    from pglast import split
    from common import admin, dump, error_code, workload_from_sql
    from concurrency import trial
    from ddl import frozen_statements, set_timeout
    from fixtures import build_from_sql

    pair_id = row["pair_id"]
    path = output / "summary.json"
    fixtures = state["fixtures"][pair_id] = []
    arms = (row["migguard_repair"], row["comparison"])
    candidates = {arm["arm"]: frozen_statements(arm["sql"]) for arm in arms}
    schema = split(op["pre_schema_sql"], with_parser=False)
    repair, comparison = (arm["sql"] for arm in arms)
    rows = design["rows"]
    for strategy in ("P1-4", "bounded_numeric_nullable_fk_and_spread"):
        with cluster.database("green_base") as base:
            try:
                with admin(cluster, base) as conn, conn.cursor() as cur:
                    set_timeout(cur, "statement_timeout", 240_000)
                    if strategy == "P1-4":
                        workload = build_from_sql(cur, schema, op["native_sql"], op["case_tables"],
                                                  (comparison, repair), rows)
                    else:
                        workload = workload_from_sql(cur, schema, op["native_sql"], row["fixture_targets"],
                                                     (repair, comparison), rows, nullable_fk_fallback=True,
                                                     spread_foreign_keys=True)
            except Exception as error:
                fixtures.append(dict(strategy=strategy, error=error_code(error)))
                print(f"{pair_id} {strategy} fixture failed: {error}", file=sys.stderr)
                dump(path, state)
                continue
            fixtures.append(dict(strategy=strategy, table=list(workload.table)))
            for repeat in range(1, design["repeats"] + 1):
                for arm in arms if repeat % 2 else reversed(arms):
                    name = arm["arm"]
                    identity = dict(pair_id=pair_id, cohort=cohort, arm=name, repeat=repeat, rows=rows)
                    try:
                        with cluster.database("green_trial", base) as db:
                            raw = output / "raw" / f"{pair_id}-{name}-{repeat}"
                            measured = trial(cluster, db, workload, candidates[name], raw, rows=rows,
                                             **design["client_counts"])
                        state["trials"].append(identity | measured)
                    except Exception as error:
                        state["failed_trials"].append(identity | dict(error=error_code(error)))
                        print(f"{pair_id} {name} repeat {repeat} failed: {error}", file=sys.stderr)
                    dump(path, state)
            return True
    return False


def run(args, design, selected):
    require(sys.platform == "linux" and os.getuid() != 0, "Use a non-root Linux account for live replay")
    import pglast
    import psycopg2
    # Resolve the flat imports of the released timing harness and SQL protocol.
    sys.path[:0] = [str(ROOT / "eval_harness/oltp"), str(ROOT / "src/oracle")]
    from cluster import private_cluster
    from common import dump, hardware, settings

    def interrupt(*_):
        raise KeyboardInterrupt("Replay interrupted")

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupt)
    os.umask(0o077)
    os.environ.update(LC_ALL="C", TZ="UTC")
    output = args.out_dir.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not any(output.iterdir()), "Choose an empty output directory")
    # Exclusive creation also prevents two workers from claiming the same empty directory.
    with (output / ".green_oltp.lock").open("xb"):
        state = dict(manifest_sha256=lf_sha256(args.design), rows=design["rows"], repeats=design["repeats"],
                     trials=[], failed_trials=[], fixtures={}, static_skips=[], hardware=hardware(output))
        skipped = []
        with TemporaryDirectory(dir=output) as scratch, private_cluster(args.pg_bin.resolve(), Path(scratch)) as cluster:
            cluster.settings()
            state["postgres_settings"] = settings(cluster)
            dump(output / "summary.json", state)
            for cohort, pair, op in selected:
                print(f"Running {pair['pair_id']} {op['op_id']}", flush=True)
                if not run_pair(cluster, output, state, pair, cohort, op, design):
                    skipped.append(pair["pair_id"])
        print(f"{len(state['trials'])} recorded trials, {len(state['failed_trials'])} failed trials, "
              f"fixture skips: {skipped}")
        require(not state["failed_trials"] and not (set(skipped) - {"A022"}) and state["trials"],
                "Replay incomplete. Inspect summary.json for trial and fixture errors.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="check SQL and fixture links without PostgreSQL")
    mode.add_argument("--run", action="store_true", help="start a private cluster and record timing trials")
    parser.add_argument("--design", type=Path, default=BENCH / "green_oltp_design.json")
    parser.add_argument("--django-corpus", type=Path, default=BENCH / "django_320_corpus.json.gz")
    parser.add_argument("--alembic-corpus", type=Path, default=BENCH / "alembic_38_corpus.json")
    parser.add_argument("--pg-bin", type=Path, help="stock PostgreSQL 16.15 bin directory")
    parser.add_argument("--out-dir", type=Path, help="new or empty output directory")
    parser.add_argument("--pair-id", help="one selected pair, e.g. A002 (default: all 104)")
    parser.add_argument("--rows", type=int, help="override design row count (default: 1000000)")
    parser.add_argument("--repeats", type=int, help="override repeats per arm (default: 3)")
    args = parser.parse_args()
    if args.run and (not args.pg_bin or not args.out_dir):
        parser.error("--run requires --pg-bin and --out-dir")
    if any(n is not None and n < 1 for n in (args.rows, args.repeats)):
        parser.error("--rows and --repeats must be positive")
    try:
        design, selected = resolve(args)
        print(f"Verified 104 pairs against both corpora. Selected {len(selected)} pair(s), "
              f"{design['rows']} rows, {design['repeats']} repeats per arm.")
        if args.dry_run:
            for _, pair, op in selected:
                print(pair["pair_id"], op["op_id"], pair["migguard_repair"]["arm"], pair["comparison"]["arm"])
        else:
            run(args, design, selected)
    except (ValueError, OSError, ImportError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
