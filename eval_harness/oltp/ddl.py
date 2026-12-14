"""Execute exact frozen statement slices with PostgreSQL autocommit semantics."""

from dataclasses import dataclass
from threading import Timer
from time import perf_counter_ns, sleep


LOCK_NOT_AVAILABLE = "55P03"
MAX_RETRIES = 60


@dataclass(frozen=True)
class Statement:
    sql: str
    node: object = None
    end: int = 0


def frozen_statements(source):
    from protocol import authorise, parse

    statements = parse(source)
    if not statements:
        raise ValueError("empty SQL extraction")
    for stmt in statements:
        authorise(stmt)
    return [Statement(stmt.sql, stmt.node, stmt.end) for stmt in statements]


def concurrent_index(statement):
    node = statement.node
    if type(node).__name__ == "IndexStmt" and node.concurrent:
        return node.relation.schemaname or "public", node.idxname
    return None


def set_timeout(cursor, name, milliseconds):
    cursor.execute("SELECT pg_catalog.set_config(%s, %s, false)", (name, f"{milliseconds}ms"))


def cleanup_index(cursor, identity):
    from psycopg2.sql import Identifier, SQL

    cursor.execute("""
        SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s
    """, identity)
    found = cursor.fetchone()
    if found is None:
        return False
    if found[0]:
        raise ValueError("timed-out concurrent build left a valid named index")
    cursor.execute(SQL("DROP INDEX CONCURRENTLY {}").format(Identifier(*identity)))
    return True


@dataclass(frozen=True)
class DDLResult:
    start_ns: int
    end_ns: int
    attempts: list
    error: str | None
    error_step: int | None


def execute(connection, statements, *, retry=False, wait=sleep,
            clock=perf_counter_ns, clean=cleanup_index):
    """Retry standalone lock timeouts. Preserve transaction boundaries in frozen SQL."""
    if not connection.autocommit:
        raise ValueError("migration connection requires autocommit")
    steps = list(statements)
    if retry and any(type(step.node).__name__ == "TransactionStmt" for step in steps):
        raise ValueError("statement retries require standalone statements")
    overrides_timeout = any(
        type(step.node).__name__ == "VariableSetStmt"
        and getattr(step.node, "name", None) == "statement_timeout" for step in steps
    )
    attempts = []
    error, error_step = None, None
    with connection.cursor() as cursor:
        set_timeout(cursor, "statement_timeout", 180_000)
        set_timeout(cursor, "lock_timeout", 100 if retry else 0)
        start = clock()
        for step, statement in enumerate(steps, 1):
            for attempt in range(MAX_RETRIES + 1 if retry else 1):
                before = clock()
                state = None
                timer = Timer(180, connection.cancel) if overrides_timeout else None
                if timer:
                    timer.start()
                try:
                    cursor.execute(statement.sql)
                except Exception as exc:
                    state = getattr(exc, "pgcode", None)
                    if state is None:
                        raise
                finally:
                    if timer:
                        timer.cancel()
                        timer.join()
                entry = dict(step=step, attempt=attempt, start_ns=before, end_ns=clock(), sqlstate=state)
                attempts.append(entry)
                if state is None:
                    break
                if connection.get_transaction_status() != 0:
                    cursor.execute("ROLLBACK")
                if not retry or state != LOCK_NOT_AVAILABLE:
                    error, error_step = state, step
                    break
                identity = concurrent_index(statement)
                if identity:
                    # A canceled CIC may leave an invalid catalog entry. Cleanup has
                    # its own bounded wait, and its duration is included in DDL wall time.
                    set_timeout(cursor, "lock_timeout", 30_000)
                    try:
                        entry["invalid_index_removed"] = clean(cursor, identity)
                    except Exception as exc:
                        entry["cleanup_sqlstate"] = getattr(exc, "pgcode", None)
                        error, error_step = entry["cleanup_sqlstate"] or "cleanup_failed", step
                    finally:
                        set_timeout(cursor, "lock_timeout", 100)
                    if error:
                        break
                if attempt == MAX_RETRIES:
                    error, error_step = state, step
                    break
                wait(0.150)
            if error:
                break
        if connection.get_transaction_status() != 0:
            cursor.execute("ROLLBACK")
            error, error_step = error or "unfinished_transaction", error_step or len(steps)
        end = clock()
    return DDLResult(start, end, attempts, error, error_step)
