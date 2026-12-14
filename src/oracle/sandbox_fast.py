import sys; sys.dont_write_bytecode = True

import errno
import io
import os
import shutil
import signal
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from shlex import quote

from faults import ClusterFailure
from guard import ROOT, RESOURCES, require_registered, server_boundary
from catalog import snapshot, table_rows
from facts import prestate_scope
from replay import Cluster, dual_replay, execute, require_replay_environment, require_replay_evidence
from seed_data import load_seeds, seed_plan

PG = RESOURCES / "persistent/tools/pg"
ROLE = "f2_worker"


def budget():
    if shutil.disk_usage(ROOT).free < 512 * 1024**2:
        raise OSError(errno.ENOSPC, "insufficient isolated sandbox disk space")


class LogTail:
    def __init__(self, path):
        self.path = path
        self.offset = path.stat().st_size

    def open(self, *, encoding):
        stream = self.path.open("rb")
        stream.seek(self.offset)
        return io.TextIOWrapper(stream, encoding=encoding)


@contextmanager
def instance(base, observed):
    folder = base / ("o" if observed else "s")
    folder.mkdir(mode=0o700)
    data, sock, log = folder / "data", folder / "sock", folder / "postgres.log"
    sock.mkdir(mode=0o700)
    stock = PG / "stock/bin"
    exe = PG / ("observe" if observed else "stock") / "bin/postgres"
    env = {"LC_ALL": "C", "PATH": "/usr/bin:/bin", "HOME": str(folder), "TMPDIR": str(folder)}
    def call(*args, timeout=90, check=True):
        return subprocess.run(args, env=env, check=check, capture_output=True, timeout=timeout)
    if call(exe, "--version").stdout.split()[-1] != b"16.15":
        raise RuntimeError("PostgreSQL binary version mismatch")
    call(stock / "initdb", "-D", data, "--locale=C", "--encoding=UTF8", "--auth=trust", "-U", "f2_native_admin")
    options = (f"-c listen_addresses='' -k {quote(str(sock))} -p 21639 "
               "-c autovacuum=off -c fsync=off -c full_page_writes=off -c synchronous_commit=off "
               "-c shared_buffers=96MB -c lc_messages=C -c TimeZone=UTC -c log_line_prefix='%a|%p|' "
               "-c logging_collector=off -c log_min_error_statement=panic -c max_parallel_workers=0")
    try:
        call(stock / "pg_ctl", "-D", data, "-p", exe, "-o", options, "-l", log, "-w", "start")
        cluster = Cluster(sock, 21639, "f2_native_admin", log, observed)
        cluster.configure_roles([ROLE])
        yield cluster
    finally:
        if (data / "postmaster.pid").exists():
            call(stock / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop", check=False)


@contextmanager
def clusters(*, stock_only=False):
    server_boundary()
    budget()
    def stop(signum, frame):
        raise KeyboardInterrupt("sandbox interrupted")
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        with tempfile.TemporaryDirectory(prefix="pg-", dir=ROOT) as tmp, ExitStack() as stack:
            engines = (False,) if stock_only else (False, True)
            try:
                pair = tuple(stack.enter_context(instance(Path(tmp), flag)) for flag in engines)
            except Exception:
                raise ClusterFailure("PostgreSQL cluster startup failed") from None
            yield pair
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@dataclass
class Sandbox:
    pair: tuple
    name: str
    keys: dict
    scope: tuple
    pre_data: dict

    def run(self, extraction, *, stock=False):
        cluster = self.pair[0 if stock else 1]
        if not stock:
            cluster = replace(cluster, log=LogTail(cluster.log))
        run = execute(cluster, self.name, ROLE, extraction, self.keys, budget, scope_tables=self.scope)
        require_replay_environment(run)
        if not stock:
            require_replay_evidence(run, native_required=True)
        return run

    def crosscheck(self, extraction):
        _, observed = dual_replay(self.pair, self.name, ROLE, extraction, self.keys, budget, self.scope)
        return observed

    def nonbinary(self, old, new):
        """Use pg_type/pg_cast on identical system catalogs. Unknown casts grant no allowance."""
        if old[:2] == new[:2]:
            return new[2] >= 0 and (old[2] < 0 or new[2] < old[2])
        with self.pair[0].connect("postgres", self.pair[0].admin) as conn:
            result = conn.execute("""
                SELECT c.castmethod <> 'b' FROM pg_catalog.pg_cast c
                WHERE c.castsource=pg_catalog.to_regtype(%s) AND c.casttarget=pg_catalog.to_regtype(%s)
            """, (".".join(old[:2]), ".".join(new[:2]))).fetchone()
            return bool(result and result[0])


@contextmanager
def template(pair, case):
    require_registered(case.op_id)
    name = "tmpl_case"
    states = []
    try:
        for cluster in pair:
            def initialise(conn):
                with conn.transaction():
                    for sql in case.pre_sql:
                        conn.execute(sql)
                    snap = snapshot(conn)
                    from pg_frame import prestate_fingerprint
                    if case.pre_fingerprint and prestate_fingerprint(snap) != case.pre_fingerprint:
                        raise ValueError("restored Day-1 pre-state fingerprint mismatch")
                    scope = prestate_scope(case.d_sql, snap)
                    plan, keys = seed_plan(conn, set(scope.targets), case.op_id, case.template_spec,
                                           set(scope.non_null), set(scope.backfill), scope.new_foreign,
                                           seed_parents=scope.foreign_only, new_unique=scope.new_unique,
                                           inline_constants=scope.inline_constants)
                    if (case.stable_keys and dict(case.stable_keys) != keys
                            or case.scope_tables and case.scope_tables != tuple(scope.case_tables)):
                        raise ValueError("derived seed scope or stable keys differ from the registered pre-state")
                    load_seeds(conn, plan)
                    states.append((keys, scope.case_tables, table_rows(conn, snap, keys)[0]))
            cluster.create_template(name, ROLE, initialise, budget)
        if any(state != states[0] for state in states[1:]):
            raise RuntimeError("stock/observed seeded templates disagree")
        yield Sandbox(pair, name, *states[0])
    finally:
        for cluster in pair:
            with cluster.connect("postgres", cluster.admin) as admin:
                admin.execute("DROP DATABASE IF EXISTS tmpl_case WITH (FORCE)")
