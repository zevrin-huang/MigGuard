"""Private, non-superuser PostgreSQL template/clone replay and scoring."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Timer
from uuid import uuid4
import re

from catalog import snapshot, table_rows
from feedback import extract_answer
from observations import normalized_events, read_log, verify_boundaries, verify_event_sources, verify_event_stream
from prompts import qualified
from protocol import ProtocolRejection, authorise, parse
from score import EvidenceError, c1, classify, compare_catalog, compare_data, compare_events
from technical import stop_if_disk_full, technical_boundary


SESSION = {
    "search_path": "public", "TimeZone": "UTC", "DateStyle": "ISO,YMD",
    "IntervalStyle": "iso_8601", "extra_float_digits": "3", "bytea_output": "hex",
    "standard_conforming_strings": "on", "statement_timeout": "60000",
    "max_parallel_workers_per_gather": "0", "max_parallel_maintenance_workers": "0",
    "jit": "off",
}
LIBPQ_OPTIONS = " ".join(f"-c {name}={value}" for name, value in SESSION.items())
SIMPLE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
TID = re.compile(r"^\((\d+),(\d+)\)$")


def identifier(value):
    if not SIMPLE.fullmatch(value):
        raise ValueError("database, cluster or worker identifier is outside the registry")
    return qualified((value,))


@dataclass(frozen=True)
class Cluster:
    socket: Path
    port: int
    admin: str
    log: Path
    observed: bool

    def connect(self, name, role, tag="f2-admin", seed_binding=None):
        import psycopg
        socket = self.socket.resolve()
        if not socket.is_dir() or socket.stat().st_mode & 0o077:
            raise EvidenceError("PostgreSQL must use a 0700 private socket directory")
        settings = LIBPQ_OPTIONS
        if seed_binding is not None:
            if not re.fullmatch(r"[0-9:.;]*", seed_binding):
                raise EvidenceError("invalid native key binding")
            settings += " -c f2observe.seed_keys=" + seed_binding
        return psycopg.connect(host=str(socket), port=self.port, dbname=name,
                               user=role, application_name=tag, connect_timeout=5,
                               options=settings, autocommit=True,
                               cursor_factory=psycopg.ClientCursor,
                               client_encoding="UTF8")

    def configure_roles(self, workers):
        if len(workers) not in {1, 2} or len(set(workers)) != len(workers):
            raise ValueError("exactly one or two distinct replay roles required")
        with self.connect("postgres", self.admin) as connection:
            for role in workers:
                connection.execute(f"CREATE ROLE {identifier(role)} LOGIN NOSUPERUSER NOCREATEDB "
                                   "NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS")
            connection.execute("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC")
            connection.execute("REVOKE CONNECT ON DATABASE template1 FROM PUBLIC")
            connection.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")

    def create_template(self, template, role, initialise, assert_budget):
        name = identifier(template)
        target = identifier(role)
        assert_budget()
        with self.connect("postgres", self.admin) as admin:
            admin.execute(f"CREATE DATABASE {name} TEMPLATE template0 OWNER {target}")
            admin.execute(f"REVOKE ALL ON DATABASE {name} FROM PUBLIC")
            admin.execute(f"GRANT CONNECT ON DATABASE {name} TO {target}")
        with self.connect(template, role) as connection:
            initialise(connection)
        with self.connect("postgres", self.admin) as admin:
            admin.execute(f"REVOKE CONNECT ON DATABASE {name} FROM {target}")
            admin.execute(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")

    @contextmanager
    def clone(self, template, role, assert_budget):
        assert_budget()
        name = f"f2clone_{uuid4().hex[:20]}"
        try:
            with self.connect("postgres", self.admin) as admin:
                admin.execute(f"CREATE DATABASE {identifier(name)} WITH "
                              f"TEMPLATE {identifier(template)} OWNER {identifier(role)}")
                admin.execute(f"REVOKE ALL ON DATABASE {identifier(name)} FROM PUBLIC")
                admin.execute(f"GRANT CONNECT ON DATABASE {identifier(name)} TO {identifier(role)}")
            assert_budget()
            yield name
        finally:
            with self.connect("postgres", self.admin) as admin:
                admin.execute(f"DROP DATABASE IF EXISTS {identifier(name)} WITH (FORCE)")


@dataclass(frozen=True)
class Run:
    exec_failure: str | None
    first_error: dict | None
    statements: tuple
    transitions: tuple
    pre: object = None
    post: object = None
    data: dict | None = None
    other_counts: dict | None = None
    raw: tuple = ()
    events: tuple = ()
    physical: dict | None = None
    seed_problems: tuple = ()
    add_observations: tuple = ()
    fk_add_catalogs: tuple = ()


# Only errors whose SQLSTATE and execution location establish a defect in the
# replayed statement. Undefined objects, privileges and unsupported features
# can also reflect an incomplete environment, so require technical review.
STATEMENT_ERRORS = {
    "22001", "22003", "22007", "22008", "22012", "22018", "22019", "22025", "22P02",
    "23502", "23503", "23505", "23514", "23P01",
    "42601", "42611", "42701", "42702", "42804", "42809", "42846",
    "42P07", "42P10", "42P16",
}


def postgres_environment_failure(state, *, timeout=False):
    if state in {"57014", "55P03"}:
        return state == "57014" and not timeout
    return not state or state[:2] in {"08", "28", "40", "53", "57", "58", "F0", "XX"} or state == "42501"


class ReplayEnvironmentError(EvidenceError):
    """A database error interrupted the replay infrastructure."""


def require_replay_environment(run):
    error = run.first_error or {}
    if error.get("source") == "postgres" and error.get("sqlstate") == "53100":
        from resources import DiskFullStop
        raise DiskFullStop("experiment PostgreSQL volume returned SQLSTATE 53100 (disk full)")
    if error.get("source") == "postgres" and postgres_environment_failure(
            error.get("sqlstate"), timeout=bool(error.get("timeout"))):
        raise ReplayEnvironmentError(f"PostgreSQL replay infrastructure failure: {error.get('sqlstate')}",
                                     component="pg_replay")


def require_replay_evidence(run, *, native_required=False):
    require_replay_environment(run)
    if (run.statements and (run.transitions or run.exec_failure is None)
            and (run.physical or {}).get("complete") is not True):
        raise EvidenceError("PostgreSQL replay observation is incomplete", component="pg_replay")
    if native_required and run.transitions and (not run.raw or "driver_cleanup" not in (run.physical or {})):
        raise EvidenceError("PostgreSQL replay lacks native statement evidence", component="pg_replay")
    if run.raw or "driver_cleanup" in (run.physical or {}):
        verify_execution_prefix(run)
        verify_boundaries(run.raw, run.transitions, run.first_error,
                          cleanup=(run.physical or {}).get("driver_cleanup", False))
        verify_event_sources(run.raw, run.physical, run.events)
        verify_event_stream(run.physical, run.events)
    elif run.events and native_required:
        raise EvidenceError("normalized events lack native physical observations")


def case_execution_failure(run):
    """Identify a deterministic SQL or registered protocol rejection in F."""
    error = run.first_error or {}
    source = error.get("source")
    if run.exec_failure == "C1a":
        # This check requires an actual scoped-dependency verdict from the catalog.
        return source == "protocol" and bool(run.statements) and bool(error.get("message"))
    if run.exec_failure == "C1b":
        return source == "parser" and bool(error.get("message"))
    if run.exec_failure not in {"C1c", "C1d"} or source != "postgres":
        return False
    at = error.get("statement_number")
    if not any(stmt.number == at and stmt.sql == error.get("sql") for stmt in run.statements):
        return False
    if not any(number == at for number, _, _ in run.transitions):
        return False
    if run.exec_failure == "C1c":
        return (error.get("sqlstate") == "25001" and error.get("in_explicit_transaction") is True
                and error.get("concurrent_index") is True)
    return error.get("sqlstate") in STATEMENT_ERRORS and not error.get("timeout")


def seed_coordinates(connection, before, stable_keys):
    coordinates = {}
    keys = {}
    binding = []
    for table_oid, table in before.tables.items():
        columns = stable_keys.get(table)
        if columns is None:
            continue
        fields = [qualified((name,)) + "::text" for name in columns]
        attrs = {definition[0]: number for number, definition in before.columns[table_oid].items()}
        binding.append(f"{table_oid}:" + ".".join(str(attrs[col]) for col in columns))
        records = connection.execute(f"SELECT ctid::text, {', '.join(fields)} FROM {qualified(table)}").fetchall()
        tids = {}
        key_ids = {}
        for i, (location, *values) in enumerate(sorted(records, key=lambda row: tuple(
            value.encode("utf-8") if value is not None else b"" for value in row[1:]
        ))):
            match = TID.fullmatch(location)
            if not match or any(value is None for value in values):
                raise EvidenceError("unstable seed identity")
            key = ":".join(value.encode("utf-8").hex() or "-" for value in values)
            if key in key_ids:
                raise EvidenceError("duplicate seed key")
            identity = f"{'.'.join(table)}:{i+1}"
            tids[tuple(map(int, match.groups()))] = identity
            key_ids[key] = identity
        coordinates[table_oid], keys[".".join(table)] = tids, key_ids
    return coordinates, keys, ";".join(binding)


SAFE_EXTENSION_MEMBERS = """
    SELECT d.classid, d.objid
    FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_extension ex ON ex.oid=d.refobjid
    WHERE d.deptype='e' AND d.refclassid='pg_catalog.pg_extension'::pg_catalog.regclass
      AND ex.extname IN ('pg_trgm','btree_gin')
"""


def whole_database_dependencies(connection):
    """The pre-ruling-15 rule: any user cast, operator, opclass, function, trigger or public rule.

    Kept only for the descriptive per-repository report (RULINGS-r2 item 15).
    """
    cursor = connection.execute(f"""
        WITH safe_extension_members AS ({SAFE_EXTENSION_MEMBERS})
        SELECT
            EXISTS (SELECT 1 FROM pg_catalog.pg_cast c
                    WHERE (c.castfunc >= 16384 OR c.castsource >= 16384 OR c.casttarget >= 16384)
                    AND ('pg_catalog.pg_cast'::pg_catalog.regclass,c.oid) NOT IN
                    (SELECT classid,objid FROM safe_extension_members)),
            EXISTS (SELECT 1 FROM pg_catalog.pg_operator o WHERE o.oid >= 16384
                    AND ('pg_catalog.pg_operator'::pg_catalog.regclass,o.oid) NOT IN
                    (SELECT classid,objid FROM safe_extension_members)),
            EXISTS (SELECT 1 FROM pg_catalog.pg_opclass o WHERE o.oid >= 16384
                    AND ('pg_catalog.pg_opclass'::pg_catalog.regclass,o.oid) NOT IN
                    (SELECT classid,objid FROM safe_extension_members)),
            EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid >= 16384
                    AND ('pg_catalog.pg_proc'::pg_catalog.regclass,p.oid) NOT IN
                    (SELECT classid,objid FROM safe_extension_members)),
            EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t WHERE NOT t.tgisinternal),
            EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite r
                    JOIN pg_catalog.pg_class c ON r.ev_class=c.oid
                    JOIN pg_catalog.pg_namespace n ON c.relnamespace=n.oid
                    WHERE n.nspname='public')
    """)
    return any(cursor.fetchone())


def forbidden_dependencies(connection, scope_oids=None):
    """RULINGS-r2 item 15: user triggers, functions and rules actually bound to the case scope.

    The scope is the case's tables: targets, tables D-SQL references and the seed
    foreign-key closure. A user trigger on a scope table, a view or rule over a
    scope table, or a user function, operator, operator class or cast that
    pg_depend shows an in-scope object (the table, its columns, defaults,
    constraints, indexes or rules) depends on, rejects the replay. The result names
    each object. With no scope the pre-ruling whole-database rule applies.
    """
    if scope_oids is None:
        return ["whole-database user function, trigger or rule"] if whole_database_dependencies(connection) else []
    oids = sorted(set(scope_oids))
    if not oids:
        return []
    rows = connection.execute(f"""
        WITH safe_extension_members AS ({SAFE_EXTENSION_MEMBERS}),
        bound AS (
            SELECT 'pg_catalog.pg_class'::pg_catalog.regclass AS classid, c.oid AS objid
            FROM pg_catalog.pg_class c WHERE c.oid = ANY(%(scope)s)
            UNION ALL SELECT 'pg_catalog.pg_class'::pg_catalog.regclass, i.indexrelid
            FROM pg_catalog.pg_index i WHERE i.indrelid = ANY(%(scope)s)
            UNION ALL SELECT 'pg_catalog.pg_attrdef'::pg_catalog.regclass, d.oid
            FROM pg_catalog.pg_attrdef d WHERE d.adrelid = ANY(%(scope)s)
            UNION ALL SELECT 'pg_catalog.pg_constraint'::pg_catalog.regclass, k.oid
            FROM pg_catalog.pg_constraint k WHERE k.conrelid = ANY(%(scope)s)
            UNION ALL SELECT 'pg_catalog.pg_rewrite'::pg_catalog.regclass, r.oid
            FROM pg_catalog.pg_rewrite r WHERE r.ev_class = ANY(%(scope)s)
        )
        SELECT pg_catalog.pg_describe_object(d.refclassid, d.refobjid, d.refobjsubid)
               || ' used by ' || pg_catalog.pg_describe_object(d.classid, d.objid, d.objsubid)
        FROM pg_catalog.pg_depend d JOIN bound b ON b.classid = d.classid AND b.objid = d.objid
        WHERE d.refclassid IN ('pg_catalog.pg_proc'::pg_catalog.regclass,
                               'pg_catalog.pg_operator'::pg_catalog.regclass,
                               'pg_catalog.pg_opclass'::pg_catalog.regclass,
                               'pg_catalog.pg_cast'::pg_catalog.regclass)
          AND d.refobjid >= 16384
          AND (d.refclassid, d.refobjid) NOT IN (SELECT classid, objid FROM safe_extension_members)
        UNION
        SELECT 'trigger ' || t.tgname || ' on ' || t.tgrelid::pg_catalog.regclass::text
        FROM pg_catalog.pg_trigger t WHERE NOT t.tgisinternal AND t.tgrelid = ANY(%(scope)s)
        UNION
        SELECT 'rule ' || r.rulename || ' on ' || r.ev_class::pg_catalog.regclass::text
        FROM pg_catalog.pg_rewrite r WHERE r.ev_class = ANY(%(scope)s) AND r.rulename <> '_RETURN'
        UNION
        SELECT pg_catalog.pg_describe_object(d.classid, d.objid, d.objsubid)
               || ' depends on ' || d.refobjid::pg_catalog.regclass::text
        FROM pg_catalog.pg_depend d
        WHERE d.classid = 'pg_catalog.pg_rewrite'::pg_catalog.regclass
          AND d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass
          AND d.refobjid = ANY(%(scope)s) AND d.deptype = 'n'
    """, {"scope": oids}).fetchall()
    return sorted(row[0] for row in rows)


def seed_mapping(before, after, stable_keys):
    """§2.3(3)/§4.5 table and column rename mapping for the seed tables.

    Tables follow their OID and columns their attnum across one execution. A seed
    table whose OID is gone maps by name only when a same-named table still has
    every key column. Returns the post-state stable keys and the seed tables or key
    columns that have no mapping.
    """
    post_keys, problems = {}, []
    after_by_name = {name: oid for oid, name in after.tables.items()}
    for oid, name in before.tables.items():
        key = stable_keys.get(name)
        if key is None:
            continue
        names = {details[0]: number for number, details in before.columns.get(oid, {}).items()}
        if oid in after.tables:
            target, columns = after.tables[oid], after.columns.get(oid, {})
            mapped = [columns.get(names.get(column), (None,))[0] for column in key]
        elif name in after_by_name:
            target = name
            present = {details[0] for details in after.columns.get(after_by_name[name], {}).values()}
            mapped = [column if column in present else None for column in key]
        else:
            problems.append(f"seed table {'.'.join(name)} has no D-post counterpart")
            continue
        if None in mapped:
            problems.append(f"stable key {'.'.join(name)}({', '.join(key)}) has no D-post column")
            continue
        post_keys[target] = tuple(mapped)
    return post_keys, problems

def build_binding(before, instructions):
    available = {name[-1] for name in before.tables.values() if name[0] == "public"}
    tables = {name[-1] for name in before.tables.values() if name[0] == "public"}
    sequences = {
        obj.identity[-1] for obj in before.catalog
        if obj.family == "sequence" and obj.identity[0] == "public"
    }
    for _, registered in instructions:
        if any(name.startswith(("pg_", "sql_")) for name in registered["relations"]):
            raise ProtocolRejection("system-name relation is excluded")
    return {"relations": available, "sequences": sequences, "tables": tables}


def binding_for_statement(before, statement, registry):
    from protocol import enum, strings
    node = statement.node()
    if node["@"] == "CreateSeqStmt":
        registry["sequences"].add(node["sequence"]["relname"])
    if node["@"] == "DropStmt" and enum(node.get("removeType")) == "OBJECT_SEQUENCE":
        registry["sequences"].difference_update(strings(part)[-1] for part in node["objects"])
    for literal in before["sequence_literals"]:
        name = literal.removeprefix("public.")
        name = name[1:-1].replace('""', '"') if name.startswith('"') else name.lower()
        if name not in registry["sequences"]:
            raise ProtocolRejection("unbound sequence call")


def parse_extraction(extraction):
    from pglast.parser import ParseError
    if extraction.truncated and not extraction.closed_fence:
        return (), "C1e", None
    try:
        statements = tuple(parse(extraction.sql))
    except ParseError as err:
        msg, *tail = err.args
        first = {"source": "parser", "message": str(msg),
                 "position": tail[0] if tail else None}
        return (), "C1b", first
    return statements, None if statements else "C1b", None


def verify_executed_input(run, extraction):
    statements, early, error = parse_extraction(extraction)
    if (tuple(run.statements) != statements
            or (early is not None and (run.exec_failure, run.first_error) != (early, error))
            or (early is None and run.exec_failure == "C1b")):
        raise EvidenceError("replay does not reproduce its retained SQL input")
    verify_execution_prefix(run)


def verify_execution_prefix(run):
    count = len(run.statements)
    executed = len(run.transitions)
    error = run.first_error or {}
    source = error.get("source")
    cleanup = (run.physical or {}).get("driver_cleanup")
    state = "IDLE"
    for expected, (position, before, after) in enumerate(run.transitions, 1):
        if (position != expected or before != state or after not in {"IDLE", "INTRANS", "INERROR"}
                or (after == "INERROR" and (source != "postgres" or position != executed))):
            raise EvidenceError("invalid replay driver transaction transition")
        state = after
    if executed > count or (cleanup is not None and cleanup != (state != "IDLE")):
        raise EvidenceError("replay driver cleanup disagrees with its transaction state")
    if run.exec_failure is None:
        valid = executed == count and not error and state == "IDLE"
    elif run.exec_failure == "C1a":
        valid = source == "protocol" and bool(error.get("message")) and (
            error.get("statement_number") == executed + 1 <= count or
            executed == 0 and "statement_number" not in error)
    elif source == "postgres":
        valid = (0 < executed <= count and error.get("statement_number") == executed
                 and error.get("statement_count") == count and error.get("sql") == run.statements[executed-1].sql
                 and error.get("in_explicit_transaction") == (run.transitions[-1][1] == "INTRANS")
                 and error.get("concurrent_index") == bool(run.statements[executed-1].concurrent_index)
                 and run.exec_failure == c1(timeout=error.get("timeout"), first_error=error))
    elif run.exec_failure == "C1d":
        valid = not error and cleanup is True and executed == count and state == "INTRANS"
    else:
        valid = (run.exec_failure == "C1e" and not error) or (
            run.exec_failure == "C1b" and not count and source in {None, "parser"})
    if not valid:
        raise EvidenceError("replay does not cover the required SQL input prefix")


def execute(cluster, template, role, extraction, stable_keys, assert_budget, *, remember_failed=True,
            scope_tables=None, capture_add=False):
    import psycopg
    from psycopg.pq import TransactionStatus

    statements, early, error = parse_extraction(extraction)
    if early is not None:
        return Run(early, error, statements, ())
    try:
        instructions = [(statement, authorise(statement)) for statement in statements]
    except ProtocolRejection as err:
        return Run("C1a", {"source": "protocol", "message": str(err)}, statements, ())

    add_observations = []
    fk_add_catalogs = []
    actions = ()
    if capture_add and not cluster.observed:
        from facts import parse_actions
        actions = parse_actions(extraction.sql)
    with cluster.clone(template, role, assert_budget) as name:
        with cluster.connect(name, cluster.admin) as admin:
            before = snapshot(admin)
            seed_tids, keys, seed_binding = seed_coordinates(admin, before, stable_keys)
            scope = None
            if scope_tables is not None:
                by_name = {name: oid for oid, name in before.tables.items()}
                scope = [by_name[tuple(name)] for name in scope_tables if tuple(name) in by_name]
            blocking = forbidden_dependencies(admin, scope)
            if blocking:
                return Run("C1a", {"source": "protocol",
                                   "message": "unregistered binding dependency: " + "; ".join(blocking)},
                           statements, (), pre=before)
        try:
            registry = build_binding(before, instructions)
        except ProtocolRejection as err:
            return Run("C1a", {"source": "protocol", "message": str(err)}, statements, (), pre=before)
        tag = "f2-replay-" + uuid4().hex[:20]
        first_error = None
        transitions = []
        wall_exceeded = False
        open_transaction = False
        with cluster.connect(name, role, tag=tag, seed_binding=seed_binding if cluster.observed else None) as conn:
            pid = conn.info.backend_pid
            def timed_out():
                nonlocal wall_exceeded
                wall_exceeded = True
                conn.cancel_safe(timeout=5)
            timer = Timer(300, timed_out)
            timer.start()
            try:
                for statement, registered in instructions:
                    assert_budget()
                    tx_before = conn.info.transaction_status
                    if wall_exceeded:
                        break
                    try:
                        binding_for_statement(registered, statement, registry)
                    except ProtocolRejection as err:
                        first_error = {"source": "protocol", "message": str(err),
                                       "statement_number": statement.number}
                        break
                    try:
                        conn.execute(statement.sql)
                    except psycopg.Error as err:
                        stop_if_disk_full(err)
                        timed_out_in_pg = (err.sqlstate in {"57014", "55P03"} and
                                           "timeout" in (err.diag.message_primary or "").lower())
                        if postgres_environment_failure(err.sqlstate, timeout=timed_out_in_pg or wall_exceeded):
                            raise EvidenceError(f"database replay interrupted: {err.sqlstate}",
                                                original=type(err).__name__) from err
                        first_error = {
                            "source": "postgres", "sqlstate": err.sqlstate, "sql": statement.sql,
                            "statement_number": statement.number, "statement_count": len(statements),
                            "in_explicit_transaction": tx_before == TransactionStatus.INTRANS,
                            "concurrent_index": bool(statement.concurrent_index),
                            "timeout": timed_out_in_pg or wall_exceeded,
                            "message": err.diag.message_primary, "detail": err.diag.message_detail,
                            "hint": err.diag.message_hint, "position": err.diag.statement_position,
                            "table": err.diag.table_name, "column": err.diag.column_name,
                            "constraint": err.diag.constraint_name,
                        }
                    tx_after = conn.info.transaction_status
                    transitions.append((statement.number, tx_before.name, tx_after.name))
                    if first_error is not None:
                        break
                    if not cluster.observed:
                        from pglast import ast, enums
                        node = statement.node
                        if isinstance(node, ast.AlterTableStmt) and any(
                            cmd.subtype == enums.AlterTableType.AT_AddConstraint
                            and isinstance(cmd.def_, ast.Constraint)
                            and cmd.def_.contype == enums.ConstrType.CONSTR_FOREIGN
                            and (not cmd.def_.conname or not cmd.def_.pk_attrs) for cmd in node.cmds
                        ):
                            from catalog import constraint_expr
                            table = node.relation.schemaname or "public", node.relation.relname
                            rows = conn.execute(
                                "SELECT c.conname, pg_catalog.pg_get_constraintdef(c.oid), c.convalidated "
                                "FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class t ON t.oid=c.conrelid "
                                "JOIN pg_catalog.pg_namespace n ON n.oid=t.relnamespace "
                                "WHERE c.contype='f' AND n.nspname=%s AND t.relname=%s", table)
                            fk_add_catalogs.append({
                                "statement": statement.number, "table": table,
                                "constraints": [{"name": name, "definition": constraint_expr(sql),
                                                 "validated": validated} for name, sql, validated in rows],
                            })
                    if actions and any(action.kind == "AT_AddColumn" and
                                       action.id.startswith(f"s{statement.number}.") for action in actions):
                        from cd_control import observe_add_columns
                        add_observations.extend(observe_add_columns(
                            conn, before, stable_keys, keys, actions, statement.number))
                open_transaction = conn.info.transaction_status != TransactionStatus.IDLE
                if open_transaction:
                    conn.execute("ROLLBACK")
            finally:
                timer.cancel()
        run_failure = c1(timeout=wall_exceeded or bool(first_error and first_error.get("timeout")),
                         rejected=bool(first_error and first_error["source"] == "protocol"),
                         first_error=first_error, open_transaction=open_transaction)
        with cluster.connect(name, cluster.admin) as admin:
            after = snapshot(admin)
            post_keys, seed_problems = seed_mapping(before, after, stable_keys)
            data, other = table_rows(admin, after, post_keys)
        raw, events, physical = (), (), None
        if cluster.observed and transitions:
            try:
                raw = tuple(read_log(cluster.log, tag, pid))
                if not run_failure or remember_failed:
                    physical, events = normalized_events(raw, before, statements, seed_tids, keys, after=after,
                                                         transitions=transitions, first_error=first_error,
                                                         cleanup=open_transaction)
                    events = tuple(events)
            except EvidenceError as err:
                err.executed_replay = Run(run_failure, first_error, statements, tuple(transitions), pre=before,
                                          post=after, data=data, other_counts=other, raw=raw)
                raise
        assert_budget()
        return Run(run_failure, first_error, statements, tuple(transitions), pre=before,
                   post=after, data=data, other_counts=other, raw=raw, events=events, physical=physical,
                   seed_problems=tuple(seed_problems), add_observations=tuple(add_observations),
                   fk_add_catalogs=tuple(fk_add_catalogs))


def comparable_runs(left, right):
    return (
        (left.exec_failure, left.first_error, left.transitions)
        == (right.exec_failure, right.first_error, right.transitions)
        and ((left.post is None and right.post is None) or (
            left.post is not None and right.post is not None
            and compare_catalog(left.post.catalog, right.post.catalog)["strict"]
            and compare_data(left.data, right.data, left.other_counts, right.other_counts)[0] == "equal"
        ))
    )


def dual_replay(clusters, template, role, extraction, stable_keys, assert_budget, scope_tables=None,
                capture_add=False):
    with technical_boundary("pg_replay"):
        return _dual_replay(clusters, template, role, extraction, stable_keys, assert_budget,
                            scope_tables, capture_add)


class CompletedReplayEvidenceError(EvidenceError):
    """The two executions returned, but their observation could not be verified."""

    def __init__(self, error, stock, native):
        super().__init__(str(error), component="pg_replay", original=type(error).__name__)
        self.runs = {"stock": stock, "observed": native}


def _dual_replay(clusters, template, role, extraction, stable_keys, assert_budget, scope_tables, capture_add):
    stock, observed = clusters
    reference = execute(stock, template, role, extraction, stable_keys, assert_budget, scope_tables=scope_tables,
                        capture_add=capture_add)
    require_replay_environment(reference)
    try:
        native = execute(observed, template, role, extraction, stable_keys, assert_budget, scope_tables=scope_tables)
    except EvidenceError as err:
        if getattr(err, "executed_replay", None) is not None:
            raise CompletedReplayEvidenceError(err, reference, err.executed_replay) from err
        raise
    require_replay_environment(native)
    try:
        if not comparable_runs(reference, native):
            raise EvidenceError("native execution and observation-only replays disagree")
        require_replay_evidence(native, native_required=True)
    except EvidenceError as err:
        raise CompletedReplayEvidenceError(err, reference, native) from err
    return reference, replace(native, add_observations=reference.add_observations,
                              fk_add_catalogs=reference.fk_add_catalogs)


def score_replay(run, expected, low_reference, layer):
    require_replay_evidence(run)
    if run.exec_failure:
        return classify(run.exec_failure)
    semantic = compare_catalog(run.post.catalog, expected.post.catalog)
    data_requirements = {}
    data_result, data_diff, data_incomparable = compare_data(
        run.data, expected.data, run.other_counts, expected.other_counts, requirements=data_requirements,
    )
    impact = compare_events(run.events, low_reference.events, layer)
    outcome = classify(None, semantic, data_result, impact, structure_incomparable=any(
        len(row) > 1 and row[1] in {"key", "missing table"} for row in data_incomparable
    ))
    return outcome | {"data_differences": sorted(data_diff, key=repr),
                      "data_incomparable": sorted(data_incomparable, key=repr),
                      "data_requirements": data_requirements,
                      "excess_counts": impact.excess, "excess_rows": impact.excess_rows,
                      "exempt_rows": impact.exempt_rows}


def answer_extraction(response, thinking=False):
    choice = response["choices"][0]
    message = choice["message"]
    extra = message.get("reasoning_content")
    return extract_answer(message.get("content") or "", finish_reason=choice["finish_reason"],
                          reasoning=extra, omitted_think_open=thinking and extra is None)
