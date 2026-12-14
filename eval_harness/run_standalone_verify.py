"""Rewrite or verify one released operation or a custom UTF-8 SQL triple.

Dry runs need only Python. Live verification uses disposable PostgreSQL 16.15
clusters built by migobs/build_pg16.sh. Never point this at a running server.
"""

import argparse
from ast import literal_eval
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval_harness.export_runnable_inputs import BENCH, TRIPLE, operations


def inputs(args):
    files = (args.pre_sql, args.native_sql, args.candidate_sql)
    if args.op_id is not None:
        if any(files):
            raise ValueError("choose --op-id or the three SQL files, not both")
        ops = operations(BENCH / "django_320_corpus.json.gz", BENCH / "alembic_38_corpus.json")
        if args.op_id not in ops:
            raise ValueError("unknown --op-id; list IDs with export_runnable_inputs.py --list-ids ops")
        return ops[args.op_id]
    if not all(files):
        raise ValueError("supply --op-id or --pre-sql, --native-sql and --candidate-sql together")
    row = dict(op_id="custom", framework="custom")
    for key, path in zip(TRIPLE.values(), files):
        sql = path.read_bytes().decode("utf-8-sig")
        if not sql.strip():
            raise ValueError(f"empty SQL file: {path}")
        row[key] = sql
    return row


def plan(args, row):
    print(f"{row['framework']} / {row['op_id']} / {args.mode}")
    for name, key in TRIPLE.items():
        raw = row[key].encode()
        print(f"{name}: {len(raw)} bytes SHA-256 {sha256(raw).hexdigest()}")
    cmd = ["python", "-B", "eval_harness/run_standalone_verify.py", "--mode", args.mode]
    if args.op_id:
        cmd.extend(["--op-id", args.op_id])
    else:
        cmd.extend(["--pre-sql", str(args.pre_sql), "--native-sql", str(args.native_sql),
                    "--candidate-sql", str(args.candidate_sql)])
    if args.mode == "ast-rules" or args.rewrite:
        print("AST-Rules: rewrite D (no PostgreSQL required for rewriting)")
    if args.mode == "oracle":
        cmd.extend(["--observer", args.observer, "--pg-root", str(args.pg_root)])
        if args.rewrite:
            cmd.append("--rewrite")
        print("PostgreSQL 16.15 / Linux / private sockets / port 21639")
        print("Stock:", args.pg_root / "stock/bin", "(initdb, pg_ctl, postgres)")
        if args.observer == "migobs":
            print("MigObs patched:", args.pg_root / "observe/bin/postgres")
        else:
            print("MigObs-Lite: stock only, transaction wrapping + DEBUG1")
        fixture = (f"seed variant {row['seed_variant']}" if row["framework"] == "django"
                   else "preserve supplied rows")
        print(f"S_pre ({fixture}); separate clones for D ({row.get('transaction_mode', 'as supplied')})"
              f" and {'AST-Rules(D)' if args.rewrite else 'R_star.sql'}.")
    print("Run from artifact root:", shlex.join(cmd))


@contextmanager
def supplied_template(pg, pair, row):
    """Preserve Alembic history and custom data, including explicit transactions."""
    from catalog import snapshot, table_rows
    from facts import prestate_scope
    from pglast import split

    name = "tmpl_supplied"
    setup = split(row["pre_schema_sql"])
    states = []

    def initialise(conn):
        # Each statement goes separately to the autocommit connection. This also
        # handles concurrent indexes without permitting psql meta-commands.
        for statement in setup:
            conn.execute(statement)
        if conn.info.transaction_status.name != "IDLE":
            raise ValueError("S_pre must finish all transactions")
        snap = snapshot(conn)
        scope = prestate_scope(row["native_sql"], snap).case_tables
        expected = row.get("seeded_table_rows")
        tables = ({tuple(k.split(".")) for k in expected} if expected else set(snap.tables.values()))
        keys = {}
        for key, meta in snap.identities.items():
            if key[0] == "constraint" and meta["contype"] == "p":
                oid = meta["table_oid"]
                if snap.tables[oid] in tables:
                    keys[snap.tables[oid]] = tuple(snap.columns[oid][n][0] for n in meta["attnums"])
        data, other = table_rows(conn, snap, keys)
        if any(other[t] for t in tables - keys.keys()):
            raise ValueError("populated fixture tables require primary keys for row comparison")
        if expected and {".".join(k): len(next(iter(v.columns.values())).values)
                         for k, v in data.items()} != expected:
            raise ValueError("restored Alembic fixture counts differ from release")
        states.append((keys, scope, data, other))

    try:
        for cluster in pair:
            cluster.create_template(name, pg.ROLE, initialise, pg.budget)
        if any(state != states[0] for state in states[1:]):
            raise ValueError("stock and observed fixtures disagree")
        yield pg.Sandbox(pair, name, *states[0][:3])
    finally:
        for cluster in pair:
            with cluster.connect("postgres", cluster.admin) as conn:
                conn.execute("DROP DATABASE IF EXISTS tmpl_supplied WITH (FORCE)")


def stock_observer(pg, box):
    """Use the stock adapter for D, type probes and M alike."""
    import stock_pg_observer_v2 as lite

    class LiteSandbox(pg.Sandbox):
        def run(self, extraction, *, stock=False):
            observation = lite.run_stock_observer_on_clone(
                self.pair[0], self.name, pg.ROLE, extraction, self.keys, pg.budget,
                scope_tables=self.scope, synthetic_tx_wrap=True, capture_post_catalog_and_data=True)
            events, meta = lite.derive_events_from_stock(observation, use_debug1=True)
            return lite.build_stock_replay_adapter(observation, events, meta)

    return LiteSandbox(box.pair, box.name, box.keys, box.scope, box.pre_data)


def verify(args, row, sql):
    import src  # Register the released modules' flat imports.
    import guard
    import sandbox_fast as pg
    import zero_r_oracle as oracle

    if sys.platform != "linux" or os.geteuid() == 0:
        raise ValueError("live replay requires a non-root Linux account; use --dry-run for the plan")
    patched = args.observer == "migobs"
    root = args.pg_root.resolve()
    binaries = [root / "stock/bin" / tool for tool in ("initdb", "pg_ctl", "postgres")]
    if patched:
        binaries.append(root / "observe/bin/postgres")
    for binary in binaries:
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError(f"missing {binary}; run migobs/build_pg16.sh and set --pg-root")

    native = row["native_sql"]
    if row.get("transaction_mode") == "transaction":
        native = "BEGIN;\n" + native + "\n;\nCOMMIT;"
    with ExitStack() as stack:
        # As in boundary/alembic_cases.py, bind exactly one ID for this replay.
        # No changes to registration defaults, archived inventories or CPU gates.
        token = guard._active_ids.set((row["op_id"],))
        stack.callback(guard._active_ids.reset, token)
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="migguard-")))
        stack.callback(setattr, pg, "ROOT", pg.ROOT)
        stack.callback(setattr, pg, "PG", pg.PG)
        pg.ROOT, pg.PG = temp, root
        pg.budget()
        pair = tuple(stack.enter_context(pg.instance(temp, flag))
                     for flag in ((False, True) if patched else (False,)))
        case = guard.RuntimeCase(row["op_id"], row.get("repository", "custom"),
                                 (row["pre_schema_sql"],), native, "",
                                 template_spec=row.get("seed_variant", 0),
                                 stable_keys=tuple((literal_eval(k), tuple(v))
                                                   for k, v in row.get("stable_keys", {}).items()),
                                 scope_tables=tuple(map(tuple, row.get("case_tables", ()))))
        box = stack.enter_context(pg.template(pair, case) if row["framework"] == "django"
                                  else supplied_template(pg, pair, row))
        if not patched:
            box = stock_observer(pg, box)
        target = oracle.prepare(case, box)
        run = box.run(oracle.sql_input(sql))
        verdict = oracle.evaluate_candidate(run, target, sql)
        result = {"op_id": case.op_id, "observer": args.observer, "verdict": verdict.outcome,
                  "raw": Counter(e.kind for e in run.events),
                  "allowance": Counter(e.kind for e in target.allowance)}
        if run.first_error:
            result["first_error"] = run.first_error
        print(json.dumps(result, default=str, sort_keys=True))
        return 0 if verdict.outcome.get("class") == "C4" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--op-id", help="Django or Alembic ID; defaults to the released reference")
    for name in ("pre", "native", "candidate"):
        parser.add_argument(f"--{name}-sql", type=Path, help=f"custom {name} SQL file")
    parser.add_argument("--mode", choices=("ast-rules", "oracle"), default="oracle")
    parser.add_argument("--rewrite", action="store_true", help="verify AST-Rules(D) instead of the candidate")
    parser.add_argument("--observer", choices=("migobs", "migobs-lite"), default="migobs")
    parser.add_argument("--pg-root", type=Path, default=Path("pg16"),
                        help="build directory containing stock/ and optionally observe/")
    parser.add_argument("--dry-run", action="store_true", help="validate inputs and print plan only")
    args = parser.parse_args(argv)
    if args.rewrite and args.mode != "oracle":
        parser.error("--rewrite is for --mode oracle")
    try:
        row = inputs(args)
        if args.dry_run:
            plan(args, row)
            return 0
        try:
            import pglast
            if args.mode == "oracle":
                import psycopg
        except ImportError as error:
            parser.error(f"{error}. Install with python -B -m pip install pglast==6.17"
                         + (' "psycopg[binary]>=3.2"' if args.mode == "oracle" else ""))
        sql = row["reference_sql"]
        if args.mode == "ast-rules" or args.rewrite:
            from src.rewriters.multi_stmt_rewriter import rewrite
            result = rewrite(row["native_sql"])
            print(json.dumps(asdict(result)))
            if args.mode == "ast-rules":
                return 0
            sql = result.sql
        try:
            return verify(args, row, sql)
        except (psycopg.Error, pglast.Error) as error:
            parser.error(str(error))
    except subprocess.CalledProcessError as error:
        parser.error(f"{error.cmd[0]} failed: {error.stderr.decode(errors='replace').strip()}")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
