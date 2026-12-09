"""Honest Stock-PG 16.15 physical observer and ablation against F2OBS (E1-E6).

Captures ONLY signals available in unpatched upstream PostgreSQL 16.15:
  1. pg_class.relfilenode / OID / storage-size deltas (E1),
  2. ctid / xmin tuple-version deltas on the 8 seed rows (E2),
  3. pre-commit pg_locks relation locks (with explicit autocommit visibility tracking),
  4. SET client_min_messages = DEBUG1 client diagnostics ('rewriting table',
     'verifying table', 'validating foreign key constraint',
     'existing constraints on column ... are sufficient ...',
     'building index ... on table ...'),
  5. pg_stat_xact_all_tables / pg_stat_all_tables sequential scan and tuple deltas.

Evaluates both:
  - Native single-script execution (autocommit-preserving, identical to F2OBS), and
  - Synthetic BEGIN...COMMIT lock-trapping execution (wrapping non-CONCURRENTLY
    statements so pg_locks and pg_stat_xact_all_tables remain readable pre-commit,
    matching the technique used by dynamic tools such as eugene trace and migrate-safe).
"""

import sys

sys.dont_write_bytecode = True

from dataclasses import dataclass
import re
from typing import Iterable

RE_REWRITING_TABLE = re.compile(r'^rewriting table "(.+)"$')
RE_VERIFYING_TABLE = re.compile(r'^verifying table "(.+)"$')
RE_VALIDATING_FK = re.compile(r'^validating foreign key constraint "(.+)"$')
RE_PROVED_NOT_NULL = re.compile(
    r'^existing constraints on column "(.+)\.([^.]+)" are sufficient to prove that it does not contain nulls$'
)
RE_BUILDING_INDEX = re.compile(r'^building index "(.+)" on table "(.+)"')
RE_IMPLICIT_UNIQUE_INDEX = re.compile(
    r'^ALTER TABLE / ADD (?:UNIQUE|PRIMARY KEY|EXCLUDE) will create implicit index "(.+)" for table "(.+)"$'
)
TID_RE = re.compile(r"^\((\d+),(\d+)\)$")

BLOCKING_LOCKS = frozenset(
    {"ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"}
)
TX_CONTROL_NODES = frozenset({"TransactionStmt"})


@dataclass(frozen=True)
class TableMeta:
    oid: int
    schema: str
    relname: str
    relfilenode: int
    relpages: int
    size_bytes: int

    @property
    def fqname(self) -> str:
        return f"{self.schema}.{self.relname}"


@dataclass(frozen=True)
class IndexMeta:
    oid: int
    table_oid: int
    schema: str
    relname: str
    relfilenode: int
    indisvalid: bool
    indexdef: str


@dataclass(frozen=True)
class ConstraintMeta:
    oid: int
    conrelid: int
    confrelid: int
    conname: str
    contype: str
    convalidated: bool
    condef: str
    conbin: str


@dataclass(frozen=True)
class ColumnMeta:
    table_oid: int
    attnum: int
    attname: str
    atttypid: int
    atttypmod: int
    attnotnull: bool


@dataclass(frozen=True)
class StatRow:
    seq_scan: int
    seq_tup_read: int
    idx_scan: int
    idx_tup_fetch: int
    n_tup_ins: int
    n_tup_upd: int
    n_tup_del: int


@dataclass(frozen=True)
class StateSnapshot:
    tables_by_oid: dict[int, TableMeta]
    tables_by_name: dict[tuple[str, str], TableMeta]
    indexes_by_oid: dict[int, IndexMeta]
    constraints_by_oid: dict[int, ConstraintMeta]
    columns_by_table: dict[int, dict[int, ColumnMeta]]
    seed_versions: dict[str, dict[str, tuple[tuple[int, int], str]]]
    stats_by_oid: dict[int, StatRow]


@dataclass(frozen=True)
class StatementCapture:
    number: int
    sql: str
    node_type: str
    concurrent_index: bool
    tx_before: str
    tx_after: str
    synthetic_tx_wrapped: bool
    autocommit_lock_gap: bool
    inerror_observation_gap: bool
    locks_by_table: dict[str, tuple[str, ...]]
    notices: tuple[tuple[str, str], ...]
    before: StateSnapshot
    after: StateSnapshot | None


def _qualified(parts: Iterable[str]) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def capture_state(
    conn,
    stable_keys: dict[tuple[str, str], tuple[str, ...]],
    seed_rank_by_key: dict[str, dict[str, str]],
    *,
    in_xact: bool,
) -> StateSnapshot:
    if not in_xact:
        conn.execute("SELECT pg_stat_force_next_flush()")
        conn.execute("SELECT 1")
        conn.execute("SELECT pg_stat_clear_snapshot()")

    tables_by_oid: dict[int, TableMeta] = {}
    tables_by_name: dict[tuple[str, str], TableMeta] = {}
    for oid, nsp, rel, rfn, pages, sz in conn.execute(
        """
        SELECT c.oid::int, n.nspname, c.relname,
               pg_catalog.pg_relation_filenode(c.oid)::bigint,
               c.relpages::int,
               pg_catalog.pg_relation_size(c.oid)::bigint
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r'
          AND c.oid >= 16384
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
        ORDER BY c.oid
        """
    ).fetchall():
        tm = TableMeta(oid, nsp, rel, int(rfn or 0), int(pages), int(sz))
        tables_by_oid[oid] = tm
        tables_by_name[(nsp, rel)] = tm

    indexes_by_oid: dict[int, IndexMeta] = {}
    for oid, indrelid, nsp, rel, rfn, valid, idxdef in conn.execute(
        """
        SELECT ic.oid::int, i.indrelid::int, n.nspname, ic.relname,
               pg_catalog.pg_relation_filenode(ic.oid)::bigint,
               i.indisvalid,
               pg_catalog.pg_get_indexdef(ic.oid)
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = ic.relnamespace
        WHERE ic.oid >= 16384
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        ORDER BY ic.oid
        """
    ).fetchall():
        indexes_by_oid[oid] = IndexMeta(
            oid, indrelid, nsp, rel, int(rfn or 0), bool(valid), idxdef or ""
        )

    constraints_by_oid: dict[int, ConstraintMeta] = {}
    for oid, conrelid, confrelid, conname, contype, valid, condef, conbin in conn.execute(
        """
        SELECT k.oid::int, k.conrelid::int, k.confrelid::int, k.conname, k.contype,
               k.convalidated,
               pg_catalog.pg_get_constraintdef(k.oid),
               coalesce(k.conbin::text, '')
        FROM pg_catalog.pg_constraint k
        JOIN pg_catalog.pg_namespace n ON n.oid = k.connamespace
        WHERE k.conrelid >= 16384
          AND k.contype IN ('c', 'f', 'u', 'p', 'x')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        ORDER BY k.oid
        """
    ).fetchall():
        constraints_by_oid[oid] = ConstraintMeta(
            oid, conrelid, confrelid, conname, contype, bool(valid), condef or "", conbin or ""
        )

    columns_by_table: dict[int, dict[int, ColumnMeta]] = {}
    for relid, attnum, attname, typid, typmod, notnull in conn.execute(
        """
        SELECT a.attrelid::int, a.attnum::int, a.attname,
               a.atttypid::int, a.atttypmod::int, a.attnotnull
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
        WHERE c.relkind = 'r' AND c.oid >= 16384
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attrelid, a.attnum
        """
    ).fetchall():
        columns_by_table.setdefault(relid, {})[attnum] = ColumnMeta(
            relid, attnum, attname, typid, typmod, bool(notnull)
        )

    stat_view = "pg_catalog.pg_stat_xact_all_tables" if in_xact else "pg_catalog.pg_stat_all_tables"
    stats_by_oid: dict[int, StatRow] = {}
    for relid, seq_scan, seq_tup, idx_scan, idx_tup, ins, upd, dele in conn.execute(
        f"""
        SELECT relid::int,
               coalesce(seq_scan, 0)::bigint,
               coalesce(seq_tup_read, 0)::bigint,
               coalesce(idx_scan, 0)::bigint,
               coalesce(idx_tup_fetch, 0)::bigint,
               coalesce(n_tup_ins, 0)::bigint,
               coalesce(n_tup_upd, 0)::bigint,
               coalesce(n_tup_del, 0)::bigint
        FROM {stat_view}
        WHERE relid >= 16384
        """
    ).fetchall():
        stats_by_oid[relid] = StatRow(
            int(seq_scan), int(seq_tup), int(idx_scan), int(idx_tup), int(ins), int(upd), int(dele)
        )

    seed_versions: dict[str, dict[str, tuple[tuple[int, int], str]]] = {}
    for tbl_tuple, key_cols in stable_keys.items():
        fq = ".".join(tbl_tuple)
        tm = tables_by_name.get(tbl_tuple)
        if tm is None:
            continue
        col_names = {cm.attname for cm in columns_by_table.get(tm.oid, {}).values()}
        if not set(key_cols) <= col_names:
            continue
        exprs = ", ".join(_qualified((c,)) + "::text" for c in key_cols)
        rows = conn.execute(
            f"SELECT ctid::text, xmin::text, {exprs} FROM {_qualified(tbl_tuple)}"
        ).fetchall()
        known_ranks = seed_rank_by_key.get(fq)
        if known_ranks is None:
            # Initialise pre-state seed ranks in exact bytewise stable-key order (matching F2OBS).
            known_ranks = {}
            sorted_rows = sorted(
                rows,
                key=lambda r: tuple((v.encode("utf-8") if v is not None else b"") for v in r[2:]),
            )
            for idx, r in enumerate(sorted_rows, 1):
                key_hex = ":".join((v.encode("utf-8").hex() or "-") if v is not None else "!" for v in r[2:])
                known_ranks[key_hex] = f"{fq}:{idx}"
            seed_rank_by_key[fq] = known_ranks
        tbl_map: dict[str, tuple[tuple[int, int], str]] = {}
        for ctid_txt, xmin_txt, *vals in rows:
            m = TID_RE.fullmatch(ctid_txt)
            if not m:
                continue
            tid = (int(m.group(1)), int(m.group(2)))
            key_hex = ":".join((v.encode("utf-8").hex() or "-") if v is not None else "!" for v in vals)
            row_id = known_ranks.get(key_hex)
            if row_id is not None:
                tbl_map[row_id] = (tid, str(xmin_txt))
        seed_versions[fq] = tbl_map

    return StateSnapshot(
        tables_by_oid=tables_by_oid,
        tables_by_name=tables_by_name,
        indexes_by_oid=indexes_by_oid,
        constraints_by_oid=constraints_by_oid,
        columns_by_table=columns_by_table,
        seed_versions=seed_versions,
        stats_by_oid=stats_by_oid,
    )


def query_relation_locks(conn, pid: int) -> dict[str, tuple[str, ...]]:
    rows = conn.execute(
        """
        SELECT n.nspname || '.' || c.relname, l.mode
        FROM pg_catalog.pg_locks l
        JOIN pg_catalog.pg_class c ON c.oid = l.relation
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE l.pid = %s
          AND l.granted
          AND l.locktype = 'relation'
          AND l.database = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())
          AND c.relkind IN ('r', 'p')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        ORDER BY 1, 2
        """,
        (pid,),
    ).fetchall()
    grouped: dict[str, list[str]] = {}
    for fq, mode in rows:
        grouped.setdefault(fq, []).append(mode)
    return {fq: tuple(sorted(set(modes))) for fq, modes in grouped.items()}


def run_stock_observer_on_clone(
    cluster,
    template_name: str,
    role: str,
    extraction,
    stable_keys: dict[tuple[str, str], tuple[str, ...]],
    assert_budget,
    *,
    scope_tables=None,
    synthetic_tx_wrap: bool = False,
) -> dict:
    """Execute extraction on an unpatched stock PG16.15 clone and collect all Stock-PG signals."""
    import psycopg
    from psycopg.pq import TransactionStatus
    from catalog import snapshot
    from protocol import ProtocolRejection, authorise
    from replay import (
        LIBPQ_OPTIONS,
        binding_for_statement,
        build_binding,
        c1,
        forbidden_dependencies,
        identifier,
        parse_extraction,
        postgres_environment_failure,
    )
    from score import EvidenceError

    statements, early, error = parse_extraction(extraction)
    if early is not None:
        return {
            "exec_failure": early,
            "first_error": error,
            "captures": (),
            "initial_tables": {},
            "synthetic_tx_wrap": synthetic_tx_wrap,
        }
    try:
        instructions = [(stmt, authorise(stmt)) for stmt in statements]
    except ProtocolRejection as err:
        return {
            "exec_failure": "C1a",
            "first_error": {"source": "protocol", "message": str(err)},
            "captures": (),
            "initial_tables": {},
            "synthetic_tx_wrap": synthetic_tx_wrap,
        }

    with cluster.clone(template_name, role, assert_budget) as dbname:
        with cluster.connect(dbname, cluster.admin) as admin:
            before_cat = snapshot(admin)
            scope = None
            if scope_tables is not None:
                by_name = {name: oid for oid, name in before_cat.tables.items()}
                scope = [by_name[tuple(name)] for name in scope_tables if tuple(name) in by_name]
            blocking = forbidden_dependencies(admin, scope)
            if blocking:
                return {
                    "exec_failure": "C1a",
                    "first_error": {
                        "source": "protocol",
                        "message": "unregistered binding dependency: " + "; ".join(blocking),
                    },
                    "captures": (),
                    "initial_tables": {},
                    "synthetic_tx_wrap": synthetic_tx_wrap,
                }
        try:
            registry = build_binding(before_cat, instructions)
        except ProtocolRejection as err:
            return {
                "exec_failure": "C1a",
                "first_error": {"source": "protocol", "message": str(err)},
                "captures": (),
                "initial_tables": {},
                "synthetic_tx_wrap": synthetic_tx_wrap,
            }

        socket_dir = cluster.socket.resolve()
        options = LIBPQ_OPTIONS + " -c client_min_messages=debug1"
        notices_buf: list[tuple[str, str]] = []
        captures: list[StatementCapture] = []
        seed_rank_by_key: dict[str, dict[str, str]] = {}
        first_error = None
        open_transaction = False

        with psycopg.connect(
            host=str(socket_dir),
            port=cluster.port,
            dbname=dbname,
            user=role,
            application_name="stock-pg-observer",
            connect_timeout=5,
            options=options,
            autocommit=True,
            cursor_factory=psycopg.ClientCursor,
            client_encoding="UTF8",
        ) as conn:
            conn.add_notice_handler(
                lambda diag: notices_buf.append(
                    (diag.severity_nonlocalized or "", diag.message_primary or "")
                )
            )
            pid = conn.info.backend_pid
            initial_state = capture_state(conn, stable_keys, seed_rank_by_key, in_xact=False)
            initial_tables = {
                oid: tm.fqname for oid, tm in initial_state.tables_by_oid.items()
            }
            prev_state = initial_state

            for stmt, registered in instructions:
                assert_budget()
                tx_before_status = conn.info.transaction_status
                tx_before = tx_before_status.name
                try:
                    binding_for_statement(registered, stmt, registry)
                except ProtocolRejection as err:
                    first_error = {
                        "source": "protocol",
                        "message": str(err),
                        "statement_number": stmt.number,
                    }
                    break

                node_type = type(stmt.node).__name__
                wrap_this = (
                    synthetic_tx_wrap
                    and tx_before_status == TransactionStatus.IDLE
                    and node_type not in TX_CONTROL_NODES
                    and not bool(stmt.concurrent_index)
                )

                if wrap_this:
                    conn.execute("BEGIN")
                    before_snap = capture_state(conn, stable_keys, seed_rank_by_key, in_xact=True)
                else:
                    before_snap = prev_state

                notices_buf.clear()
                try:
                    conn.execute(stmt.sql)
                except psycopg.Error as err:
                    timed_out = err.sqlstate in {"57014", "55P03"} and "timeout" in (
                        err.diag.message_primary or ""
                    ).lower()
                    if postgres_environment_failure(err.sqlstate, timeout=timed_out):
                        raise EvidenceError(
                            f"stock observer replay interrupted: {err.sqlstate}",
                            original=type(err).__name__,
                        ) from err
                    first_error = {
                        "source": "postgres",
                        "sqlstate": err.sqlstate,
                        "sql": stmt.sql,
                        "statement_number": stmt.number,
                        "statement_count": len(statements),
                        "in_explicit_transaction": tx_before_status == TransactionStatus.INTRANS,
                        "concurrent_index": bool(stmt.concurrent_index),
                        "timeout": timed_out,
                        "message": err.diag.message_primary,
                    }
                    stmt_notices = tuple(notices_buf)
                    if conn.info.transaction_status != TransactionStatus.IDLE:
                        conn.execute("ROLLBACK")
                    captures.append(
                        StatementCapture(
                            number=stmt.number,
                            sql=stmt.sql,
                            node_type=node_type,
                            concurrent_index=bool(stmt.concurrent_index),
                            tx_before=tx_before,
                            tx_after="INERROR",
                            synthetic_tx_wrapped=wrap_this,
                            autocommit_lock_gap=False,
                            inerror_observation_gap=True,
                            locks_by_table={},
                            notices=stmt_notices,
                            before=before_snap,
                            after=None,
                        )
                    )
                    break

                stmt_notices = tuple(notices_buf)
                raw_after_status = conn.info.transaction_status

                if wrap_this:
                    locks = query_relation_locks(conn, pid)
                    after_snap = capture_state(conn, stable_keys, seed_rank_by_key, in_xact=True)
                    conn.execute("COMMIT")
                    effective_tx_after = "IDLE"
                    autocommit_gap = False
                    prev_state = capture_state(conn, stable_keys, seed_rank_by_key, in_xact=False)
                else:
                    effective_tx_after = raw_after_status.name
                    in_xact_now = raw_after_status == TransactionStatus.INTRANS
                    locks = query_relation_locks(conn, pid)
                    autocommit_gap = not in_xact_now and node_type not in TX_CONTROL_NODES
                    after_snap = capture_state(
                        conn, stable_keys, seed_rank_by_key, in_xact=in_xact_now
                    )
                    prev_state = after_snap

                captures.append(
                    StatementCapture(
                        number=stmt.number,
                        sql=stmt.sql,
                        node_type=node_type,
                        concurrent_index=bool(stmt.concurrent_index),
                        tx_before=tx_before,
                        tx_after=effective_tx_after,
                        synthetic_tx_wrapped=wrap_this,
                        autocommit_lock_gap=autocommit_gap,
                        inerror_observation_gap=False,
                        locks_by_table=locks,
                        notices=stmt_notices,
                        before=before_snap,
                        after=after_snap,
                    )
                )

            open_transaction = conn.info.transaction_status != TransactionStatus.IDLE
            if open_transaction:
                conn.execute("ROLLBACK")

        run_failure = c1(
            timeout=bool(first_error and first_error.get("timeout")),
            rejected=bool(first_error and first_error["source"] == "protocol"),
            first_error=first_error,
            open_transaction=open_transaction,
        )
        return {
            "exec_failure": run_failure,
            "first_error": first_error,
            "captures": tuple(captures),
            "initial_tables": initial_tables,
            "synthetic_tx_wrap": synthetic_tx_wrap,
        }


def _resolve_relname_to_original(
    relname: str,
    live_oid_to_orig: dict[int, str],
    snap: StateSnapshot,
) -> str | None:
    matches = [
        live_oid_to_orig[oid]
        for oid, tm in snap.tables_by_oid.items()
        if tm.relname == relname and oid in live_oid_to_orig
    ]
    return matches[0] if len(matches) == 1 else None


def derive_events_from_stock(
    observation: dict,
    *,
    use_debug1: bool,
    autocommit_scan_fallback: bool = False,
) -> tuple[tuple, dict]:
    """Decode score.Event tuple from Stock-PG captures without any F2OBS kernel records."""
    from catalog import constraint_expr, index_definition
    from observations import check_definition
    from score import Event

    def _norm_idx(sql_def: str):
        try:
            return index_definition(sql_def)
        except ModuleNotFoundError:
            return sql_def

    def _norm_con(sql_def: str):
        try:
            return constraint_expr(sql_def)
        except ModuleNotFoundError:
            return sql_def

    if observation["exec_failure"] is not None:
        return (), {"autocommit_lock_gaps": 0, "ambiguous_phase3": 0}

    initial_tables: dict[int, str] = dict(observation["initial_tables"])
    live_oid_to_orig: dict[int, str] = dict(initial_tables)
    existing = set(initial_tables.values())

    events: list[Event] = []
    autocommit_gaps = 0
    ambiguous_phase3 = 0
    serial = 0

    for cap in observation["captures"]:
        if cap.after is None:
            continue
        if cap.autocommit_lock_gap:
            autocommit_gaps += 1
        before, after = cap.before, cap.after

        # Track live table OIDs across DROP + CREATE same-name replacement (E1).
        e1_tables_this_stmt: set[str] = set()
        dropped_by_cur_name: dict[tuple[str, str], int] = {}
        for oid, b_tm in before.tables_by_oid.items():
            if oid in live_oid_to_orig and oid not in after.tables_by_oid:
                dropped_by_cur_name[(b_tm.schema, b_tm.relname)] = oid
        for oid, a_tm in after.tables_by_oid.items():
            if oid not in before.tables_by_oid:
                key = (a_tm.schema, a_tm.relname)
                if key in dropped_by_cur_name:
                    old_oid = dropped_by_cur_name.pop(key)
                    orig_name = live_oid_to_orig[old_oid]
                    live_oid_to_orig[oid] = orig_name
                    e1_tables_this_stmt.add(orig_name)
                    serial += 1
                    events.append(
                        Event("E1", orig_name, f"stock:s{cap.number}:{serial}", cap.number, reason="replacement")
                    )

        # Parse DEBUG1 notices if enabled.
        rewritten_relnames: set[str] = set()
        verified_relnames: set[str] = set()
        validated_fks: list[str] = []
        proved_not_null: set[tuple[str, str]] = set()
        built_indexes: list[tuple[str, str]] = []
        if use_debug1:
            for sev, msg in cap.notices:
                if sev != "DEBUG":
                    continue
                if m := RE_REWRITING_TABLE.match(msg):
                    rewritten_relnames.add(m.group(1))
                elif m := RE_VERIFYING_TABLE.match(msg):
                    verified_relnames.add(m.group(1))
                elif m := RE_VALIDATING_FK.match(msg):
                    validated_fks.append(m.group(1))
                elif m := RE_PROVED_NOT_NULL.match(msg):
                    proved_not_null.add((m.group(1), m.group(2)))
                elif m := RE_BUILDING_INDEX.match(msg):
                    built_indexes.append((m.group(1), m.group(2)))

        # Map current fqname -> original table fqname for lock lookups.
        cur_fq_to_orig: dict[str, str] = {}
        for oid, orig_name in live_oid_to_orig.items():
            tm = after.tables_by_oid.get(oid) or before.tables_by_oid.get(oid)
            if tm is not None:
                cur_fq_to_orig[tm.fqname] = orig_name

        orig_locks: dict[str, set[str]] = {}
        for cur_fq, modes in cap.locks_by_table.items():
            orig = cur_fq_to_orig.get(cur_fq, cur_fq)
            orig_locks.setdefault(orig, set()).update(modes)

        def has_blocking_lock(orig_tbl: str) -> bool:
            if BLOCKING_LOCKS.intersection(orig_locks.get(orig_tbl, ())):
                return True
            return bool(cap.autocommit_lock_gap and autocommit_scan_fallback)

        # 1. E1: relfilenode change or storage truncation or DEBUG1 rewriting table.
        for oid, orig_name in list(live_oid_to_orig.items()):
            if orig_name not in existing or orig_name in e1_tables_this_stmt:
                continue
            b_tm = before.tables_by_oid.get(oid)
            a_tm = after.tables_by_oid.get(oid)
            if b_tm is None or a_tm is None:
                continue
            rfn_changed = b_tm.relfilenode != a_tm.relfilenode
            debug_rewrote = use_debug1 and (a_tm.relname in rewritten_relnames or b_tm.relname in rewritten_relnames)
            b_seeds = before.seed_versions.get(orig_name, {})
            a_seeds = after.seed_versions.get(orig_name, {})
            b_stat = before.stats_by_oid.get(oid, StatRow(0, 0, 0, 0, 0, 0, 0))
            a_stat = after.stats_by_oid.get(oid, StatRow(0, 0, 0, 0, 0, 0, 0))
            truncated = (
                bool(b_seeds)
                and not a_seeds
                and (a_stat.n_tup_del - b_stat.n_tup_del) == 0
                and a_tm.size_bytes == 0
            )
            if rfn_changed or debug_rewrote or truncated:
                e1_tables_this_stmt.add(orig_name)
                serial += 1
                events.append(
                    Event("E1", orig_name, f"stock:s{cap.number}:{serial}", cap.number, reason="relfilenode")
                )

        # 2. E2: ctid / xmin tuple-version changes on tables NOT rewritten in this statement.
        for orig_name in sorted(existing):
            if orig_name in e1_tables_this_stmt:
                continue
            b_seeds = before.seed_versions.get(orig_name)
            a_seeds = after.seed_versions.get(orig_name)
            if b_seeds is None or a_seeds is None:
                continue
            changed_rows = set()
            for row_id, b_ver in b_seeds.items():
                a_ver = a_seeds.get(row_id)
                if a_ver != b_ver:
                    changed_rows.add(row_id)
            for row_id in set(a_seeds) - set(b_seeds):
                changed_rows.add(row_id)
            if changed_rows:
                serial += 1
                events.append(
                    Event(
                        "E2",
                        orig_name,
                        f"stock:s{cap.number}:{serial}",
                        cap.number,
                        rows=frozenset(changed_rows),
                        reason="ctid_xmin_delta",
                    )
                )

        # 3. E3: Index builds on existing tables under blocking lock.
        candidate_indexes: list[IndexMeta] = []
        seen_idx_oids: set[int] = set()
        for idx_oid, a_idx in after.indexes_by_oid.items():
            b_idx = before.indexes_by_oid.get(idx_oid)
            if b_idx is None or b_idx.relfilenode != a_idx.relfilenode:
                candidate_indexes.append(a_idx)
                seen_idx_oids.add(idx_oid)
        if use_debug1 and built_indexes:
            by_relname = {
                (a_idx.relname, after.tables_by_oid.get(a_idx.table_oid, TableMeta(0, "", "", 0, 0, 0)).relname): a_idx
                for a_idx in after.indexes_by_oid.values()
            }
            for idx_name, tbl_name in built_indexes:
                a_idx = by_relname.get((idx_name, tbl_name))
                if a_idx is not None and a_idx.oid not in seen_idx_oids:
                    candidate_indexes.append(a_idx)
                    seen_idx_oids.add(a_idx.oid)
        for a_idx in candidate_indexes:
            orig_tbl = live_oid_to_orig.get(a_idx.table_oid)
            if orig_tbl not in existing:
                continue
            if has_blocking_lock(orig_tbl):
                serial += 1
                events.append(
                    Event(
                        "E3",
                        orig_tbl,
                        f"stock:s{cap.number}:{serial}",
                        cap.number,
                        target=_norm_idx(a_idx.indexdef),
                        reason="build",
                    )
                )

        # 4. E4 (Foreign Key validation under blocking lock on either endpoint).
        fk_candidates: list[ConstraintMeta] = []
        if use_debug1:
            if validated_fks:
                fk_by_name = [
                    k for k in after.constraints_by_oid.values() if k.contype == "f" and k.conname in validated_fks
                ]
                fk_candidates.extend(fk_by_name)
        else:
            # Views-only: detect FK newly created as convalidated=true, OR validated from false->true.
            for k_oid, a_con in after.constraints_by_oid.items():
                if a_con.contype != "f" or not a_con.convalidated:
                    continue
                b_con = before.constraints_by_oid.get(k_oid)
                if b_con is None or not b_con.convalidated:
                    fk_candidates.append(a_con)

        for a_con in fk_candidates:
            child_orig = live_oid_to_orig.get(a_con.conrelid)
            parent_orig = live_oid_to_orig.get(a_con.confrelid, f"new:{a_con.confrelid}")
            if child_orig not in existing:
                continue
            blocking_eps = frozenset(
                ep for ep in (child_orig, parent_orig) if ep in existing and has_blocking_lock(ep)
            )
            if blocking_eps:
                serial += 1
                events.append(
                    Event(
                        "E4",
                        child_orig,
                        f"stock:s{cap.number}:{serial}",
                        cap.number,
                        target=_norm_con(a_con.condef),
                        blocking=blocking_eps,
                        reason="foreign key",
                    )
                )

        # 5. Phase-3 scans: E4 (CHECK), E5 (SET NOT NULL), E6 (ALTER TYPE verify without rewrite).
        for oid, orig_name in list(live_oid_to_orig.items()):
            if orig_name not in existing:
                continue
            a_tm = after.tables_by_oid.get(oid)
            if a_tm is None or not has_blocking_lock(orig_name):
                continue

            b_stat = before.stats_by_oid.get(oid, StatRow(0, 0, 0, 0, 0, 0, 0))
            a_stat = after.stats_by_oid.get(oid, StatRow(0, 0, 0, 0, 0, 0, 0))
            seq_scan_delta = a_stat.seq_scan - b_stat.seq_scan

            if use_debug1:
                phase3_scanned = (a_tm.relname in verified_relnames) or (a_tm.relname in rewritten_relnames)
            else:
                phase3_scanned = seq_scan_delta > 0

            if not phase3_scanned:
                continue

            b_cols = before.columns_by_table.get(oid, {})
            a_cols = after.columns_by_table.get(oid, {})
            col_names = {num: cm.attname for num, cm in (a_cols | b_cols).items()}

            # E4 CHECK constraints newly added/validated in this statement during Phase-3 scan:
            new_valid_checks = []
            for k_oid, a_con in after.constraints_by_oid.items():
                if a_con.conrelid != oid or a_con.contype != "c" or not a_con.convalidated:
                    continue
                b_con = before.constraints_by_oid.get(k_oid)
                if b_con is None or not b_con.convalidated:
                    new_valid_checks.append(a_con)

            # E5 columns transitioning attnotnull False -> True (excluding columns proved by DEBUG1):
            new_not_null_cols = []
            for attnum, a_cm in a_cols.items():
                b_cm = b_cols.get(attnum)
                if b_cm is not None and not b_cm.attnotnull and a_cm.attnotnull:
                    if use_debug1 and (a_tm.relname, a_cm.attname) in proved_not_null:
                        continue
                    new_not_null_cols.append(a_cm)

            # E6 columns changing type without heap rewrite (E1):
            type_changed_cols = []
            if orig_name not in e1_tables_this_stmt:
                for attnum, a_cm in a_cols.items():
                    b_cm = b_cols.get(attnum)
                    if b_cm is not None and (b_cm.atttypid, b_cm.atttypmod) != (a_cm.atttypid, a_cm.atttypmod):
                        type_changed_cols.append(a_cm)

            causes_active = sum(bool(x) for x in (new_valid_checks, new_not_null_cols, type_changed_cols))
            if causes_active > 1:
                ambiguous_phase3 += 1

            for a_con in new_valid_checks:
                serial += 1
                target = (
                    check_definition(a_con.conbin, col_names)
                    if a_con.conbin
                    else _norm_con(a_con.condef)
                )
                events.append(
                    Event(
                        "E4",
                        orig_name,
                        f"stock:s{cap.number}:{serial}",
                        cap.number,
                        target=target,
                        blocking=frozenset({orig_name}),
                        reason="check",
                    )
                )

            for a_cm in new_not_null_cols:
                serial += 1
                events.append(
                    Event(
                        "E5",
                        orig_name,
                        f"stock:s{cap.number}:{serial}",
                        cap.number,
                        target=a_cm.attname,
                        reason="rewrite" if orig_name in e1_tables_this_stmt else "verify",
                    )
                )

            if orig_name not in e1_tables_this_stmt and not new_valid_checks and not new_not_null_cols:
                for a_cm in type_changed_cols:
                    serial += 1
                    events.append(
                        Event(
                            "E6",
                            orig_name,
                            f"stock:s{cap.number}:{serial}",
                            cap.number,
                            target=(a_cm.attname, "alter_phase3"),
                            blocking=frozenset({orig_name}),
                            reason="verify",
                        )
                    )

    return tuple(events), {
        "autocommit_lock_gaps": autocommit_gaps,
        "ambiguous_phase3": ambiguous_phase3,
    }
