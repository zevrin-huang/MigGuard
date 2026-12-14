# Reference source from the paper's evaluation harness (see README.md §Scope of This Release).
"""Dual-engine evaluation harness for the §4.2 boundary suite (N = 450 real-schema boundary & adversarial set).

Compares side-by-side on identical cloned PostgreSQL 16.15 templates (`S_pre` + 8-row valid seeds):
  - Engine A (`MigObs`): 309-LOC C kernel probe (`observe/bin/postgres`, out-of-band `pg.log` fd)
  - Engine B (`Stock-PG Fallback v2`): Unmodified `src/observers/stock_pg_observer_v2.py`
    (`stock/bin/postgres`, AST-guarded `txwrap` + `pg_locks` + `relfilenode` + `ctid/cmin` + `DEBUG1`)
plus Stock-PG v2 ablations (`views_only`, `autocommit`) and S2 transaction-wrapper ablations
(`naive_outer_tx_wrap` and `client_strip_begin_commit`).
"""

import sys

sys.dont_write_bytecode = True

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from shlex import quote
import shutil
import subprocess
from time import monotonic, perf_counter

HERE = Path(__file__).resolve().parent


REPO_ROOT = HERE.parents[1]


def setup_imports(data_root: Path):
    paths = (
        HERE,
        REPO_ROOT / "src/oracle",
        REPO_ROOT / "src/observers",
        REPO_ROOT / "src/repair",
        REPO_ROOT / "eval_harness/checkers",
        data_root / "support",
    )
    for path in reversed(paths):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


@contextmanager
def private_pg_instance(base: Path, pg_root: Path, observed: bool, port: int, roles: list[str]):
    from replay import Cluster

    folder = base / ("o" if observed else "s")
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(mode=0o700, parents=True)
    data, log = folder / "d", folder / "pg.log"
    sock = folder
    stock_bin = pg_root / "stock/bin"
    exe = pg_root / ("observe" if observed else "stock") / "bin/postgres"
    env = {"LC_ALL": "C", "PATH": "/usr/bin:/bin", "HOME": str(folder), "TMPDIR": str(folder)}

    def call(*args, timeout=90, check=True):
        return subprocess.run(args, env=env, check=check, capture_output=True, timeout=timeout)

    call(
        stock_bin / "initdb",
        "-D",
        data,
        "--locale=C",
        "--encoding=UTF8",
        "--auth=trust",
        "-U",
        "f2_native_admin",
    )
    options = (
        f"-c listen_addresses='' -k {quote(str(sock))} -p {port} "
        "-c autovacuum=off -c fsync=off -c full_page_writes=off -c synchronous_commit=off "
        "-c shared_buffers=64MB -c lc_messages=C -c TimeZone=UTC -c log_line_prefix='%a|%p|' "
        "-c logging_collector=off -c log_min_error_statement=panic "
        "-c max_parallel_workers=0 -c max_parallel_maintenance_workers=0"
    )
    try:
        call(stock_bin / "pg_ctl", "-D", data, "-p", exe, "-o", options, "-l", log, "-w", "start")
        cluster = Cluster(sock, port, "f2_native_admin", log, observed)
        cluster.configure_roles(roles)
        yield cluster
    finally:
        if (data / "postmaster.pid").exists():
            call(stock_bin / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop", check=False)
        shutil.rmtree(folder, ignore_errors=True)


def run_naive_outer_tx_probe(cluster, template_name: str, role: str, sql: str, assert_budget) -> dict:
    """Simulate a naive outer-`BEGIN...COMMIT` wrapper on S2 user-transaction scripts."""
    import psycopg
    from psycopg.pq import TransactionStatus
    from protocol import parse
    from replay import LIBPQ_OPTIONS
    from stock_pg_observer_v2 import TX_CONTROL_NODES, query_relation_locks

    stmts = parse(sql)
    notices: list[tuple[str, str, str]] = []
    premature_commit_lock_gaps = 0
    non_tx_stmts = 0
    exec_error = None

    with cluster.clone(template_name, role, assert_budget) as dbname:
        with psycopg.connect(
            host=str(cluster.socket.resolve()),
            port=cluster.port,
            dbname=dbname,
            user=role,
            application_name="r2d-outer-tx-probe",
            connect_timeout=5,
            options=LIBPQ_OPTIONS + " -c client_min_messages=debug1",
            autocommit=True,
            cursor_factory=psycopg.ClientCursor,
            client_encoding="UTF8",
        ) as conn:
            conn.add_notice_handler(
                lambda d: notices.append(
                    (d.severity_nonlocalized or "", d.sqlstate or "", d.message_primary or "")
                )
            )
            pid = conn.info.backend_pid
            # Naive outer wrapper opens one outer BEGIN before running the user script
            conn.execute("BEGIN")
            for st in stmts:
                ntype = type(st.node).__name__
                try:
                    conn.execute(st.sql)
                except psycopg.Error as err:
                    exec_error = err.sqlstate
                    if conn.info.transaction_status != TransactionStatus.IDLE:
                        conn.execute("ROLLBACK")
                    break
                if ntype not in TX_CONTROL_NODES:
                    non_tx_stmts += 1
                    in_xact = conn.info.transaction_status == TransactionStatus.INTRANS
                    locks = query_relation_locks(conn, pid)
                    if not in_xact and not locks:
                        premature_commit_lock_gaps += 1
            if conn.info.transaction_status != TransactionStatus.IDLE:
                conn.execute("COMMIT")

    nested_warnings = sum(
        1
        for sev, code, msg in notices
        if sev == "WARNING" and (code == "25P01" or "already a transaction in progress" in msg)
    )
    return {
        "exec_error": exec_error,
        "nested_tx_warnings": nested_warnings,
        "non_tx_stmts": non_tx_stmts,
        "premature_commit_lock_gaps": premature_commit_lock_gaps,
    }


def strip_top_begin_commit(sql: str) -> str:
    """Naive client-side stripping of top-level BEGIN/START TRANSACTION/COMMIT (keeping SAVEPOINT)."""
    from pglast import ast
    from protocol import enum, parse

    kept = []
    for st in parse(sql):
        if isinstance(st.node, ast.TransactionStmt):
            k = enum(st.node()["kind"])
            if k in {"TRANS_STMT_BEGIN", "TRANS_STMT_START", "TRANS_STMT_COMMIT"}:
                continue
        kept.append(st.sql.strip().rstrip(";").strip())
    return ";\n".join(kept) + ";" if kept else ""


def extract_f2obs_kernel_telemetry(f2_run) -> dict:
    """Extract fine-grained C-kernel probe telemetry from `f2_run.raw` and `f2_run.physical`."""
    from observations import text

    raw_counts = Counter(r.kind for r in f2_run.raw)
    alter_actions = []
    index_builds = []
    subtx_events = []
    for r in f2_run.raw:
        if r.kind == "alter_action":
            alter_actions.append(
                {
                    "statement": r.statement,
                    "rel_oid": int(r.args[0]),
                    "cur_pass": int(r.args[1]),
                    "subtype": int(r.args[2]),
                    "target_name": text(r.args[3]),
                }
            )
        elif r.kind == "index_build":
            index_builds.append(
                {
                    "statement": r.statement,
                    "heap_oid": int(r.args[0]),
                    "index_oid": int(r.args[1]),
                    "ii_concurrent": bool(int(r.args[2])),
                    "is_reindex": bool(int(r.args[3])),
                }
            )
        elif r.kind == "transaction" and r.args[0] in {"sub_start", "sub_commit", "sub_abort"}:
            subtx_events.append(r.args[0])

    phys = f2_run.physical or {}
    phase3_list = []
    if f2_run.pre is not None:
        cols_map = {
            oid: {num: det[0] for num, det in spec.items()} for oid, spec in f2_run.pre.columns.items()
        }
        if f2_run.post is not None:
            for oid, spec in f2_run.post.columns.items():
                cols_map[oid] = {num: det[0] for num, det in spec.items()} | cols_map.get(oid, {})
    else:
        cols_map = {}

    for p3 in phys.get("phase3", ()):
        cmd = p3["command"]
        oid = cmd[1] if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 else None
        cmap = cols_map.get(oid, {})
        attr_names = [cmap.get(a, f"att#{a}") for a in p3.get("attributes", ())]
        phase3_list.append(
            {
                "statement": p3["statement"],
                "table": p3["table"],
                "status": p3["status"],
                "reason": p3["reason"],
                "attributes": attr_names,
            }
        )

    return {
        "raw_record_counts": dict(raw_counts),
        "alter_actions": alter_actions,
        "phase3_traversals": phase3_list,
        "not_null_proofs": [
            {
                "statement": nn["statement"],
                "table": nn["table"],
                "column": nn["column"],
                "changed": nn["changed"],
                "proof": nn["proof"],
            }
            for nn in phys.get("not_null", ())
        ],
        "index_builds": index_builds,
        "subtransaction_events": subtx_events,
    }


def evaluate_shard_r2d(
    worker_id: int,
    data_root_str: str,
    tmp_root_str: str,
    op_groups: list[tuple],
) -> list[dict]:
    data_root = Path(data_root_str)
    tmp_root = Path(tmp_root_str)
    setup_imports(data_root)

    import csef
    import guard
    from alembic_cases import ROLE as ALEMBIC_ROLE, check_catalog, keys_for, load_corpus
    from case_inputs import schema_ddl
    from catalog import snapshot, table_rows
    from datasets import load_django_evidence
    from facts import prestate_scope
    from feedback import Extraction
    from pg_frame import prestate_fingerprint
    from protocol import ProtocolRejection, parse
    from protocol_boundary import boundary_protocol_installed, check_strict_llm_protocol
    from replay import dual_replay, execute, require_replay_environment, require_replay_evidence, score_replay
    from sandbox_fast import LogTail, ROLE as DJANGO_ROLE, Sandbox as FrozenSandbox
    from score import compare_events
    from seed_data import load_seeds, seed_plan
    from stock_pg_observer_v2 import (
        build_stock_replay_adapter,
        derive_events_from_stock,
        run_stock_observer_on_clone,
    )
    from zero_r_oracle import (
        SemanticState,
        Target,
        catalog_allowances,
        changed_rows,
        compare_impact,
        damp,
        evaluate_candidate,
    )

    pg_root = data_root / "pg"
    ev_dir = data_root / "django/frame-evidence"
    alembic_cases = load_corpus(data_root / "alembic/corpus")
    alembic_refs = json.loads((REPO_ROOT / "benchmarks/alembic_38_rstar.json").read_bytes())

    def noop_budget():
        pass

    @dataclass
    class RoleAwareSandbox:
        pair: tuple
        name: str
        role: str
        keys: dict
        scope: tuple
        pre_data: dict

        def run(self, extraction, *, stock=False):
            cl = self.pair[0] if stock else replace(self.pair[1], log=LogTail(self.pair[1].log))
            r = execute(cl, self.name, self.role, extraction, self.keys, noop_budget, scope_tables=self.scope)
            require_replay_environment(r)
            if not stock:
                require_replay_evidence(r, native_required=True)
            return r

        def crosscheck(self, extraction):
            s_cl, o_cl = self.pair
            return dual_replay(
                (s_cl, replace(o_cl, log=LogTail(o_cl.log))),
                self.name,
                self.role,
                extraction,
                self.keys,
                noop_budget,
                self.scope,
            )[1]

        nonbinary = FrozenSandbox.nonbinary

    @dataclass
    class StockOnlySandbox:
        stk_cluster: object
        name: str
        role: str
        keys: dict
        scope: tuple
        pre_data: dict

        def run(self, extraction, *, stock=False):
            obs_dict = run_stock_observer_on_clone(
                self.stk_cluster,
                self.name,
                self.role,
                extraction,
                self.keys,
                noop_budget,
                scope_tables=self.scope,
                synthetic_tx_wrap=True,
                capture_post_catalog_and_data=True,
            )
            evts, meta = derive_events_from_stock(obs_dict, use_debug1=True, autocommit_scan_fallback=False)
            return build_stock_replay_adapter(obs_dict, evts, meta)

        nonbinary = FrozenSandbox.nonbinary

    results: list[dict] = []
    # Short 2-char worker directory name (`w0`..`w7`) keeps Unix socket path well below Linux 107-byte sun_path limit
    wtmp = tmp_root / f"w{worker_id}"
    if wtmp.exists():
        shutil.rmtree(wtmp)
    wtmp.mkdir(mode=0o700, parents=True)

    try:
        with boundary_protocol_installed() as orig_llm_authorise, ExitStack() as stack:
            stk = stack.enter_context(
                private_pg_instance(wtmp, pg_root, False, 27700 + worker_id * 2, [DJANGO_ROLE, ALEMBIC_ROLE])
            )
            obs = stack.enter_context(
                private_pg_instance(wtmp, pg_root, True, 27701 + worker_id * 2, [DJANGO_ROLE, ALEMBIC_ROLE])
            )
            pair = (stk, obs)

            for framework, op_id, items in op_groups:
                tmpl_name = "tmpl_r2d"
                token = guard._active_ids.set((op_id,))
                try:
                    if framework == "django":
                        role = DJANGO_ROLE
                        ev = load_django_evidence(ev_dir, op_id)
                        raw_ev = ev["raw"]
                        d_sql = ev["d_sql"]
                        rstar_sql = ev["rstar_sql"]
                        layer = ev["layer"]
                        pre_sql = schema_ddl(raw_ev["D"]["pre"])
                        variant = raw_ev["pre"]["variant"]
                        pre_fp = raw_ev["pre"]["first"]
                        states = []
                        for cl in pair:
                            def init_dj(conn):
                                with conn.transaction():
                                    for st_sql in pre_sql:
                                        conn.execute(st_sql)
                                    snap = snapshot(conn)
                                    if pre_fp and prestate_fingerprint(snap) != pre_fp:
                                        raise ValueError(f"prestate fingerprint mismatch for {op_id}")
                                    scope = prestate_scope(d_sql, snap)
                                    plan, keys = seed_plan(
                                        conn,
                                        set(scope.targets),
                                        op_id,
                                        variant,
                                        set(scope.non_null),
                                        set(scope.backfill),
                                        scope.new_foreign,
                                        seed_parents=scope.foreign_only,
                                        new_unique=scope.new_unique,
                                        inline_constants=scope.inline_constants,
                                    )
                                    load_seeds(conn, plan)
                                    states.append((keys, tuple(scope.case_tables), table_rows(conn, snap, keys)[0]))

                            cl.create_template(tmpl_name, role, init_dj, noop_budget)
                        stable_keys, scope_tables, pre_data = states[0]
                    else:
                        role = ALEMBIC_ROLE
                        acase = alembic_cases[op_id]
                        d_sql = acase.d_sql
                        ref_raw = alembic_refs[op_id]
                        rstar_sql = acase.d_sql if ref_raw == acase.native_sql else ref_raw
                        layer = acase.layer
                        states = []
                        for cl in pair:
                            def init_al(conn):
                                env = {
                                    "LC_ALL": "C",
                                    "PGHOST": str(cl.socket),
                                    "PGPORT": str(cl.port),
                                    "PGDATABASE": tmpl_name,
                                    "PGUSER": role,
                                    "PGCLIENTENCODING": "UTF8",
                                }
                                subprocess.run(
                                    [str(pg_root / "stock/bin/psql"), "-X", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                                    input=acase.pre_sql.encode("utf-8"),
                                    env=env,
                                    check=True,
                                    capture_output=True,
                                    timeout=90,
                                )
                                tables = tuple(tuple(n.split(".")) for n in sorted(acase.before_rows))
                                with conn.transaction():
                                    conn.execute("SET LOCAL IntervalStyle TO postgres")
                                    check_catalog(conn, snapshot(conn), acase.before_catalog, cl.admin)
                                snap = snapshot(conn)
                                keys = {}
                                for tbl in tables:
                                    pks = [tuple(cols) for kind, cols, *_ in keys_for(conn, tbl) if kind == "p"]
                                    keys[tbl] = pks[0]
                                scope = prestate_scope(acase.native_sql, snap)
                                states.append((keys, tuple(scope.case_tables), table_rows(conn, snap, keys)[0]))

                            cl.create_template(tmpl_name, role, init_al, noop_budget)
                        stable_keys, scope_tables, pre_data = states[0]

                    try:
                        box = RoleAwareSandbox(pair, tmpl_name, role, stable_keys, scope_tables, pre_data)
                        d_run = box.crosscheck(Extraction(d_sql, False, True, None))
                        r_run = box.crosscheck(Extraction(rstar_sql, False, True, None))
                        probes, _ = damp(box, d_run)
                        allowances = [*changed_rows(pre_data, d_run), *catalog_allowances(d_run, pre_data), *probes]
                        damp_target = Target(
                            SemanticState(d_run.post, d_run.data, d_run.other_counts),
                            tuple(allowances),
                            frozenset(e.table for e in probes if e.kind == "E1"),
                            (),
                        )

                        stk_box = StockOnlySandbox(stk, tmpl_name, role, stable_keys, scope_tables, pre_data)
                        d_stk = stk_box.run(Extraction(d_sql, False, True, None))
                        s_probes, _ = damp(stk_box, d_stk)
                        s_allowances = [
                            *changed_rows(pre_data, d_stk),
                            *catalog_allowances(d_stk, pre_data),
                            *s_probes,
                        ]
                        stk_damp_target = Target(
                            SemanticState(d_stk.post, d_stk.data, d_stk.other_counts),
                            tuple(s_allowances),
                            frozenset(e.table for e in s_probes if e.kind == "E1"),
                            (),
                        )

                        for item in items:
                            ext = Extraction(item["sql"], False, True, None)
                            llm_proto = check_strict_llm_protocol(
                                item["sql"], orig_llm_authorise, parse, ProtocolRejection
                            )

                            # 1. Engine A: MigObs (309-LOC C Kernel Probe)
                            t0_f2 = perf_counter()
                            obs_cluster = replace(obs, log=LogTail(obs.log))
                            f2_run = execute(
                                obs_cluster, tmpl_name, role, ext, stable_keys, noop_budget, scope_tables=scope_tables
                            )
                            require_replay_environment(f2_run)
                            if f2_run.transitions:
                                require_replay_evidence(f2_run, native_required=True)
                            f2_ms = (perf_counter() - t0_f2) * 1000.0

                            f2_score = score_replay(f2_run, d_run, r_run, layer)
                            if f2_run.exec_failure is not None or f2_score["class"] not in {"C3", "C4"}:
                                raise RuntimeError(
                                    f"R2-D item {item['item_id']} failed ground-truth validity check: "
                                    f"exec={f2_run.exec_failure}, class={f2_score['class']}, err={f2_run.first_error}"
                                )
                            if f2_score["class"] != item["expected_class"]:
                                raise RuntimeError(
                                    f"R2-D item {item['item_id']} ground-truth class {f2_score['class']} "
                                    f"!= expected {item['expected_class']}"
                                )

                            f2_ev_counts = dict(Counter(e.kind for e in f2_run.events))
                            f2_rstar_imp = compare_events(f2_run.events, r_run.events, layer)
                            f2_damp_imp = compare_impact(f2_run.events, damp_target)
                            f2_excess_kinds = sorted(
                                {k[0] for k in f2_rstar_imp.excess}
                                | ({"E2"} if f2_rstar_imp.excess_rows else set())
                            )
                            f2_verd = evaluate_candidate(f2_run, damp_target, item["sql"])
                            f2_csef = csef.synthesize(f2_run, f2_verd, damp_target, item["sql"])
                            f2_telem = extract_f2obs_kernel_telemetry(f2_run)

                            # 2. Engine B: Stock-PG Fallback v2 (100% unmodified stock_pg_observer_v2.py)
                            t0_sa = perf_counter()
                            stk_auto = run_stock_observer_on_clone(
                                stk,
                                tmpl_name,
                                role,
                                ext,
                                stable_keys,
                                noop_budget,
                                scope_tables=scope_tables,
                                synthetic_tx_wrap=False,
                                capture_post_catalog_and_data=False,
                            )
                            sa_ms = (perf_counter() - t0_sa) * 1000.0

                            t0_sw = perf_counter()
                            stk_wrap = run_stock_observer_on_clone(
                                stk,
                                tmpl_name,
                                role,
                                ext,
                                stable_keys,
                                noop_budget,
                                scope_tables=scope_tables,
                                synthetic_tx_wrap=True,
                                capture_post_catalog_and_data=True,
                            )
                            sw_ms = (perf_counter() - t0_sw) * 1000.0

                            stock_variants = {}
                            stk_v2_adapter = None
                            for vname, raw_obs, use_dbg, scan_fb, el_ms in (
                                ("stock_v2_autocommit_conservative", stk_auto, True, False, sa_ms),
                                ("stock_v2_autocommit_debug1_scan", stk_auto, True, True, sa_ms),
                                ("stock_v2_txwrap_views_only", stk_wrap, False, False, sw_ms),
                                ("stock_v2_txwrap_debug1_steelman", stk_wrap, True, False, sw_ms),
                            ):
                                s_events, s_meta = derive_events_from_stock(
                                    raw_obs, use_debug1=use_dbg, autocommit_scan_fallback=scan_fb
                                )
                                if vname == "stock_v2_txwrap_debug1_steelman":
                                    stk_v2_adapter = build_stock_replay_adapter(raw_obs, s_events, s_meta)
                                s_exec = raw_obs["exec_failure"]
                                s_rstar = (
                                    compare_events(s_events, r_run.events, layer) if s_exec is None else None
                                )
                                s_damp = (
                                    compare_impact(s_events, damp_target) if s_exec is None else None
                                )
                                s_excess = (
                                    sorted(
                                        {k[0] for k in s_rstar.excess}
                                        | ({"E2"} if s_rstar.excess_rows else set())
                                    )
                                    if s_rstar is not None
                                    else []
                                )
                                stock_variants[vname] = {
                                    "exec_failure": s_exec,
                                    "event_counts": dict(Counter(e.kind for e in s_events)),
                                    "rstar_low": s_rstar.low if s_rstar is not None else None,
                                    "rstar_excess_kinds": s_excess,
                                    "damp_low": s_damp.low if s_damp is not None else None,
                                    "autocommit_lock_gaps": s_meta["autocommit_lock_gaps"],
                                    "concurrent_ast_assumptions": s_meta["concurrent_ast_assumptions"],
                                    "nonconcurrent_lock_gaps": s_meta["nonconcurrent_lock_gaps"],
                                    "ambiguous_phase3": s_meta["ambiguous_phase3"],
                                    "elapsed_ms": round(el_ms, 3),
                                }

                            stk_verd = evaluate_candidate(stk_v2_adapter, stk_damp_target, item["sql"])
                            stk_csef = csef.synthesize(stk_v2_adapter, stk_verd, stk_damp_target, item["sql"])

                            debug_notices_cnt = sum(
                                1
                                for cap in stk_wrap["captures"]
                                for sev, _ in cap.notices
                                if sev == "DEBUG"
                            )
                            conc_caps = [cap for cap in stk_wrap["captures"] if cap.concurrent_op]
                            conc_locks_observed = sum(len(cap.locks_by_table) for cap in conc_caps)
                            total_locks_observed = sum(len(cap.locks_by_table) for cap in stk_wrap["captures"])

                            sv_main = stock_variants["stock_v2_txwrap_debug1_steelman"]
                            pres_exact = all(
                                (f2_ev_counts.get(k, 0) > 0) == (sv_main["event_counts"].get(k, 0) > 0)
                                for k in ("E1", "E2", "E3", "E4", "E5", "E6")
                            )
                            cnt_exact = all(
                                f2_ev_counts.get(k, 0) == sv_main["event_counts"].get(k, 0)
                                for k in ("E1", "E2", "E3", "E4", "E5", "E6")
                            )
                            f2_haz = not f2_rstar_imp.low
                            stk_haz = not sv_main["rstar_low"] if sv_main["rstar_low"] is not None else True

                            # 3. Slice S2 Transaction-Boundary Ablations (Outer-TX wrap & Client TX-stripping)
                            s2_ablations = None
                            if item["slice_id"] == "S2":
                                outer_probe = run_naive_outer_tx_probe(
                                    stk, tmpl_name, role, item["sql"], noop_budget
                                )
                                stripped_sql = strip_top_begin_commit(item["sql"])
                                stk_stripped = run_stock_observer_on_clone(
                                    stk,
                                    tmpl_name,
                                    role,
                                    Extraction(stripped_sql, False, True, None),
                                    stable_keys,
                                    noop_budget,
                                    scope_tables=scope_tables,
                                    synthetic_tx_wrap=True,
                                    capture_post_catalog_and_data=False,
                                )
                                str_evts, _ = derive_events_from_stock(stk_stripped, use_debug1=True)
                                str_rstar = (
                                    compare_events(str_evts, r_run.events, layer)
                                    if stk_stripped["exec_failure"] is None
                                    else None
                                )
                                s2_ablations = {
                                    "naive_outer_tx_wrap": outer_probe,
                                    "client_strip_begin_commit": {
                                        "exec_failure": stk_stripped["exec_failure"],
                                        "sqlstate": (stk_stripped["first_error"] or {}).get("sqlstate"),
                                        "event_counts": dict(Counter(e.kind for e in str_evts)),
                                        "rstar_low": str_rstar.low if str_rstar is not None else None,
                                        "false_negative_vs_f2obs": bool(
                                            f2_haz and str_rstar is not None and str_rstar.low
                                        ),
                                    },
                                }

                            results.append(
                                {
                                    "item_id": item["item_id"],
                                    "slice_id": item["slice_id"],
                                    "subslice": item["subslice"],
                                    "framework": item["framework"],
                                    "op_id": item["op_id"],
                                    "layer": layer,
                                    "expected_class": item["expected_class"],
                                    "boundary_mechanism": item["boundary_mechanism"],
                                    "source_variant": item["source_variant"],
                                    "tags": item["tags"],
                                    "sql_sha256": item["sql_sha256"],
                                    "strict_llm_protocol_gate": llm_proto,
                                    "f2obs": {
                                        "class": f2_score["class"],
                                        "subclasses": list(f2_score.get("subclasses", ())),
                                        "exec_failure": f2_run.exec_failure,
                                        "event_counts": f2_ev_counts,
                                        "rstar_low": f2_rstar_imp.low,
                                        "rstar_excess_kinds": f2_excess_kinds,
                                        "damp_low": f2_damp_imp.low,
                                        "online_pass": bool(f2_verd.v_zero_avoid),
                                        "csef_feedback": f2_csef,
                                        "kernel_telemetry": f2_telem,
                                        "elapsed_ms": round(f2_ms, 3),
                                    },
                                    "stock_v2": {
                                        **sv_main,
                                        "online_pass": bool(stk_verd.v_zero_avoid),
                                        "csef_feedback": stk_csef,
                                        "debug_notices_captured": debug_notices_cnt,
                                        "concurrent_stmt_count": len(conc_caps),
                                        "concurrent_pg_locks_observed": conc_locks_observed,
                                        "total_pg_locks_observed": total_locks_observed,
                                        "synth_alter_actions_count": len(stk_v2_adapter.raw),
                                    },
                                    "stock_variants": stock_variants,
                                    "comparison": {
                                        "exec_agree": sv_main["exec_failure"] == f2_run.exec_failure,
                                        "f2obs_hazard": f2_haz,
                                        "stock_v2_hazard": stk_haz,
                                        "hazard_agree": f2_haz == stk_haz,
                                        "online_pass_agree": bool(stk_verd.v_zero_avoid) == bool(f2_verd.v_zero_avoid),
                                        "event_presence_exact_match": pres_exact,
                                        "event_count_exact_match": cnt_exact,
                                        "csef_feedback_exact_match": stk_csef == f2_csef,
                                    },
                                    "s2_ablations": s2_ablations,
                                }
                            )
                    finally:
                        for cl in pair:
                            with cl.connect("postgres", cl.admin) as adm:
                                adm.execute(f"DROP DATABASE IF EXISTS {tmpl_name} WITH (FORCE)")
                finally:
                    guard._active_ids.reset(token)
    finally:
        shutil.rmtree(wtmp, ignore_errors=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("./data"))
    parser.add_argument(
        "--work-root",
        type=Path,
        default=Path("./data/boundary-output"),
    )
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    os.umask(0o077)
    setup_imports(args.data_root)

    from dataset_builder import build_r2d_450_dataset

    tmp_root = args.work_root / "tmp"
    tmp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    work_out = args.work_root / "work"
    work_out.mkdir(mode=0o700, parents=True, exist_ok=True)

    items = build_r2d_450_dataset(args.data_root)
    item_dicts = [{**it.to_meta_dict(), "sql": it.sql} for it in items]

    # Save deterministic dataset manifest (without private paths)
    with (work_out / "r2_d_dataset_450.jsonl").open("w", encoding="utf-8") as fh:
        for d in item_dicts:
            fh.write(json.dumps(d, sort_keys=True) + "\n")

    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for d in item_dicts:
        grouped[(d["framework"], d["op_id"])].append(d)

    sorted_groups = sorted(grouped.items(), key=lambda kv: len(kv[1]), reverse=True)
    shards: list[list[tuple]] = [[] for _ in range(args.workers)]
    loads = [0] * args.workers
    for (fw, op_id), grp_items in sorted_groups:
        idx = min(range(args.workers), key=lambda i: loads[i])
        shards[idx].append((fw, op_id, grp_items))
        loads[idx] += len(grp_items) + 1

    t0 = monotonic()
    all_records: list[dict] = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(
                evaluate_shard_r2d, wid, str(args.data_root), str(tmp_root), shards[wid]
            ): wid
            for wid in range(args.workers)
            if shards[wid]
        }
        for fut in as_completed(futs):
            wid = futs[fut]
            res = fut.result()
            print(f"Worker {wid} finished {len(res)} items", flush=True)
            all_records.extend(res)

    order_idx = {d["item_id"]: idx for idx, d in enumerate(item_dicts)}
    all_records.sort(key=lambda r: order_idx[r["item_id"]])
    wall = monotonic() - t0

    # Clean empty tmp_root children if any
    for child in list(tmp_root.iterdir()):
        shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)

    with (work_out / "r2_d_records_450.jsonl").open("w", encoding="utf-8") as fh:
        for r in all_records:
            fh.write(json.dumps(r, sort_keys=True) + "\n")

    (work_out / "r2_d_run_meta.json").write_text(
        json.dumps({"wall_seconds": round(wall, 3), "total_items": len(all_records)}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"wall_seconds": round(wall, 3), "total_items": len(all_records)}, sort_keys=True))


if __name__ == "__main__":
    main()
