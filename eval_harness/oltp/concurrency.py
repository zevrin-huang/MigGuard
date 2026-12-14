# Reference source from the paper's evaluation harness (see README.md §Scope of This Release).
"""§6 concurrent OLTP workload extensions for transaction scopes and long-reader trials."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from threading import Barrier, Event
from time import perf_counter_ns, sleep

from common import admin
from ddl import DDLResult, MAX_RETRIES, Statement, execute, set_timeout
from oltp_metrics import locks_in_window, requests_in_window
import trial as p14_trial
from trial import LOCK_INTERVAL_NS, client, sampler, target_state, verify_long_read, write_raw

# PostgreSQL serializes an OID as a JSON string. Normalize to an integer in
# the query so the sampled relation can be matched to target_state's integer.
p14_trial.LOCK_QUERY = p14_trial.LOCK_QUERY.replace("l.relation, l.locktype", "l.relation::bigint AS relation, l.locktype")


def selective_attach(connection, statements):
    if len(statements) != 2:
        raise ValueError("selective retry requires CIC followed by attachment")
    build = execute(connection, statements[:1])
    if build.error:
        return build
    with connection.cursor() as cur:
        for retry in range(MAX_RETRIES + 1):
            started = perf_counter_ns()
            sqlstate = None
            cur.execute("BEGIN")
            try:
                cur.execute("SET LOCAL lock_timeout = '100ms'")
                cur.execute(statements[1].sql)
                cur.execute("COMMIT")
            except Exception as exc:
                cur.execute("ROLLBACK")
                sqlstate = getattr(exc, "pgcode", None)
                if not sqlstate:
                    raise
            build.attempts.append(dict(step=2, attempt=retry, sqlstate=sqlstate,
                                       start_ns=started, end_ns=perf_counter_ns()))
            if sqlstate != "55P03" or retry == MAX_RETRIES:
                return DDLResult(build.start_ns, perf_counter_ns(), build.attempts,
                                 sqlstate, 2 if sqlstate else None)
            sleep(0.150)


def reader(cluster, database, table, ready, release, offset):
    from psycopg2.sql import SQL, Identifier

    if offset and release.wait(offset):
        return None
    with closing(cluster.connect(database, "p14_long_read")) as conn, conn.cursor() as cur:
        set_timeout(cur, "statement_timeout", 45_000)
        cur.execute("BEGIN")
        begin = perf_counter_ns()
        cur.execute(SQL("SELECT count(*) FROM {}").format(Identifier(*table)))
        count = cur.fetchone()[0]
        acquired = perf_counter_ns()
        ready.set()
        cur.execute("SELECT pg_sleep(3.0)")
        cur.execute("COMMIT")
        return dict(begin_ns=begin, lock_held_by_ns=acquired, end_ns=perf_counter_ns(), rows=count)


def slower_requests(requests, start, end):
    result = {}
    for threshold in (100, 250, 500):
        by_role = {}
        for role in ("read", "write"):
            intervals = sorted((r["start_ns"], r["end_ns"]) for r in requests if r["role"] == role
                               and r["end_ns"] > start and r["start_ns"] < end
                               and r["end_ns"] - r["start_ns"] > threshold * 1_000_000)
            union = []
            for first, last in intervals:
                a, b = max(first, start), min(last, end)
                if union and a <= union[-1][1]:
                    union[-1][1] = max(b, union[-1][1])
                else:
                    union.append([a, b])
            by_role[role] = {"requests": len(intervals),
                             "client_time_ns": sum(b - a for a, b in intervals),
                             "excess_client_time_ns": sum(b - a - threshold * 1_000_000 for a, b in intervals),
                             "episode_count": len(union), "union_window_ns": sum(b - a for a, b in union)}
        result[str(threshold)] = by_role
    return result


def enclosing_ax(samples, steps, target_step):
    span = next(step for step in steps if step["step"] == target_step)
    matching = [sample["ns"] for sample in samples if any(
        lock["role"] == "ddl" and lock["target"] and lock["granted"] and lock["mode"] == "AccessExclusiveLock"
        for lock in sample["locks"])]
    hits = [t for t in matching if span["start_ns"] <= t < span["end_ns"]]
    return {"validation_ns": span["end_ns"] - span["start_ns"], "validation_ax_samples": len(hits),
            "validation_ax_first_ns": min(hits, default=None), "validation_ax_last_ns": max(hits, default=None),
            "all_ax_samples": len(matching), "ax_first_ns": min(matching, default=None),
            "ax_last_ns": max(matching, default=None)}


def trial(cluster, db, workload, statements, path, *, rows, readers=4, writers=2,
          long_offsets=(), regime="no_timeout", validation_step=None, invariant=None):
    stop, start_work, long_ready, release = Event(), Event(), Event(), Event()
    roles = ("read",) * readers + ("write",) * writers
    ready = Barrier(len(roles) + 2)
    with admin(cluster, db) as connection, connection.cursor() as cur:
        before = target_state(cur, workload.table)
        if before["rows"] != rows:
            raise ValueError("unexpected trial clone row count")
        with ThreadPoolExecutor(max_workers=len(roles) + len(long_offsets) + 1) as threads:
            clients = [threads.submit(client, cluster, db, role, start_work, ready, stop, workload, 20261206+i)
                       for i, role in enumerate(roles)]
            sample_run = threads.submit(sampler, cluster, db, before["oid"], ready, start_work, stop)
            long_runs = []
            try:
                ready.wait(timeout=20)
                warm = perf_counter_ns()
                start_work.set()
                sleep(0.500)
                if long_offsets:
                    long_runs = [threads.submit(reader, cluster, db, workload.table, long_ready, release, offset)
                                 for offset in long_offsets]
                    verify_long_read(cluster, db, before["oid"], long_ready)
                with closing(cluster.connect(db, "p14_ddl")) as ddl_conn:
                    ddl = (selective_attach(ddl_conn, statements) if regime == "selective_attach"
                           else execute(ddl_conn, statements, retry=regime == "lock_timeout_retry"))
                release.set()
                long_readers = [row for job in long_runs if (row := job.result()) is not None]
            finally:
                release.set()
                sleep(0.200)
                end = perf_counter_ns()
                stop.set()
                start_work.set()
            requests = sorted((row for worker in clients for row in worker.result()),
                              key=lambda row: (row["start_ns"], row["client"]))
            locks = sample_run.result()
        after = target_state(cur, workload.table)
        cur.execute("SELECT indisvalid, indisready FROM pg_index WHERE indrelid=%s", (after["oid"],))
        invalid_indexes = sum(not valid for valid, _ in cur)
        if invariant and not ddl.error:
            invariant(cur)
    write_raw(path, requests, locks)
    windows = {"ddl": (ddl.start_ns, ddl.end_ns), "trial": (warm, end)}
    if long_readers:
        windows["long_read_ddl"] = (min(row["begin_ns"] for row in long_readers),
                                    max(ddl.end_ns, *(row["end_ns"] for row in long_readers)))
    out = {"ddl": asdict(ddl), "ddl_wall_ns": ddl.end_ns - ddl.start_ns, "before": before,
           "after": after, "row_count_matches": before["rows"] == after["rows"], "invalid_final_indexes": invalid_indexes,
           "invalid_cic_attempts": sum(a.get("invalid_index_removed", False) for a in ddl.attempts),
           "ddl_lock_timeout_attempts": sum(a["sqlstate"] == "55P03" for a in ddl.attempts),
           "write_type": workload.write_type, "write_column": workload.write_column,
           "long_readers": long_readers, "reader_clients": readers, "writer_clients": writers,
           "table_rewritten": after["filenode"] != before["filenode"], "sampler_target_period_ns": LOCK_INTERVAL_NS,
           "size_delta": {f: after[f] - before[f] for f in ("heap_bytes", "table_bytes", "total_bytes")},
           "windows": {name: {"start_ns": start, "end_ns": finish,
                               "requests": requests_in_window(requests, start, finish),
                               "locks": locks_in_window(locks, start, finish),
                               "slow_requests": slower_requests(requests, start, finish)}
                       for name, (start, finish) in windows.items()}}
    if validation_step is not None and not ddl.error:
        out["validation_lock"] = enclosing_ax(locks, ddl.attempts, validation_step)
    return out
