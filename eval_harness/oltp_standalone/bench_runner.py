"""Local-only PG16 benchmark. See README.md for measurement definitions."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import signal
import subprocess
import tempfile
from threading import Event
import time

import workloads as wl


clock = time.perf_counter_ns
LOCKS = ("AccessShareLock", "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock",
         "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock")


def strongest(modes):
    return max(modes, key=LOCKS.index, default=None)


def percentile(ordered, q):
    """Linear interpolation at (n-1)q, including singleton and empty samples."""
    if not ordered:
        return None
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    return ordered[lo] + (ordered[math.ceil(pos)] - ordered[lo]) * (pos - lo)


def timings(latencies, role):
    values = sorted(latencies)
    metrics = {"ops": len(values), "max_ms": max(values, default=None)}
    for p in (50, 95, 99):
        metrics[f"p{p}_ms"] = percentile(values, p / 100)
    for cutoff in (100, 500):
        metrics[f"blocked_gt_{cutoff}ms"] = sum(x > cutoff for x in values)
    return {f"{role}_{k}": v for k, v in metrics.items()}


def connect(socket, db, app):
    import psycopg2
    conn = psycopg2.connect(host=str(socket), port=5432, user="postgres", dbname=db,
                            application_name=app, connect_timeout=3, options="")
    conn.autocommit = True
    return conn


def stop_postgres(proc):
    if proc.poll() is not None:
        return
    for sig, timeout in ((signal.SIGINT, 30), (signal.SIGQUIT, 30)):
        proc.send_signal(sig)
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass
    # Dedicated process group includes the postmaster and its children.
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)


@contextmanager
def cluster(bindir, data_root, clients, allow_other_16=False):
    import psycopg2
    version = subprocess.check_output([bindir / "postgres", "--version"], text=True).strip()
    if not version.split()[2].startswith("16.") or (not allow_other_16 and version.split()[2] != "16.15"):
        raise ValueError(f"Expected PostgreSQL 16.15 (other 16.x needs --allow-other-16), found {version}")
    # Short private Unix socket path; independent of the potentially long data path.
    with tempfile.TemporaryDirectory(prefix="f2-sock-", dir="/tmp") as sock, \
         tempfile.TemporaryDirectory(prefix="f2-pg-", dir=data_root) as tmp:
        data = Path(tmp) / "data"
        subprocess.run([bindir / "initdb", "-D", data, "-U", "postgres", "-A", "trust",
                        "--no-locale", "--encoding=UTF8"], stdout=subprocess.DEVNULL, check=True)
        with (Path(tmp) / "server.log").open("w+") as log:
            args = [bindir / "postgres", "-D", data, "-k", sock, "-p", "5432"]
            for setting in ("listen_addresses=", "fsync=on", "synchronous_commit=on",
                            "autovacuum=off", f"max_connections={max(30, clients + 8)}"):
                args.extend(["-c", setting])
            proc = subprocess.Popen(args, stdout=log, stderr=log, start_new_session=True)
            try:
                deadline = time.monotonic() + 45
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        with closing(connect(sock, "postgres", "startup")):
                            break
                    except psycopg2.OperationalError:
                        time.sleep(0.05)
                else:
                    log.seek(0)
                    raise RuntimeError("PostgreSQL startup failed: " + log.read()[-4000:])
                yield sock
            finally:
                stop_postgres(proc)


def snapshot(cur, data_root):
    cur.execute("""SELECT name, setting, unit FROM pg_settings WHERE name IN
        ('server_version','server_version_num','shared_buffers','work_mem','maintenance_work_mem',
         'fsync','synchronous_commit','full_page_writes','wal_level','autovacuum',
         'checkpoint_timeout','max_wal_size','track_activities','block_size',
         'max_parallel_maintenance_workers','jit','max_connections','data_checksums')
         ORDER BY name""")
    cpu = Path("/proc/cpuinfo").read_text()
    memory = Path("/proc/meminfo").read_text().splitlines()[0]
    return {
        "pg": {name: {"setting": value, "unit": unit} for name, value, unit in cur.fetchall()},
        "cpu_model": next((x.split(":", 1)[1].strip() for x in cpu.splitlines()
                           if x.startswith(("model name", "Hardware"))), platform.machine()),
        "logical_cpus": os.cpu_count(), "affinity_cpus": len(os.sched_getaffinity(0)),
        "memory": memory, "kernel": platform.release(), "python": platform.python_version(),
        "data_filesystem": subprocess.check_output(["stat", "-f", "-c", "%T", data_root], text=True).strip(),
        "clock": time.get_clock_info("perf_counter").implementation,
    }


def storage(cur):
    cur.execute("""SELECT pg_relation_filenode('items'::regclass), pg_relation_size('items'),
                   pg_table_size('items'), pg_total_relation_size('items')""")
    return dict(zip(("filenode", "heap_main_bytes", "table_size_bytes", "total_bytes"), cur.fetchone()))


def client(sock, db, role, number, cfg, seed, ready, stop):
    import psycopg2
    rng = random.Random(seed)
    records = []
    with closing(connect(sock, db, f"f2/{role}/{number}")) as conn, conn.cursor() as cur:
        cur.execute("SET lock_timeout = %s", (f"{cfg.lock_timeout_ms}ms",))
        while not stop.is_set():
            key = rng.randint(1, cfg.rows)
            op, sql, params = "point", wl.READ, (key,)
            if role == "write":
                pick = rng.randrange(10)
                if db.startswith("fk_") and pick in (1, 2):
                    op, sql, params = "parent_update", wl.PARENT_UPDATE, (1 + key % 1024,)
                elif pick == 0:
                    op, sql, params = "insert", wl.INSERT, None
                else:
                    op, sql = "update", wl.UPDATE
            status = "ok"
            begin = clock()
            try:
                cur.execute(sql, params)
                if role == "read":
                    if cur.fetchone() is None:
                        raise RuntimeError("Point lookup missed a seeded key")
                elif cur.rowcount != 1:
                    raise RuntimeError(f"{op} affected {cur.rowcount} rows")
            except psycopg2.Error as exc:
                if exc.pgcode != "55P03":
                    raise
                status = exc.pgcode
            end = clock()
            records.append((role, number, op, begin, end, status))
            ready.set()
            if cfg.think_ms:
                stop.wait(cfg.think_ms / 1000)
    return records


# Scalar subqueries give one record even when no lock is interesting.
SAMPLE = """
    WITH sessions AS MATERIALIZED (
        SELECT pid, application_name, wait_event_type
        FROM pg_stat_activity WHERE datname=current_database() AND application_name LIKE 'f2/%'
    ), locks AS MATERIALIZED (
        SELECT l.*, s.application_name FROM pg_locks l JOIN sessions s USING(pid)
    )
    SELECT ARRAY(SELECT DISTINCT relation::regclass::text || ':' || mode FROM locks
                 WHERE application_name='f2/ddl' AND granted AND locktype='relation'
                 AND relation IN ('items'::regclass, 'parent'::regclass)),
           COALESCE((SELECT json_agg(json_build_array(s.pid,s.application_name,l.locktype,
                    l.mode,extract(epoch FROM (clock_timestamp()-l.waitstart))*1000))
              FROM sessions s LEFT JOIN locks l ON l.pid=s.pid AND NOT l.granted
              WHERE s.wait_event_type='Lock'), '[]'::json)
"""


def sampler(sock, db, period_ms, ready, stop):
    samples = []
    with closing(connect(sock, db, "sampler")) as conn, conn.cursor() as cur:
        while not stop.is_set():
            start = clock()
            cur.execute(SAMPLE)
            modes, waits = cur.fetchone()
            end = clock()
            samples.append((start, end, modes, waits))
            ready.set()
            stop.wait(max(0, period_ms / 1000 - (end - start) / 1e9))
    return samples


def execute_migration(cur, pair, variant, batch_size):
    steps = []
    rewrite = None
    for step in wl.migration(pair, variant):
        cur.connection.notices.clear()
        begin = clock()
        detail = {}
        if step.name == "backfill":
            cur.execute("SELECT max(id) FROM items")
            high = cur.fetchone()[0]
            batches = []
            for low in range(0, high, batch_size):
                start = clock()
                cur.execute(step.sql, (low, low + batch_size))
                batches.append((start, clock(), cur.rowcount))
            detail["batches_start_end_ns_rows"] = batches
        elif step.name == "rewrite":
            # One transaction. Observe the replacement heap before releasing AX.
            cur.execute("BEGIN")
            alter_start = clock()
            cur.execute(step.sql)
            sql_end = clock()
            rewrite = storage(cur)
            probe_end = clock()
            cur.execute("COMMIT")
            detail.update(alter_start_ns=alter_start, alter_return_ns=sql_end,
                          alter_sql_ms=(sql_end-alter_start)/1e6,
                          storage_probe_ms=(probe_end-sql_end)/1e6)
        else:
            cur.execute(step.sql)
        end = clock()
        if cur.connection.notices:
            detail["pg_messages"] = [line.strip() for line in cur.connection.notices]
        steps.append(dict(name=step.name, start_ns=begin, end_ns=end, wall_ms=(end-begin)/1e6, **detail))
    return steps, rewrite


def trial(sock, db, pair, variant, cfg, seed):
    with closing(connect(sock, db, "f2/ddl")) as ddl, ddl.cursor() as cur:
        wl.setup(cur, pair, cfg.rows)
        if pair in ("snn", "at_pass_e5"):
            cur.execute("SET client_min_messages = debug1")
        stop = Event()
        count = cfg.readers + cfg.writers
        with ThreadPoolExecutor(max_workers=count + 1) as pool:
            ready = [Event() for _ in range(count + 1)]
            sampling = pool.submit(sampler, sock, db, cfg.sample_ms, ready[-1], stop)
            jobs = []
            try:
                for i in range(count):
                    role = "read" if i < cfg.readers else "write"
                    jobs.append(pool.submit(client, sock, db, role, i, cfg, seed+i, ready[i], stop))
                deadline = time.monotonic() + 30
                for event, future in zip(ready, [*jobs, sampling]):
                    while not event.wait(0.05):
                        if future.done():
                            future.result()
                        if time.monotonic() > deadline:
                            raise RuntimeError("Client/sampler readiness timeout")
                time.sleep(cfg.warmup_ms / 1000)
                before = storage(cur)
                begin = clock()
                steps, rewrite = execute_migration(cur, pair, variant, cfg.batch_size)
                end = clock()
                after = storage(cur)
                time.sleep(cfg.cooldown_ms / 1000)
            finally:
                stop.set()
        records = [r for f in jobs for r in f.result()]
        samples = sampling.result()
        final_rows = wl.verify(cur, pair)
        inserts = sum(r[2] == "insert" and r[5] == "ok" for r in records)
        if final_rows != cfg.rows + inserts:
            raise RuntimeError("Final row count disagrees with committed inserts")
    return measure(records, samples, begin, end, before, after, steps, rewrite, final_rows), records, samples


def measure(records, samples, begin, end, before, after, steps, rewrite, final_rows):
    overlap = [r for r in records if r[3] < end and r[4] > begin]
    # Require a fully enclosed sampler query to count an observation as during DDL.
    observed = [s for s in samples if begin <= s[0] <= s[1] <= end]
    modes = [item.split(":")[1] for sample in observed for item in sample[2]]
    waits = [w for s in observed for w in s[3]]
    rewritten = before["filenode"] != after["filenode"]
    replacement_bytes = 0
    if rewritten:
        replacement_bytes = rewrite["heap_main_bytes"] if rewrite is not None else None
    summary = {
        "ddl_wall_ms": (end-begin)/1e6, "max_lock_mode_observed": strongest(modes),
        "lock_samples": len(observed), "lock_wait_samples": sum(bool(s[3]) for s in observed),
        "max_lock_waiters": max((len(s[3]) for s in observed), default=0),
        "max_observed_wait_ms": max((w[4] for w in waits if w[4] is not None), default=None),
        "table_rewritten": rewritten,
        "table_size_bytes_before": before["table_size_bytes"], "table_size_bytes_after": after["table_size_bytes"],
        "replacement_heap_main_bytes": replacement_bytes,
        "final_rows": final_rows,
    }
    if rewrite:
        ax = [s for s in observed if "items:AccessExclusiveLock" in s[2]]
        summary["direct_ax_lower_ms"] = max(0, (ax[-1][0]-ax[0][1])/1e6) if ax else 0
        summary["direct_ax_upper_ms"] = steps[0]["wall_ms"]
    full = {}
    for role in ("read", "write"):
        prefix = f"f2/{role}/"
        ages = [w[4] for w in waits if w[1].startswith(prefix) and w[4] is not None]
        summary[f"{role}_max_observed_lock_wait_ms"] = max(ages, default=None)
        for target, events in ((summary, overlap), (full, records)):
            group = [r for r in events if r[0] == role]
            target.update(timings(((r[4]-r[3])/1e6 for r in group), role))
            target[f"{role}_lock_timeouts"] = sum(r[5] == "55P03" for r in group)
    return dict(metrics=summary, full_window=full, ddl_start_ns=begin, ddl_end_ns=end,
                storage_before=before, storage_after=after, replacement_heap=rewrite, phases=steps)


def write_csv(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def display(value):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def markdown_table(rows, columns):
    header = "| " + " | ".join(columns) + " |"
    rule = "| " + " | ".join("---" for _ in columns) + " |"
    return "\n".join([header, rule, *[
        "| " + " | ".join(display(row.get(k)) for k in columns) + " |" for row in rows]])


def aggregates(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["pair"], row["variant"])].append(row)
    stats = []
    for (pair, variant), group in groups.items():
        for key in dict.fromkeys(k for row in group for k in row):
            if key in ("repeat", "pair", "variant", "max_lock_mode_observed"):
                continue
            values = sorted(float(r[key]) for r in group if r.get(key) is not None)
            q1, median, q3 = (percentile(values, q) for q in (.25, .5, .75))
            stats.append(dict(pair=pair, variant=variant, metric=key, n=len(values), median=median,
                              q1=q1, q3=q3, iqr=q3-q1 if values else None))
    return stats


def save_trial(directory, result, records, samples):
    directory.mkdir()
    write_json(directory / "trial.json", result)
    row = {k: result[k] for k in ("pair", "variant", "repeat")}
    row.update(result["metrics"])
    write_csv(directory / "metrics.csv", [row])
    lines = [{"metric": k, "value": v} for k, v in row.items()]
    (directory / "metrics.md").write_text(markdown_table(lines, ("metric", "value"))+"\n", encoding="utf-8")
    with (directory / "requests.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("role", "client", "op", "start_ns", "end_ns", "status"))
        writer.writerows(records)
    with (directory / "locks.jsonl").open("w", encoding="utf-8") as stream:
        for start, end, modes, waits in samples:
            stream.write(json.dumps(dict(start_ns=start, end_ns=end, granted_ddl=modes, waiters=waits))+"\n")
    return row


def reports(out, rows):
    write_csv(out / "runs.csv", rows)
    grouped = aggregates(rows)
    write_json(out / "aggregate.json", grouped)
    write_csv(out / "aggregate.csv", grouped)
    cols = ("pair", "variant", "repeat", "ddl_wall_ms", "read_ops", "read_p99_ms", "write_ops",
            "write_p99_ms", "max_lock_mode_observed", "lock_wait_samples", "table_rewritten")
    selected = [s for s in grouped if s["metric"] in ("ddl_wall_ms","read_p99_ms","write_p99_ms")]
    report = ("# PostgreSQL migration timing\n\n## DDL-overlapping requests by trial\n\n" +
              markdown_table(rows, cols) + "\n\n## Across repeats\n\n" +
              markdown_table(selected, ("pair", "variant", "metric", "n", "median", "q1", "q3", "iqr")) +
              "\n\nAn em dash means no observation. A single repeat cannot estimate variability.\n")
    (out / "summary.md").write_text(report, encoding="utf-8")


def positive(value):
    value = int(value)
    if value < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def nonnegative(value):
    value = float(value)
    if value < 0 or not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be finite and nonnegative")
    return value


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pg-bin", type=Path, required=True)
    p.add_argument("--allow-other-16", action="store_true")
    p.add_argument("--rows", type=positive, default=1_000_000)
    p.add_argument("--repeats", type=positive, default=3)
    p.add_argument("--readers", type=positive, default=4)
    p.add_argument("--writers", type=positive, default=2)
    p.add_argument("--lock-timeout-ms", type=positive, default=30000)
    p.add_argument("--sample-ms", type=positive, default=5)
    p.add_argument("--warmup-ms", type=nonnegative, default=500)
    p.add_argument("--cooldown-ms", type=nonnegative, default=200)
    p.add_argument("--think-ms", type=nonnegative, default=0)
    p.add_argument("--batch-size", type=positive, default=5000)
    p.add_argument("--seed", type=int, default=7419)
    p.add_argument("--pairs", nargs="+", choices=wl.PAIRS, default=list(wl.PAIRS))
    p.add_argument("--data-root", type=Path, default=Path(tempfile.gettempdir()))
    p.add_argument("--output", type=Path, default=Path("timing-results"))
    cfg = p.parse_args()
    if len(set(cfg.pairs)) != len(cfg.pairs):
        p.error("each pair may be selected once")
    return cfg


def run(cfg):
    if os.geteuid() == 0:
        raise SystemExit("Run as a regular PostgreSQL-capable OS user; initdb rejects root.")
    cfg.data_root.mkdir(parents=True, exist_ok=True)
    cfg.output.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%SZ-"),
                                dir=cfg.output))
    config = {k: str(v) if isinstance(v, Path) else v for k, v in vars(cfg).items()}
    print(f"Output: {out}", flush=True)
    rows = []
    schedule = random.Random(cfg.seed)
    with cluster(cfg.pg_bin.resolve(), cfg.data_root, cfg.readers+cfg.writers, cfg.allow_other_16) as sock:
        with closing(connect(sock, "postgres", "control")) as conn, conn.cursor() as control:
            environment = snapshot(control, cfg.data_root)
            source_hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                             for path in (Path(__file__), Path(wl.__file__))}
            metadata = dict(config=config, environment=environment, source_sha256=source_hashes,
                            start_utc=datetime.now(timezone.utc).isoformat())
            write_json(out / "environment.json", metadata)
            for repeat in range(1, cfg.repeats + 1):
                pairs = list(cfg.pairs)
                schedule.shuffle(pairs)
                for pair in pairs:
                    variants = list(wl.VARIANTS[pair])
                    # Counterbalance the starting arm in successive repetitions.
                    if (repeat + wl.PAIRS.index(pair) + cfg.seed) % 2:
                        variants.reverse()
                    for variant in variants:
                        db = f"{pair}_{variant.lower()}_{repeat}"
                        control.execute(f"CREATE DATABASE {db} TEMPLATE template0")
                        try:
                            result, records, samples = trial(sock, db, pair, variant, cfg,
                                                            cfg.seed + repeat*1000 + wl.PAIRS.index(pair)*100)
                            result.update(pair=pair, variant=variant, repeat=repeat, **metadata)
                            rows.append(save_trial(out/db, result, records, samples))
                            print(f"{db}: {result['metrics']['ddl_wall_ms']:.2f} ms", flush=True)
                        finally:
                            control.execute(f"DROP DATABASE {db} WITH (FORCE)")
    reports(out, rows)
    print(f"Completed {len(rows)} trials: {out/'summary.md'}", flush=True)
    return out


if __name__ == "__main__":
    def interrupt(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupt)
    run(arguments())
