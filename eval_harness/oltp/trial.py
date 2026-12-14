"""OLTP clients, PostgreSQL lock sampling, and one cloned trial."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from dataclasses import asdict, dataclass
import json
import random
from threading import Barrier, Event
from time import perf_counter_ns, sleep

from ddl import execute, set_timeout
from oltp_metrics import locks_in_window, requests_in_window


CLOCK = perf_counter_ns
REQUEST_FIELDS = ("role", "client", "start_ns", "end_ns", "sqlstate")
LOCK_INTERVAL_NS = 5_000_000
ROLES = ("read", "read", "read", "read", "write", "write")
LOCK_QUERY = """
WITH activity AS MATERIALIZED (
    SELECT pid, application_name, wait_event_type, wait_event
    FROM pg_stat_activity
    WHERE datname = current_database()
      AND application_name IN ('p14_read', 'p14_write', 'p14_ddl', 'p14_long_read')
), locks AS MATERIALIZED (
    SELECT a.pid, a.application_name, l.relation, l.locktype, l.mode, l.granted,
           CASE WHEN l.waitstart IS NOT NULL THEN
               greatest(0, (extract(epoch FROM (clock_timestamp() - l.waitstart)) * 1e9)::bigint)
           END AS age
    FROM pg_locks l JOIN activity a USING (pid)
    WHERE l.locktype = 'relation' OR NOT l.granted
), waits AS (
    SELECT a.pid, a.application_name, a.wait_event, max(l.age) AS age
    FROM activity a LEFT JOIN locks l ON a.pid = l.pid AND NOT l.granted
    WHERE a.wait_event_type = 'Lock'
    GROUP BY a.pid, a.application_name, a.wait_event
)
SELECT coalesce((SELECT json_agg(locks) FROM locks), '[]'),
       coalesce((SELECT json_agg(waits) FROM waits), '[]')
"""


@dataclass(frozen=True)
class Workload:
    table: tuple
    keys: tuple
    read_sql: object
    write_sql: object
    write_type: str
    write_column: str | None = None


def target_state(cur, table, *, count=True):
    from psycopg2.sql import Identifier, SQL

    name = Identifier(*table)
    cur.execute("""
        SELECT r.oid, pg_relation_filenode(r.oid), pg_relation_size(r.oid),
               pg_table_size(r.oid), pg_total_relation_size(r.oid)
        FROM pg_class r JOIN pg_namespace n ON n.oid = r.relnamespace
        WHERE n.nspname = %s AND r.relname = %s
    """, table)
    oid, filenode, heap, table_size, total_size = cur.fetchone()
    rows = None
    if count:
        cur.execute(SQL("SELECT count(*) FROM {}").format(name))
        rows = cur.fetchone()[0]
    return dict(oid=oid, filenode=filenode, heap_bytes=heap, table_bytes=table_size,
                total_bytes=total_size, rows=rows)


def client(cluster, database, role, marker, ready, stop, workload, seed):
    rng = random.Random(seed)
    rows = []
    with closing(cluster.connect(database, f"p14_{role}")) as conn, conn.cursor() as cur:
        set_timeout(cur, "lock_timeout", 30_000)
        set_timeout(cur, "statement_timeout", 35_000)
        ready.wait(timeout=20)
        marker.wait(timeout=20)
        query = workload.read_sql if role == "read" else workload.write_sql
        while not stop.is_set():
            key = rng.choice(workload.keys)
            start = CLOCK()
            state = ""
            try:
                cur.execute(query, key)
                if cur.rowcount != 1:
                    state = "rowcount"
                if role == "read" and state == "":
                    cur.fetchone()
            except Exception as exc:
                state = getattr(exc, "pgcode", None)
                if state is None:
                    raise
            rows.append(dict(role=role, client=seed, start_ns=start, end_ns=CLOCK(), sqlstate=state))
            if state not in ("", "55P03"):
                stop.set()
    return rows


def sampler(cluster, database, target, ready, marker, stop):
    rows = []
    with closing(cluster.connect(database, "p14_sample")) as conn, conn.cursor() as cur:
        set_timeout(cur, "statement_timeout", 5_000)
        ready.wait(timeout=20)
        marker.wait(timeout=20)
        deadline = CLOCK()
        while not stop.is_set():
            before = CLOCK()
            cur.execute(LOCK_QUERY)
            locks, waiting = cur.fetchone()
            after = CLOCK()
            rows.append({
                "ns": (before + after) // 2, "query_ns": after - before,
                "locks": [dict(backend=x["pid"], role=x["application_name"][4:],
                               kind=x["locktype"], mode=x["mode"], granted=x["granted"],
                               target=x["relation"] == target, age_ns=x["age"]) for x in locks],
                "waiting": [dict(backend=x["pid"], role=x["application_name"][4:],
                                 event=x["wait_event"], age_ns=x["age"]) for x in waiting],
            })
            deadline += LOCK_INTERVAL_NS
            if deadline < after:
                deadline = after
            stop.wait((deadline - after) / 1e9)
    return rows


def long_read(cluster, database, table, ready):
    from psycopg2.sql import Identifier, SQL

    with closing(cluster.connect(database, "p14_long_read")) as conn, conn.cursor() as cur:
        set_timeout(cur, "statement_timeout", 15_000)
        cur.execute("BEGIN")
        begin = CLOCK()
        ready.set()
        cur.execute(SQL("SELECT count(*) FROM {}").format(Identifier(*table)))
        count = cur.fetchone()[0]
        cur.execute("SELECT pg_sleep(3.0)")
        cur.execute("COMMIT")
        return begin, CLOCK(), count


def verify_long_read(cluster, database, target, ready):
    if not ready.wait(10):
        raise RuntimeError("long reader failed to start")
    # Wait until the SELECT has held the table lock for the lead-in period.
    with closing(cluster.connect(database, "p14_admin")) as conn, conn.cursor() as cur:
        deadline = CLOCK() + 2_000_000_000
        while CLOCK() < deadline:
            cur.execute("""
                SELECT EXISTS (SELECT FROM pg_locks l JOIN pg_stat_activity a USING (pid)
                    WHERE l.relation = %s AND l.mode = 'AccessShareLock' AND l.granted
                    AND a.datname = current_database() AND a.application_name = 'p14_long_read')
            """, (target,))
            if cur.fetchone()[0]:
                sleep(0.200)
                return
            sleep(0.005)
    raise RuntimeError("long reader failed to obtain AccessShareLock")


def write_raw(out, requests, samples):
    out.mkdir(parents=True, exist_ok=False)
    with (out / "requests.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, REQUEST_FIELDS)
        writer.writeheader()
        writer.writerows(requests)
    with (out / "locks.jsonl").open("w", encoding="utf-8") as stream:
        for sample in samples:
            stream.write(json.dumps(sample, separators=(",", ":")) + "\n")


def run_trial(cluster, database, workload, statements, out, *, rows, retry=False,
              with_reader=False, invariant=None):
    stop, marker, reader_ready = Event(), Event(), Event()
    ready = Barrier(len(ROLES) + 2)
    with closing(cluster.connect(database, "p14_admin")) as admin, admin.cursor() as cur:
        before = target_state(cur, workload.table)
        if before["rows"] != rows:
            raise ValueError("clone has incorrect pre-migration row count")
        with ThreadPoolExecutor(max_workers=len(ROLES) + 2) as threads:
            clients = [
                threads.submit(client, cluster, database, role, marker, ready, stop, workload,
                               20261206 + i)
                for i, role in enumerate(ROLES)
            ]
            lock_run = threads.submit(sampler, cluster, database, before["oid"], ready, marker, stop)
            reader_window = None
            try:
                ready.wait(timeout=20)
                warm_start = CLOCK()
                marker.set()
                sleep(0.500)
                reader = None
                if with_reader:
                    reader = threads.submit(long_read, cluster, database, workload.table, reader_ready)
                    verify_long_read(cluster, database, before["oid"], reader_ready)
                with closing(cluster.connect(database, "p14_ddl")) as ddl_conn:
                    ddl = execute(ddl_conn, statements, retry=retry)
                if reader:
                    reader_window = reader.result()
            finally:
                sleep(0.200)
                end = CLOCK()
                stop.set()
                marker.set()
            requests = [row for future in clients for row in future.result()]
            samples = lock_run.result()
        after = target_state(cur, workload.table)
        if invariant and not ddl.error:
            invariant(cur)
    requests.sort(key=lambda req: (req["start_ns"], req["client"]))
    write_raw(out, requests, samples)
    windows = {"ddl": (ddl.start_ns, ddl.end_ns), "trial": (warm_start, end)}
    if reader_window:
        windows["long_read_ddl"] = (min(reader_window[0], ddl.start_ns),
                                   max(reader_window[1], ddl.end_ns))
    summarized = {
        name: {"start_ns": start, "end_ns": stop_ns,
               "requests": requests_in_window(requests, start, stop_ns),
               "locks": locks_in_window(samples, start, stop_ns)}
        for name, (start, stop_ns) in windows.items()
    }
    return {"ddl": asdict(ddl), "ddl_wall_ns": ddl.end_ns - ddl.start_ns,
            "ddl_lock_timeout_attempts": sum(row["sqlstate"] == "55P03" for row in ddl.attempts),
            "windows": summarized, "write_type": workload.write_type, "write_column": workload.write_column,
            "table_rewritten": before["filenode"] != after["filenode"],
            "before": before, "after": after, "long_read": reader_window,
            "row_count_matches": after["rows"] == before["rows"],
            "size_delta": {key: after[key] - before[key]
                           for key in ("heap_bytes", "table_bytes", "total_bytes")},
            "sampler_target_period_ns": LOCK_INTERVAL_NS}
