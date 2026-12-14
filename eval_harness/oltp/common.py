"""Frozen inputs and disposable PostgreSQL instances for R2-C."""

from contextlib import closing, contextmanager
from collections import defaultdict
from dataclasses import replace
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2] / "data"
PERSISTENT = ROOT / "f2-main/v24-resources/persistent"
EVIDENCE = PERSISTENT / "base-v242b/frame-evidence"
PHASE2 = ROOT / "f2-phase2"
ALEMBIC = ROOT / "f2-alembic"
TIMING = ROOT / "f2-timing-1m/src"
REF = HERE / "references"
SEED = 20261206
LAYERS = ("snn", "uui", "fk", "ci", "tn", "tr", "cd")


def dump(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def check_environment():
    import resource

    if (os.sched_getaffinity(0) != set(range(16, 24)) or os.nice(0) != 19
            or os.environ.get("CUDA_VISIBLE_DEVICES") != "" or not sys.dont_write_bytecode):
        raise RuntimeError("run with CPU affinity 16–23, nice 19, no GPU and no bytecode")
    # Limit address space for this driver and inherited child processes.
    resource.setrlimit(resource.RLIMIT_AS, (8 * 1024**3, 8 * 1024**3))
    def interrupted(*_):
        raise KeyboardInterrupt("experiment interrupted")
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)


def hardware(scratch=HERE):
    def cmd(*args):
        return subprocess.check_output(args, text=True).strip()

    cpu = dict(line.split(":", 1) for line in cmd("lscpu").splitlines() if ":" in line)
    return {"cpu": cpu["Model name"].strip(), "cores_per_socket": int(cpu["Core(s) per socket"]),
            "sockets": int(cpu["Socket(s)"]), "threads_per_core": int(cpu["Thread(s) per core"]),
            "logical_cpus": os.cpu_count(), "affinity": sorted(os.sched_getaffinity(0)),
            "memory_bytes": os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"),
            "kernel": platform.release(), "devices": cmd("lsblk", "-d", "-o", "MODEL,ROTA,TRAN"),
            "scratch_filesystem": cmd("findmnt", "-n", "-o", "FSTYPE", "-T", str(scratch))}


def settings(cluster):
    names = ("server_version_num", "listen_addresses", "fsync", "synchronous_commit",
             "autovacuum", "full_page_writes", "shared_buffers", "work_mem", "maintenance_work_mem",
             "max_parallel_maintenance_workers", "max_parallel_workers", "max_wal_size",
             "checkpoint_timeout", "deadlock_timeout", "log_lock_waits", "max_connections")
    with closing(cluster.connect("postgres", "p14_admin")) as connection, connection.cursor() as cur:
        cur.execute("SELECT name,setting,unit FROM pg_settings WHERE name = ANY(%s)", (list(names),))
        return {name: {"value": value, "unit": unit} for name, value, unit in cur}


@contextmanager
def instance(observed=False, durable=True, lock_log=False):
    from cluster import ADMIN, PORT, Cluster, binary_versions, pg_command
    from replay import Cluster as ObserverCluster

    stock = PERSISTENT / "tools/pg/stock/bin"
    engine = PERSISTENT / "tools/pg" / ("observe" if observed else "stock") / "bin"
    binary_versions(stock)
    if pg_command(engine, "postgres", "--version").stdout.split()[-1] != "16.15":
        raise ValueError("PostgreSQL 16.15 required")
    with (TemporaryDirectory(prefix="pg-", dir=HERE) as temp,
          TemporaryDirectory(prefix="r2c-sock-", dir="/tmp") as socket_name):
        scratch = Path(temp)
        data, socket, log = scratch / "data", Path(socket_name), scratch / "server.log"
        if socket.stat().st_mode & 0o777 != 0o700:
            raise RuntimeError("unsafe socket permissions")
        persist = "on" if durable else "off"
        options = (f"-k {socket} -p {PORT} -c listen_addresses='' -c autovacuum=off "
                   f"-c fsync={persist} -c synchronous_commit={persist} -c full_page_writes={persist} "
                   "-c lc_messages=C -c TimeZone=UTC -c log_line_prefix='%a|%p|' "
                   "-c log_min_error_statement=panic")
        if observed:
            options += " -c max_parallel_workers=0 -c shared_buffers=96MB"
        if lock_log:
            options += " -c log_lock_waits=on"
        try:
            pg_command(stock, "initdb", "-D", data, "--locale=C", "--encoding=UTF8",
                       "--auth=trust", "-U", ADMIN)
            pg_command(stock, "pg_ctl", "-D", data, "-p", engine / "postgres", "-w", "-o", options,
                       "-l", log, "start")
            yield Cluster(str(socket)), ObserverCluster(socket, PORT, ADMIN, log, observed)
        finally:
            if (data / "postmaster.pid").exists():
                stopped = pg_command(stock, "pg_ctl", "-D", data, "-w", "-m", "fast", "stop", check=False)
                if stopped.returncode:
                    pg_command(stock, "pg_ctl", "-D", data, "-w", "-m", "immediate", "stop")


def evidence(op):
    from candidates import digest, read_json

    record = read_json(EVIDENCE / (digest(op.encode()) + ".json"))
    original = record["V6_inputs"]["original"]
    native = "\n;\n".join((*original["immediate"], *original["deferred"]))
    reference = record["reference_sql"]
    if (record["operation_id"] != op or digest(native.encode()) != record["handoff"]["d_sql_sha256"]
            or digest(reference.encode()) != record["handoff"]["reference_sha256"]):
        raise ValueError("D or R* failed archived digest verification")
    return record, native, reference


def fixture(cur, schema, target, sources, rows, *, parent_rows=1024, nullable_fk_fallback=False,
            spread_foreign_keys=False, secondary_targets=()):
    from fixtures import (FixtureError, catalog, fixture_order, foreign_keys, migration_inputs,
                          seed_table)

    _, future_keys, _ = migration_inputs(sources, validate=False)
    renames, additions = column_changes(sources) if spread_foreign_keys else ({}, {})
    omitted = {}
    for command in schema:
        cur.execute(command)

    def dependencies(table):
        existing = foreign_keys(cur, table)
        additions = future_keys.get(table, set())
        columns = catalog(cur, table)
        names = {col["name"] for col in columns}
        aliases = renames.get(table, {})
        additions = {replace(key, columns=tuple(name if name in names else aliases.get(name, name)
                                                for name in key.columns)) for key in additions}
        keyed = {fk.columns: fk for fk in existing}
        if any(fk.columns in keyed and (keyed[fk.columns].parent != fk.parent or
               (fk.referenced and keyed[fk.columns].referenced != fk.referenced)) for fk in additions):
            raise FixtureError("mismatching_foreign_key_preconditions")
        merged = existing | {fk for fk in additions if fk.columns not in keyed}
        nullable = {col["name"] for col in columns if not col["notnull"]}
        if any(fk.parent == table and not set(fk.columns) <= nullable for fk in merged):
            raise FixtureError("nonnullable_self_reference")
        skip = {fk for fk in merged if fk.parent == table or
                (nullable_fk_fallback and set(fk.columns) <= nullable and fk not in additions)}
        omitted[table] = {col for fk in skip for col in fk.columns}
        return merged - skip

    order = list(dict.fromkeys(table for root in (target, *secondary_targets)
                               for table in fixture_order(root, lambda name: {fk.parent for fk in dependencies(name)})))
    sizes = {table: rows if table == target else parent_rows for table in order}
    if spread_foreign_keys:
        for table in reversed(order):
            singleton_keys = [key for key in (unique_keys(cur, table) + additions.get(table, [])) if len(key) == 1]
            for fk in dependencies(table):
                if set(fk.columns) in singleton_keys:
                    sizes[fk.parent] = max(sizes[fk.parent], sizes[table])
    for table in order:
        if not sizes[table]:
            continue
        errors = []
        constraints = []
        for pattern in ("generated", "defaults"):
            cur.execute("BEGIN")
            try:
                deps = dependencies(table)
                with bounded_numeric_seeds(null_columns=omitted[table]):
                    if spread_foreign_keys:
                        seed_spread(cur, table, sizes[table], deps, sizes, pattern, additions.get(table, []))
                    else:
                        seed_table(cur, table, sizes[table], deps, sizes, pattern)
            except Exception as exc:
                cur.execute("ROLLBACK")
                state = getattr(exc, "pgcode", None)
                if not isinstance(exc, FixtureError) and (not state or state[:2] not in ("22", "23")):
                    raise
                errors.append(state or str(exc))
                constraint = getattr(getattr(exc, "diag", None), "constraint_name", None)
                if constraint:
                    constraints.append(constraint)
            else:
                cur.execute("COMMIT")
                break
        else:
            detail = "/".join((*table, *sorted(set(constraints))))
            raise FixtureError("fixture_values_rejected_" + "_".join(errors) + " at " + detail)
    return order


def unique_keys(cur, table):
    from psycopg2.sql import Identifier

    cur.execute("""SELECT ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(att, position)
                                  JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.att
                                  WHERE k.position <= i.indnkeyatts ORDER BY k.position)
                   FROM pg_index i WHERE i.indrelid=%s::regclass AND i.indisunique""",
                (Identifier(*table).as_string(cur),))
    return [set(fields) for fields, in cur if fields]


def column_changes(sources):
    from fixtures import ast_name
    from pglast import ast
    from protocol import parse

    renames, unique = defaultdict(dict), defaultdict(list)
    for source in sources:
        for statement in parse(source):
            node = statement.node
            if isinstance(node, ast.RenameStmt) and node.renameType.name == "OBJECT_COLUMN":
                renames[ast_name(node.relation)][node.newname] = node.subname
            if isinstance(node, ast.IndexStmt) and node.unique:
                unique[ast_name(node.relation)].append({key.name for key in node.indexParams if key.name})
            if isinstance(node, ast.AlterTableStmt):
                unique[ast_name(node.relation)].extend({key.sval for key in cmd.def_.keys or ()}
                    for cmd in node.cmds if isinstance(cmd.def_, ast.Constraint) and cmd.def_.contype.name == "CONSTR_UNIQUE")
    return renames, unique


def seed_spread(cur, table, rows, foreign, sizes, pattern, future_unique):
    from fixtures import FixtureError, catalog, generated_value, primary_key
    from psycopg2.sql import Identifier, SQL

    keys = unique_keys(cur, table) + future_unique
    composite_foreign = {fk for fk in foreign if any(set(fk.columns) <= key and len(key) > len(fk.columns)
                                                     for key in keys)}
    order = sorted(foreign, key=lambda fk: (fk not in composite_foreign, fk.columns, fk.parent, fk.referenced))
    stride = 1
    bindings, joins = {}, []
    for index, fk in enumerate(order):
        refs = fk.referenced or primary_key(cur, fk.parent)
        if len(refs) != len(fk.columns) or not refs or set(fk.columns) & bindings.keys():
            raise FixtureError("foreign_key_binding_conflict")
        alias = f"p{index}"
        names = SQL(", ").join(map(Identifier, refs))
        offset = stride if fk in composite_foreign else 1
        joins.append(SQL("""JOIN (SELECT {refs}, row_number() OVER (ORDER BY {refs}) AS r2c_slot FROM {parent})
                            AS {alias} ON {slot} = 1 + ((j - 1)::bigint / {stride}) % {size}""").format(
                                refs=names, parent=Identifier(*fk.parent), alias=Identifier(alias),
                                slot=Identifier(alias, "r2c_slot"), stride=SQL(str(offset)),
                                size=SQL(str(sizes[fk.parent]))))
        bindings.update({col: Identifier(alias, ref) for col, ref in zip(fk.columns, refs)})
        if fk in composite_foreign:
            stride = min(rows, stride * sizes[fk.parent])
    columns, values = [], []
    for column in catalog(cur, table):
        name = column["name"]
        expr = bindings.get(name)
        if expr is None:
            value = generated_value(column, pattern)
            width = column["modifier"] - 4
            if (column["typname"] in {"varchar", "bpchar"} and 0 < width < 8
                    and 10**width < rows <= 36**width and any(name in key for key in keys)):
                # Keep short unique strings distinct after crossing the decimal
                # capacity of a real schema column (for example varchar(2)).
                digits = [f"substr('0123456789abcdefghijklmnopqrstuvwxyz', "
                          f"(((j - 1)::bigint / {36**pos}) % 36)::int + 1, 1)"
                          for pos in range(width - 1, -1, -1)]
                value = f"CAST(({' || '.join(digits)}) AS {column['type']})"
            if value is None:
                continue
            expr = SQL(value)
        columns.append(Identifier(name))
        values.append(expr)
    if not columns:
        raise FixtureError("no_insertable_columns")
    cur.execute(SQL("""INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE
                       SELECT {} FROM generate_series(1, {}) AS series(j) {}""").format(
                           Identifier(*table), SQL(", ").join(columns), SQL(", ").join(values),
                           SQL(str(rows)), SQL(" ").join(joins)))
    if cur.rowcount != rows:
        raise FixtureError("fixture_insert_count_mismatch")


def error_code(err):
    from fixtures import FixtureError

    return getattr(err, "pgcode", None) or getattr(err, "sqlstate", None) or (
        str(err) if isinstance(err, FixtureError) else type(err).__name__)


def admin(cluster, database):
    return closing(cluster.connect(database, "p14_admin"))


@contextmanager
def bounded_numeric_seeds(*, null_columns=()):
    import fixtures

    original = fixtures.generated_value

    def generated(column, pattern):
        if column["name"] in null_columns:
            return "NULL"
        value = original(column, pattern)
        shape = re.fullmatch(r"numeric\((\d+),(\d+)\)", column["type"])
        if value is not None and shape and not column["indexed"]:
            precision, scale = map(int, shape.groups())
            if precision > scale:
                return f"CAST((j % {10 ** min(precision-scale, 3)}) AS {column['type']})"
        return value

    fixtures.generated_value = generated
    try:
        yield
    finally:
        fixtures.generated_value = original


def real_workload(cur, op, sources, rows, *, nullable_fk_fallback=False, spread_foreign_keys=False):
    from case_inputs import schema_ddl

    record, native, _ = evidence(op)
    return workload_from_sql(cur, schema_ddl(record["D"]["pre"]), native, record["scope"]["targets"],
                             sources, rows, nullable_fk_fallback=nullable_fk_fallback,
                             spread_foreign_keys=spread_foreign_keys)


def workload_from_sql(cur, schema, native, fixture_targets, sources, rows, *,
                      nullable_fk_fallback=False, spread_foreign_keys=False):
    """R2-C fixture construction from the resolved SQL and target scope."""
    from fixtures import FixtureError, catalog, migration_inputs, primary_key
    from psycopg2.sql import Identifier, SQL
    from trial import Workload

    native_targets, _, _ = migration_inputs((native,), validate=False)
    targets = native_targets & {tuple(table) for table in fixture_targets}
    if not targets or (len(targets) != 1 and not spread_foreign_keys):
        raise FixtureError("ambiguous_target_table")
    if len(targets) > 1:
        from fixtures import ast_name
        from pglast import ast
        from protocol import parse

        nodes = [statement.node for statement in parse(native)]
        type_change_tables = [ast_name(n.relation) for n in nodes if isinstance(n, ast.AlterTableStmt)
                              and any(cmd.subtype.name == "AT_AlterColumnType" for cmd in n.cmds)]
        named_tables = [ast_name(n.relation) for n in nodes if isinstance(n, (ast.AlterTableStmt, ast.IndexStmt, ast.UpdateStmt))]
        target = next(name for name in (*type_change_tables, *named_tables) if name in targets)
    else:
        target = next(iter(targets))
    _, _, protected = migration_inputs(sources, validate=False)
    if spread_foreign_keys:
        renames, _ = column_changes(sources)
        protected.setdefault(target, set()).update(renames.get(target, {}).values())
    order = fixture(cur, schema, target, (*sources, native), rows,
                    nullable_fk_fallback=nullable_fk_fallback, spread_foreign_keys=spread_foreign_keys,
                    secondary_targets=sorted(targets - {target}))
    for table in order:
        cur.execute(SQL("VACUUM (ANALYZE) {}").format(Identifier(*table)))
    cur.execute("CHECKPOINT")
    keys = primary_key(cur, target)
    if not keys:
        raise FixtureError("primary_key_missing")
    safe_columns = [col["name"] for col in catalog(cur, target)
                    if not (col["indexed"] or col["constrained"] or col["generated"] or col["identity"])
                    and col["name"] not in protected.get(target, ())]
    write_type = "update_nonkey_self_assignment"
    if not safe_columns:
        safe_columns = [col["name"] for col in catalog(cur, target)
                        if not (col["generated"] or col["identity"])
                        and col["name"] not in protected.get(target, ())]
        write_type = "update_constrained_self_assignment"
    if not safe_columns:
        raise FixtureError("safe_write_column_missing")
    name, col = Identifier(*target), Identifier(safe_columns[0])
    fields = SQL(", ").join(map(Identifier, keys))
    predicate = SQL(" AND ").join(SQL("{} = %s").format(Identifier(k)) for k in keys)
    cur.execute(SQL("SELECT {} FROM {} ORDER BY {}").format(fields, name, fields))
    population = tuple(cur)
    if len(population) != rows:
        raise FixtureError("target_count_mismatch")
    read = SQL("SELECT * FROM {} WHERE {}").format(name, predicate)
    write = SQL("UPDATE {} SET {} = {} WHERE {}").format(name, col, col, predicate)
    return Workload(target, population, read, write, write_type, safe_columns[0])
