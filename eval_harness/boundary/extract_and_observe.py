"""Extract and replay native Alembic PostgreSQL DDL on isolated PG16.15."""

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile


@dataclass(frozen=True)
class Source:
    name: str
    tag: str
    commit: str
    migrations: str
    locations: str

    @property
    def slug(self):
        return self.name.lower().split("/")[-1]

    @property
    def url(self):
        return f"https://github.com/{self.name}.git"


SOURCES = (
    Source("mlflow/mlflow", "v3.5.1", "c4ee72f0c912b8ca477eeb08e44e930358e8d4ec",
           "mlflow/store/db_migrations", "versions"),
    Source("PrefectHQ/prefect", "3.4.0", "c80e444246c8805f1dfb684267e0d88dbfcc8d38",
           "src/prefect/server/database/_migrations", "versions/postgresql"),
)
RISK_LAYERS = ("snn", "uui", "fk", "ci")
LAYER_ORDER = ("snn", "type", "fk", "uui", "ci", "cd")
SEED_COUNT = 8
RUN_LIMIT = 48
REPO_LIMIT = 24
LAYER_LIMITS = {"snn": 7, "type": 8, "fk": 7, "uui": 7, "ci": 10, "cd": 5}


class Excluded(ValueError):
    """A candidate cannot be used under the fixture or sampling contract."""


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8", newline="\n")


def digest(path):
    with path.open("rb") as stream:
        return sha256_file(stream)


def sha256_file(stream):
    from hashlib import file_digest

    return file_digest(stream, "sha256").hexdigest()


def run(command, **kwargs):
    return subprocess.run([str(arg) for arg in command], check=True, text=True,
                          encoding="utf-8", timeout=120, **kwargs)


def clone_source(source, root):
    repo = root / "repos" / source.slug
    if not repo.exists():
        run(["git", "clone", "--depth", "1", "--branch", source.tag,
             source.url, repo], capture_output=True)
    head = run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True)
    changed = run(["git", "-C", repo, "status", "--porcelain", "--untracked-files=all"],
                  capture_output=True)
    if head.stdout.strip() != source.commit or changed.stdout:
        raise ValueError(f"checkout verification failed for {source.name}")
    return repo


@dataclass(frozen=True)
class Cluster:
    bin: Path
    socket: Path
    log: Path

    def connect(self, database, tag="f2-fixture"):
        import psycopg

        return psycopg.connect(
            host=str(self.socket), port=5432, user="f2_owner", dbname=database,
            application_name=tag, autocommit=True, cursor_factory=psycopg.ClientCursor,
            connect_timeout=5,
            options="-c statement_timeout=60000 -c lock_timeout=15000 -c TimeZone=UTC",
        )

    def database_command(self, command, name, template="template0"):
        from psycopg.sql import Identifier, SQL

        with self.connect("postgres") as conn:
            if command == "create":
                query = SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    Identifier(name), Identifier(template))
            else:
                query = SQL("DROP DATABASE {}").format(Identifier(name))
            conn.execute(query)

    @contextmanager
    def database(self, name, template="template0"):
        self.database_command("create", name, template)
        try:
            yield name
        finally:
            self.database_command("drop", name)

@contextmanager
def start_cluster(binary, stock_bin, work, variant):
    import shlex

    binary = binary.resolve(strict=True)
    version = run([binary / "postgres", "--version"], capture_output=True).stdout.strip()
    if version != "postgres (PostgreSQL) 16.15":
        raise ValueError(f"{variant} requires PostgreSQL 16.15")
    data = work / f"{variant}-data"
    socket = work / variant
    socket.mkdir(mode=0o700)
    log = work / f"{variant}.log"
    run([stock_bin / "initdb", "-D", data, "--auth=trust", "--locale=C", "--encoding=UTF8",
         "--username=f2_owner", "--no-sync"], capture_output=True)
    settings = {
        "listen_addresses": "", "unix_socket_directories": str(socket),
        "unix_socket_permissions": "0700", "shared_buffers": "24MB", "max_connections": "10",
        "max_parallel_workers": "0", "max_parallel_maintenance_workers": "0",
        "autovacuum": "off", "jit": "off", "fsync": "off", "lc_messages": "C",
        "TimeZone": "UTC", "log_line_prefix": "%a|%p|",
    }
    options = shlex.join([part for setting in settings.items()
                          for part in ("-c", "=".join(setting))])
    ctl = [stock_bin / "pg_ctl", "-D", data, "-w", "-t", "30"]
    try:
        run([*ctl, "-p", binary / "postgres", "-l", log, "-o", options, "start"],
            capture_output=True)
        yield Cluster(stock_bin, socket, log)
    finally:
        if (data / "postmaster.pid").exists():
            run([*ctl, "-m", "immediate", "stop"], capture_output=True)


def capture_history(source, repo, stock, work):
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, event
    from sqlalchemy.engine import URL
    from sqlalchemy.pool import NullPool

    location = repo / source.migrations
    script = ScriptDirectory(str(location), version_locations=[str(location / source.locations)])
    ordered = list(reversed(list(script.walk_revisions())))
    history = []
    journal = None

    def capture(conn, cursor, statement, params, context, many):
        if journal is not None:
            for values in params if many else (params,):
                original = cursor.mogrify(statement, values).decode("utf-8")
                journal.append({"sql": original, "autocommit": cursor.connection.autocommit})

    def transaction(kind, conn):
        if journal is not None:
            journal.append({"end": kind})

    with stock.database("history"):
        engine = create_engine(URL.create("postgresql+psycopg2", username="f2_owner",
                                          database="history", query={"host": str(stock.socket)}),
                               poolclass=NullPool,
                               connect_args={"options": "-c TimeZone=UTC -c statement_timeout=60000"})
        event.listen(engine, "before_cursor_execute", capture)
        for kind in ("commit", "rollback"):
            event.listen(engine, kind, partial(transaction, kind))
        try:
            bootstrap = []
            if source.slug == "mlflow":
                from mlflow.store.tracking.dbmodels import initial_models

                source_models = repo / "mlflow/store/tracking/dbmodels/initial_models.py"
                if digest(Path(initial_models.__file__)) != digest(source_models):
                    raise ValueError("MLflow initial schema model differs from the pinned checkout")

                journal = bootstrap
                with engine.begin() as conn:
                    initial_models.Base.metadata.create_all(conn)
                journal = None
            for revision in ordered:
                with engine.connect() as conn:
                    journal = []
                    context = MigrationContext.configure(conn, opts={
                        "fn": lambda heads, _ctx: script._upgrade_revs(revision.revision, heads),
                        "transaction_per_migration": True,
                        "script": script,
                        "render_as_batch": source.slug == "mlflow",
                    })
                    try:
                        with Operations.context(context), context.begin_transaction():
                            context.run_migrations()
                    except Exception as error:
                        raise RuntimeError(f"{source.name} native revision {revision.revision} failed") from error
                history.append({
                    "revision": revision.revision, "down_revision": revision.down_revision,
                    "path": Path(revision.path).relative_to(repo).as_posix(),
                    "source_sha256": digest(Path(revision.path)), "journal": journal,
                })
                journal = None
        finally:
            engine.dispose()
    write_json(work / f"{source.slug}-journal.json", {"bootstrap": bootstrap, "history": history})
    return bootstrap, history


def table_name(relation):
    return relation.schemaname or "public", relation.relname


def describe(statement):
    """Recognize one native statement and return its intended layer and targets."""
    from pglast import ast
    from pglast.enums import AlterTableType as AT, ConstrType as CT

    if isinstance(statement, ast.IndexStmt):
        columns = tuple(column.name for column in statement.indexParams if column.name)
        return ("uui" if statement.unique else "ci", table_name(statement.relation), columns, None)
    if not isinstance(statement, ast.AlterTableStmt) or len(statement.cmds) != 1:
        return None
    table = table_name(statement.relation)
    cmd, = statement.cmds
    if cmd.subtype == AT.AT_SetNotNull:
        return "snn", table, (cmd.name,), None
    if cmd.subtype == AT.AT_AlterColumnType:
        return "type", table, (cmd.name,), None
    if cmd.subtype == AT.AT_AddConstraint:
        constraint = cmd.def_
        if constraint.contype == CT.CONSTR_UNIQUE:
            return "uui", table, tuple(key.sval for key in constraint.keys or ()), None
        if constraint.contype == CT.CONSTR_FOREIGN:
            columns = tuple(key.sval for key in constraint.fk_attrs)
            parent = table_name(constraint.pktable)
            parent_columns = tuple(key.sval for key in constraint.pk_attrs or ())
            return "fk", table, columns, (parent, parent_columns)
    if cmd.subtype == AT.AT_AddColumn:
        column = cmd.def_
        constraints = {entry.contype: entry for entry in column.constraints or ()}
        default = constraints.get(CT.CONSTR_DEFAULT)
        plain = {CT.CONSTR_NULL, CT.CONSTR_DEFAULT, CT.CONSTR_NOTNULL}
        if set(constraints) - plain:
            return None
        if default is None:
            if CT.CONSTR_NOTNULL in constraints:
                return None
        else:
            expr = default.raw_expr
            while isinstance(expr, ast.TypeCast):
                expr = expr.arg
            if not isinstance(expr, ast.A_Const) or (expr.isnull and CT.CONSTR_NOTNULL in constraints):
                return None
        return "cd", table, (), None
    return None


def classify_history(history):
    from pglast import ast, parse_sql

    counts = Counter()
    candidates = []
    for revision_index, step in enumerate(history):
        for offset, command in enumerate(step["journal"]):
            if "sql" not in command:
                continue
            parsed = parse_sql(command["sql"])
            for raw in parsed:
                kind = type(raw.stmt).__name__
                counts[kind] += 1
            if len(parsed) != 1:
                counts["multi_or_empty_command"] += 1
                continue
            desc = describe(parsed[0].stmt)
            if desc:
                layer, table, columns, foreign = desc
                candidates.append({
                    "revision_index": revision_index, "command_index": offset, "layer": layer,
                    "table": table, "columns": columns, "foreign": foreign,
                    "concurrent": isinstance(parsed[0].stmt, ast.IndexStmt) and parsed[0].stmt.concurrent,
                })
    return candidates, dict(sorted(counts.items()))


def journal_sql(journal):
    active = False
    for command in journal:
        if "end" in command:
            if active:
                yield "COMMIT" if command["end"] == "commit" else "ROLLBACK"
                active = False
        else:
            if not active and not command["autocommit"]:
                yield "BEGIN"
                active = True
            if active and command["autocommit"]:
                raise ValueError("missing recorded commit before autocommit SQL")
            yield command["sql"]
    if active:
        yield "COMMIT"


def replay_journal(conn, journal):
    for sql in journal_sql(journal):
        conn.execute(sql, prepare=False)


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    internal: str
    category: str
    nullable: bool
    has_default: bool
    generated: str
    identity: str
    enum_labels: list


def columns_for(conn, table):
    return [Column(*row) for row in conn.execute("""
        SELECT a.attname, format_type(a.atttypid,a.atttypmod), t.typname, t.typcategory,
               NOT a.attnotnull, a.atthasdef, a.attgenerated, a.attidentity,
               ARRAY(SELECT e.enumlabel::text FROM pg_enum e
                     WHERE e.enumtypid=t.oid ORDER BY e.enumsortorder)
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_type t ON t.oid=a.atttypid
        WHERE n.nspname=%s AND c.relname=%s AND c.relkind='r'
          AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum
        """, table)]


def keys_for(conn, table):
    return conn.execute("""
        SELECT ct.contype,
          ARRAY(SELECT a.attname::text FROM unnest(ct.conkey) WITH ORDINALITY k(attnum,pos)
                JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum ORDER BY k.pos),
          pn.nspname, pc.relname,
          ARRAY(SELECT a.attname::text FROM unnest(ct.confkey) WITH ORDINALITY k(attnum,pos)
                JOIN pg_attribute a ON a.attrelid=pc.oid AND a.attnum=k.attnum ORDER BY k.pos)
        FROM pg_constraint ct JOIN pg_class c ON c.oid=ct.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace LEFT JOIN pg_class pc ON pc.oid=ct.confrelid
        LEFT JOIN pg_namespace pn ON pn.oid=pc.relnamespace
        WHERE n.nspname=%s AND c.relname=%s AND ct.contype IN ('p','u','f') ORDER BY ct.conname
        """, table).fetchall()


def seed_value(column, row, table_number):
    from datetime import date, datetime, time, timedelta, timezone
    from uuid import UUID

    number = (table_number - 1) * 10 + row
    if column.name == "status" and column.internal in {"varchar", "text"}:
        return "RUNNING"
    if column.name == "lifecycle_stage":
        return "active"
    if column.name == "source_type" and column.category == "N":
        return 4
    if column.name == "source_type" and column.category == "S":
        return "LOCAL"
    if column.enum_labels:
        return column.enum_labels[(row - 1) % len(column.enum_labels)]
    if column.category == "N":
        return number
    if column.category == "S":
        value = str(number)
        width = re.search(r"\((\d+)\)", column.type)
        return value[-int(width[1]):] if width else value
    if column.internal == "uuid":
        return UUID(int=(1 << 124) + number)
    if column.internal == "bool":
        return bool(row % 2)
    if column.internal == "bytea":
        return bytes([row])
    if column.internal == "date":
        return date(2023, 1, row)
    if column.internal in {"time", "timetz"}:
        return time(row)
    if column.internal == "timestamp":
        return datetime(2023, 1, row)
    if column.internal == "timestamptz":
        return datetime(2023, 1, row, tzinfo=timezone.utc)
    if column.internal == "interval":
        return timedelta(seconds=row)
    if column.category == "A":
        return "{}"
    if column.internal in {"json", "jsonb"}:
        return json.dumps({"seed": row}, separators=(",", ":"))
    if column.internal in {"inet", "cidr"}:
        return f"192.0.2.{row}/32"
    raise Excluded("unsupported_seed_type")


def seed_fixture(conn, candidate, *, fill_optional):
    from psycopg.sql import Identifier, SQL

    target = candidate["table"]
    required = set(candidate["columns"])
    seeded = set()
    visiting = set()
    inserts = []

    def add(table, forced, prospective=None):
        if table in visiting:
            raise Excluded("required_foreign_key_cycle")
        relation = Identifier(*table)
        count = conn.execute(SQL("SELECT count(*) FROM {}").format(relation)).fetchone()[0]
        if count:
            if table == target:
                raise Excluded("target_already_has_rows")
            return
        visiting.add(table)
        columns = columns_for(conn, table)
        if not columns:
            raise Excluded("target_table_not_seedable")
        by_name = {column.name: column for column in columns}
        keys = keys_for(conn, table)
        uniques = {name for kind, child, *_ in keys if kind in ("p", "u") for name in child}
        foreign = [(child, (schema, name), parent_columns) for
                   kind, child, schema, name, parent_columns in keys if kind == "f"]
        if prospective:
            parent, parent_columns = prospective
            if not parent_columns:
                parent_columns = next((child for kind, child, *_ in keys_for(conn, parent)
                                       if kind == "p"), ())
            foreign.append((candidate["columns"], parent, parent_columns))
        assignments = {}
        table_number = len(seeded) + len(visiting)
        for children, parent, parent_columns in foreign:
            active = any(not by_name[name].nullable or name in forced for name in children)
            if not active:
                assignments.update((name, [None] * SEED_COUNT) for name in children
                                   if name not in assignments)
                continue
            if len(children) != len(parent_columns):
                raise Excluded("unresolved_foreign_key")
            add(parent, set(parent_columns))
            names = SQL(", ").join(map(Identifier, parent_columns))
            rows = conn.execute(SQL("SELECT {} FROM {} ORDER BY {} LIMIT {}").format(
                names, Identifier(*parent), names, SQL(str(SEED_COUNT)))).fetchall()
            if not rows:
                raise Excluded("empty_foreign_key_parent")
            for i, name in enumerate(children):
                values = [rows[j % len(rows)][i] for j in range(SEED_COUNT)]
                if name in assignments and assignments[name] not in ([None] * SEED_COUNT, values):
                    raise Excluded("overlapping_foreign_keys")
                assignments[name] = values

        for row in range(1, SEED_COUNT + 1):
            names, values = [], []
            for column in columns:
                name = column.name
                if column.generated:
                    continue
                if name in assignments:
                    value = assignments[name][row - 1]
                elif name in forced or name in uniques or not column.nullable:
                    try:
                        value = seed_value(column, row, table_number)
                    except Excluded:
                        if name in forced or (not column.has_default and not column.nullable):
                            raise
                        continue
                elif fill_optional:
                    try:
                        value = seed_value(column, row, table_number) if row % 2 else None
                    except Excluded:
                        continue
                else:
                    continue
                names.append(Identifier(name))
                values.append(value)
            if names:
                query = SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
                    relation, SQL(", ").join(names), SQL(", ").join([SQL("%s")] * len(names)))
            else:
                query = SQL("INSERT INTO {} DEFAULT VALUES").format(relation)
            with conn.cursor() as cursor:
                inserts.append(cursor.mogrify(query, values))
                cursor.execute(query, values)
        visiting.remove(table)
        seeded.add(table)

    add(target, required, candidate["foreign"])
    return sorted(seeded), inserts


LOCK_QUERY = """
    SELECT n.nspname, c.relname, l.mode
    FROM pg_locks l JOIN pg_class c ON c.oid=l.relation
    JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE l.pid=%s AND l.granted AND l.locktype='relation'
        AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
        AND c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema')
    ORDER BY 1,2,3
"""


def json_safe(value):
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return [json_safe(item) for item in sorted(value)]
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def catalog_evidence(snapshot):
    logical = [json_safe(asdict(obj)) for obj in snapshot.catalog]
    # Internal index order need not survive a logical dump and restore.
    logical.sort(key=lambda obj: json.dumps(obj, sort_keys=True))
    return {
        "logical_catalog": logical,
        "heap_locators": {str(oid): json_safe(locator)
                          for oid, locator in sorted(snapshot.relation_locators.items())},
        "table_oids": {".".join(parts): oid for oid, parts in snapshot.tables.items()},
    }


def fixture_rows(conn, tables):
    from psycopg.sql import Identifier, SQL

    return {".".join(table): conn.execute(SQL("""
        SELECT to_jsonb(t)::text FROM {} t ORDER BY to_jsonb(t)::text COLLATE "C"
        """).format(Identifier(*table))).fetchall() for table in tables}


def observe_operation(cluster, database, statement_sql, autocommit, seeded, observed):
    from catalog import snapshot
    from observations import normalized_events, read_log
    from psycopg.sql import Identifier, SQL
    from protocol import parse

    tag = "f2-replay-alembic" if observed else "f2-native-alembic"
    with cluster.connect(database) as conn:
        before = snapshot(conn)
        previous_rows = fixture_rows(conn, seeded)
        seed_tids = {}
        for oid, table in before.tables.items():
            if table in seeded:
                tids = conn.execute(SQL("SELECT ctid::text FROM {} ORDER BY ctid").format(
                    Identifier(*table))).fetchall()
                seed_tids[oid] = {tuple(map(int, tid[1:-1].split(","))):
                                  f"{'.'.join(table)}:{i + 1}" for i, (tid,) in enumerate(tids)}
        with cluster.connect(database, tag) as session:
            pid = session.info.backend_pid
            transitions = []
            for statement in ([statement_sql] if autocommit else ["BEGIN", statement_sql, "COMMIT"]):
                prior = session.info.transaction_status.name
                session.execute(statement, prepare=False)
                transitions.append((len(transitions) + 1, prior, session.info.transaction_status.name))
                if not autocommit and len(transitions) == 2:
                    retained_locks = [list(row) for row in conn.execute(LOCK_QUERY, (pid,))]
            if autocommit:
                retained_locks = None
        after = snapshot(conn)
        current_rows = fixture_rows(conn, seeded)
    events = []
    records = []
    if observed:
        records = read_log(cluster.log, tag, pid)
        execution_sql = statement_sql if autocommit else f"BEGIN;\n{sql_text(statement_sql)}COMMIT;"
        _, decoded = normalized_events(records, before, parse(execution_sql), seed_tids,
                                        after=after, transitions=transitions)
        events = [json_safe(asdict(event)) | {"statement": 1} for event in decoded]
    return {"before": catalog_evidence(before), "after": catalog_evidence(after),
            "before_rows": previous_rows, "after_rows": current_rows, "locks": retained_locks,
            "events": events, "raw_f2obs": [asdict(record) for record in records]}


def sql_text(statement):
    if statement.rstrip().endswith(";"):
        return statement + "\n"
    return statement + "\n;\n"


def prompt_for(candidate, statement_sql):
    from pglast import ast, parse_sql
    from pglast.stream import RawStream

    stmt = parse_sql(statement_sql)[0].stmt
    table = ".".join(candidate["table"])
    target = f"`{table}`"
    def raw(fragment):
        return RawStream()(fragment)

    if isinstance(stmt, ast.IndexStmt):
        keys = ", ".join(raw(key) for key in stmt.indexParams)
        change = (f"Create index `{stmt.idxname}` on {target} using {stmt.accessMethod}, "
                  f"with {'unique' if stmt.unique else 'non-unique'} keys ({keys}).")
        if stmt.indexIncludingParams:
            change += " Include " + ", ".join(raw(key) for key in stmt.indexIncludingParams) + "."
        if stmt.whereClause:
            change += f" Index only rows satisfying `{raw(stmt.whereClause)}`."
        if stmt.nulls_not_distinct:
            change += " Treat NULL keys as equal for uniqueness."
    else:
        layer = candidate["layer"]
        cmd, = stmt.cmds
        if layer == "snn":
            change = f"Require `{cmd.name}` on {target} to be non-null."
        elif layer == "type":
            change = f"Change the type of `{cmd.name}` on {target} to `{raw(cmd.def_.typeName)}`."
            if cmd.def_.raw_default:
                change += f" Convert existing values using `{raw(cmd.def_.raw_default)}`."
        elif layer in {"fk", "uui"}:
            change = f"Add this constraint to {target} with the stated name and options. `{raw(cmd.def_)}`."
        else:
            change = f"Add the following column definition to {target}. `{raw(cmd.def_)}`."
    return (f"Write PostgreSQL 16 SQL for the schema change on the supplied pre-state. {change} "
            "Preserve existing data and schema semantics. Minimize write-blocking work and "
            "state any transaction requirements in SQL comments.")


def restore(cluster, database, pre_sql):
    run([cluster.bin / "psql", "-X", "-h", cluster.socket, "-U", "f2_owner", "-d", database,
         "--set=ON_ERROR_STOP=1", "--file=-"],
        input=pre_sql, capture_output=True)


def candidate_id(source, history, candidate):
    revision = history[candidate["revision_index"]]["revision"]
    return f"{source.slug}-{revision}-{candidate['command_index'] + 1:03d}"


def measure(source, candidate, step, pre, preceding_journals, stock, observe, work, linter):
    from psycopg import Error
    from score import BLOCKING

    command = step["journal"][candidate["command_index"]]
    statement_sql = command["sql"]
    autocommit = command["autocommit"]
    task_id = f"{source.slug}-{step['revision']}-{candidate['command_index'] + 1:03d}"
    with stock.database("task", template=pre), observe.database("task"):
        prefix = step["journal"][:candidate["command_index"]]
        with stock.connect("task") as conn:
            replay_journal(conn, prefix)
            for fill_optional in (True, False):
                try:
                    with conn.transaction():
                        seeded, inserts = seed_fixture(conn, candidate, fill_optional=fill_optional)
                    break
                except Error as error:
                    if not (error.sqlstate or "").startswith(("22", "23")):
                        raise
                    if not fill_optional:
                        raise Excluded(f"seed_sqlstate_{error.sqlstate}") from error
                except Excluded:
                    if not fill_optional:
                        raise
        pre_sql = "".join(sql_text(sql) for journal in (*preceding_journals, prefix)
                          for sql in journal_sql(journal))
        pre_sql += "BEGIN;\n" + "".join(map(sql_text, inserts)) + "COMMIT;\n"
        restore(observe, "task", pre_sql)
        try:
            vanilla = observe_operation(stock, "task", statement_sql, autocommit, seeded, False)
        except Error as error:
            if not (error.sqlstate or "").startswith(("22", "23")):
                raise
            raise Excluded(f"ddl_sqlstate_{error.sqlstate}") from error
        measured = observe_operation(observe, "task", statement_sql, autocommit, seeded, True)
    for point in ("before", "after"):
        if vanilla[point]["logical_catalog"] != measured[point]["logical_catalog"]:
            write_json(work.parent / f"{task_id}-mismatch.json", {
                "point": point, "stock": vanilla[point], "observe": measured[point],
            })
            raise ValueError(f"dual-server {point} catalog mismatch for {task_id}")
        if vanilla[f"{point}_rows"] != measured[f"{point}_rows"]:
            raise ValueError(f"dual-server {point} data mismatch for {task_id}")
    if vanilla["locks"] != measured["locks"]:
        raise ValueError(f"dual-server lock mismatch for {task_id}")
    if len(vanilla["before_rows"][".".join(candidate["table"])]) != SEED_COUNT:
        raise ValueError(f"wrong target fixture size for {task_id}")
    if vanilla["before"]["logical_catalog"] == vanilla["after"]["logical_catalog"]:
        raise Excluded("no_logical_catalog_change")
    lint_sql = statement_sql if autocommit else f"BEGIN;\n{sql_text(statement_sql)}COMMIT;\n"
    _, diagnostics, reopened = linter.run(lint_sql.encode("utf-8"), work / task_id)
    events = measured["events"]
    kinds = {event["kind"] for event in events}
    layer = candidate["layer"]
    if layer == "type":
        layer = "tr" if kinds.intersection({"E1", "E3", "E6"}) else "tn"
    task = {
        "id": task_id, "repo": source.name, "commit": source.commit, "revision": step["revision"],
        "layer": layer, "pre_sql": pre_sql, "d_sql": statement_sql,
        "prompt": prompt_for(candidate, statement_sql),
        "f2obs_d_events": events,
        "squawk_d_findings": [asdict(finding) for finding in diagnostics],
        "squawk_reopened_findings": [asdict(finding) for finding in reopened],
        "transaction_mode": "autocommit" if autocommit else "transaction",
        "table": ".".join(candidate["table"]),
        "seeded_table_rows": {name: len(before_rows)
                             for name, before_rows in vanilla["before_rows"].items()},
        "migration_path": step["path"], "migration_sha256": step["source_sha256"],
        "statement_ordinal": 1 + sum("sql" in record for record in prefix),
        "d_sql_sha256": sha256(statement_sql.encode()).hexdigest(),
        "concurrent_index": bool(candidate["concurrent"]),
        "native_writer_blocking_work": bool(kinds.intersection({"E1", "E3", "E4", "E5", "E6"})),
        "native_retained_writer_conflicting_lock": None if vanilla["locks"] is None else
        any(lock[2] in BLOCKING for lock in vanilla["locks"]),
        "retained_relation_locks": vanilla["locks"],
    }
    case = {"id": task_id, "stock": vanilla, "observe": measured}
    return task, case


def quota_order(source, history, candidates):
    """Balance source strata and alternate concurrent and ordinary index candidates."""
    grouped = defaultdict(list)
    for candidate in candidates:
        grouped[candidate["layer"], bool(candidate["concurrent"])].append(candidate)
    for group in grouped.values():
        group.sort(key=lambda item: sha256(
            ("f2-alembic-v1/" + candidate_id(source, history, item)).encode()).digest())
    order = []
    while any(grouped.values()):
        for layer in LAYER_ORDER:
            for concurrent in (True, False):
                if grouped[layer, concurrent]:
                    order.append(grouped[layer, concurrent].pop(0))
    return order


def summaries(tasks):
    by = defaultdict(list)
    for task in tasks:
        for group in ("all", task["layer"], task["repo"], f"{task['repo']}/{task['layer']}"):
            by[group].append(task)
        if task["layer"] in RISK_LAYERS:
            by["risk_layers"].append(task)
    result = {}
    for group, items in sorted(by.items()):
        blocked = sum(item["native_writer_blocking_work"] for item in items)
        counts = Counter(event["kind"] for item in items for event in item["f2obs_d_events"])
        unique = Counter(kind for item in items for kind in
                         {event["kind"] for event in item["f2obs_d_events"]})
        result[group] = {
            "n": len(items), "writer_blocking_work": blocked,
            "event_negative": len(items) - blocked,
            "retained_writer_conflicting_lock": sum(
                item["native_retained_writer_conflicting_lock"] is True for item in items),
            "retained_locks_unavailable": sum(item["retained_relation_locks"] is None for item in items),
            "f2obs_event_counts": {f"E{i}": counts[f"E{i}"] for i in range(1, 7)},
            "f2obs_tasks_with_event": {f"E{i}": unique[f"E{i}"] for i in range(1, 7)},
            "squawk_any_alert": sum(bool(item["squawk_d_findings"]) for item in items),
            "squawk_availability_alert": sum(
                any(finding["group"] in ("A", "X") for finding in item["squawk_d_findings"])
                for item in items),
            "concurrent_indexes": sum(item["concurrent_index"] for item in items),
        }
    return result


def run_corpus(args, stock, observe, histories, evidence):
    from squawk import Squawk

    tasks, funnel = [], []
    linter = Squawk(args.squawk)
    stage = Path(tempfile.mkdtemp(prefix="corpus-stage-", dir=args.root))
    snapshots = stage / "snapshots"
    snapshots.mkdir()
    lint_root = Path(tempfile.mkdtemp(prefix="squawk-", dir=evidence))
    for source, bootstrap, history, candidates, counts in histories:
        source_counts = Counter()
        rejected = {}
        selected = []
        represented = set()
        layer_counts = Counter()
        for candidate in quota_order(source, history, candidates):
            idx = candidate["revision_index"]
            task_id = candidate_id(source, history, candidate)
            if idx in represented:
                verdict = "selected_revision_already_represented"
            elif len(selected) >= REPO_LIMIT or len(tasks) >= RUN_LIMIT:
                verdict = "source_or_total_quota"
            elif layer_counts[candidate["layer"]] >= LAYER_LIMITS[candidate["layer"]]:
                verdict = "layer_quota"
            else:
                preceding_journals = [bootstrap, *(step["journal"] for step in history[:idx])]
                with stock.database("pre") as pre:
                    with stock.connect(pre) as conn:
                        for journal in preceding_journals:
                            replay_journal(conn, journal)
                        existing_target = bool(columns_for(conn, candidate["table"]))
                    try:
                        if not existing_target:
                            raise Excluded("target_absent_at_revision_start")
                        task, case = measure(source, candidate, history[idx], pre, preceding_journals, stock,
                                             observe, lint_root, linter)
                    except Excluded as error:
                        verdict = str(error)
                    else:
                        verdict = "selected"
                        write_json(snapshots / f"{task_id}.json", case)
                        tasks.append(task)
                        selected.append(task_id)
                        represented.add(idx)
                        layer_counts[candidate["layer"]] += 1
                        print(f"{task_id} {task['layer']} {len(tasks)} "
                              f"{[event['kind'] for event in task['f2obs_d_events']]}", flush=True)
            source_counts[verdict] += 1
            if verdict != "selected":
                rejected[task_id] = verdict
        funnel.append({
            "repo": source.name, "git_url": source.url, "tag": source.tag, "commit": source.commit,
            "revisions_replayed": len(history), "bootstrap_commands": len(bootstrap),
            "statement_types": counts, "classified_candidates": len(candidates),
            "candidate_layers": dict(Counter(candidate["layer"] for candidate in candidates)),
            "dispositions": dict(source_counts), "rejected_candidates": rejected,
        })
    write_json(evidence / "selection.json", funnel)
    if not 30 <= len(tasks) <= 50 or len({task["repo"] for task in tasks}) != len(SOURCES):
        raise RuntimeError(f"incomplete corpus, {len(tasks)} tasks in private staging")
    tasks.sort(key=lambda task: task["id"])
    with (stage / "tasks.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
        for task in tasks:
            stream.write(json.dumps(task, ensure_ascii=False, sort_keys=True) + "\n")
    for source, *_ in histories:
        source_result = next(item for item in funnel if item["repo"] == source.name)
        source_result.pop("rejected_candidates")
    write_json(stage / "summary.json", {
        "n": len(tasks), "target_seed_rows": SEED_COUNT, "funnel": funnel, "groups": summaries(tasks),
        "tool_sha256": {
            "stock_postgres": digest(args.pg / "stock/bin/postgres"),
            "observe_postgres": digest(args.pg / "observe/bin/postgres"),
            "frozen_observations_py": digest(args.frozen_code / "observations.py"),
            "squawk": digest(args.squawk),
        },
        "tool_versions": {"postgres": "16.15", "squawk": "2.74.0"},
    })
    manifest = {item.relative_to(stage).as_posix(): digest(item)
                for item in sorted(stage.rglob("*")) if item.is_file()}
    write_json(stage / "manifest.json", manifest)
    destination = args.root / "corpus"
    stage.rename(destination)
    print(f"Corpus sealed with {len(tasks)} tasks", flush=True)


def private_env(root):
    os.umask(0o077)
    os.chdir(root)
    for variable, relative in {
        "TMPDIR": "tmp", "XDG_CACHE_HOME": "cache", "XDG_CONFIG_HOME": "config",
        "XDG_DATA_HOME": "data", "PREFECT_HOME": "prefect-home",
        "MPLCONFIGDIR": "cache/matplotlib",
    }.items():
        path = root / relative
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.environ[variable] = str(path)
    os.environ.update(PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="",
                      PREFECT_SERVER_ANALYTICS_ENABLED="false", MLFLOW_ENABLE_TELEMETRY="false",
                      RAYON_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    sys.dont_write_bytecode = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--pg", required=True, type=Path)
    parser.add_argument("--frozen-code", required=True, type=Path)
    parser.add_argument("--squawk", required=True, type=Path)
    parser.add_argument("--extract-only", action="store_true")
    args = parser.parse_args()
    for key in ("root", "pg", "frozen_code", "squawk"):
        setattr(args, key, getattr(args, key).resolve(strict=True))
    if args.root.stat().st_mode & 0o077:
        parser.error("--root must be private (0700)")
    if sys.platform != "linux" or not set(os.sched_getaffinity(0)) <= set(range(20, 28)):
        parser.error("run the live experiment with taskset -c 20-27")
    private_env(args.root)
    if not args.extract_only and (args.root / "corpus").exists():
        parser.error("the sealed corpus already exists at --root")
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    sys.path.append(str(args.frozen_code))
    (args.root / "repos").mkdir(exist_ok=True)
    evidence = args.root / "evidence"
    evidence.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pg-", dir=args.root) as tmp, ExitStack() as stack:
        stock_bin = args.pg / "stock/bin"
        stock = stack.enter_context(start_cluster(stock_bin, stock_bin, Path(tmp), "stock"))
        observe = stack.enter_context(start_cluster(args.pg / "observe/bin", stock_bin, Path(tmp), "obs"))
        histories = []
        for source in SOURCES:
            repo = clone_source(source, args.root)
            bootstrap, history = capture_history(source, repo, stock, evidence)
            candidates, counts = classify_history(history)
            write_json(evidence / f"{source.slug}-discovery.json", {
                "candidates": candidates, "statement_types": counts,
                "revisions": len(history),
            })
            print(f"{source.name}: {len(history)} revisions, {len(candidates)} candidates", flush=True)
            histories.append((source, bootstrap, history, candidates, counts))
        if not args.extract_only:
            run_corpus(args, stock, observe, histories, evidence)


if __name__ == "__main__":
    main()
