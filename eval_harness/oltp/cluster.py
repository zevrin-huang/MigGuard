"""Stock PostgreSQL lifecycle, independent of the system cluster."""

from contextlib import closing, contextmanager
from pathlib import Path
import os
from shlex import quote
import shutil
import subprocess
from tempfile import TemporaryDirectory


CPUS = frozenset(range(20, 28))
VERSION = "16.15"
PORT = 5432
ADMIN = "p14_admin"


def postgres_process_count():
    result = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "postgres"],
                            capture_output=True, text=True, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError("user PostgreSQL process census failed")
    return len(result.stdout.splitlines())


def process_environment():
    if os.getuid() == 0:
        raise ValueError("PostgreSQL benchmark requires a non-root account")
    if (os.sched_getaffinity(0) != CPUS or os.getpriority(os.PRIO_PROCESS, 0) != 19
            or os.environ.get("CUDA_VISIBLE_DEVICES") != ""
            or os.environ.get("PYTHONDONTWRITEBYTECODE") != "1"):
        raise ValueError("run under the prescribed CPU affinity, nice level, and environment")
    return {"cpu_affinity": sorted(CPUS), "nice": 19, "gpu_visible": False}


def pg_command(bindir, executable, *args, check=True, timeout=100):
    return subprocess.run([str(bindir / executable), *map(str, args)],
                          check=check, capture_output=True, text=True, timeout=timeout)


def binary_versions(bindir):
    versions = {name: pg_command(bindir, name, "--version").stdout.split()[-1]
                for name in ("postgres", "initdb")}
    if set(versions.values()) != {VERSION}:
        raise ValueError("stock PostgreSQL 16.15 postgres and initdb required")
    return versions


class Cluster:
    def __init__(self, sock):
        self.sock = sock

    def connect(self, database, role):
        import psycopg2

        conn = psycopg2.connect(host=self.sock, port=PORT, user=ADMIN, dbname=database,
                               application_name=role, connect_timeout=5, options="")
        conn.autocommit = True
        return conn

    @contextmanager
    def database(self, name, template="template0"):
        from psycopg2.sql import Identifier, SQL

        with closing(self.connect("postgres", "p14_admin")) as conn, conn.cursor() as cur:
            cur.execute(SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY FILE_COPY").format(
                Identifier(name), Identifier(template)))
        try:
            yield name
        finally:
            with closing(self.connect("postgres", "p14_admin")) as conn, conn.cursor() as cur:
                cur.execute(SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(name)))

    def settings(self):
        names = ("server_version_num", "listen_addresses", "fsync", "synchronous_commit",
                 "autovacuum", "full_page_writes", "shared_buffers", "max_wal_size",
                 "max_parallel_workers", "max_parallel_maintenance_workers")
        with closing(self.connect("postgres", "p14_admin")) as conn, conn.cursor() as cur:
            cur.execute("SELECT name, setting, unit FROM pg_settings WHERE name = ANY(%s)",
                        (list(names),))
            settings = {name: [value, unit] for name, value, unit in cur}
        expected = {"server_version_num": "160015", "listen_addresses": "", "fsync": "on",
                    "synchronous_commit": "on", "autovacuum": "off"}
        if any(settings[key][0] != value for key, value in expected.items()):
            raise ValueError("live PostgreSQL settings differ from the prespecified configuration")
        return settings


@contextmanager
def private_cluster(bindir, scratch):
    binary_versions(bindir)
    data = scratch / "pg"
    if data.exists():
        raise FileExistsError("PG directory already exists")
    if postgres_process_count():
        raise RuntimeError("pre-run user PostgreSQL process count must be zero")
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="p14-sock-", dir="/tmp") as sock:
        if len(os.fsencode(sock)) >= 50 or Path(sock).stat().st_mode & 0o777 != 0o700:
            raise RuntimeError("Unix socket directory is overlong or has unsafe permissions")
        started = False
        try:
            pg_command(bindir, "initdb", "-D", data, "--locale=C", "--encoding=UTF8",
                       "--auth=trust", "-U", ADMIN)
            options = (
                f"-k {quote(sock)} -p {PORT} -c listen_addresses='' -c fsync=on "
                "-c synchronous_commit=on -c full_page_writes=on -c autovacuum=off "
                "-c log_min_error_statement=panic"
            )
            pg_command(bindir, "pg_ctl", "-D", data, "-w", "-o", options,
                       "-l", data / "server.log", "start")
            started = True
            yield Cluster(sock)
        finally:
            if started or (data / "postmaster.pid").exists():
                stop = pg_command(bindir, "pg_ctl", "-D", data, "-w", "-m", "fast", "stop",
                                  check=False)
                if stop.returncode:
                    pg_command(bindir, "pg_ctl", "-D", data, "-w", "-m", "immediate", "stop")
            if data.is_dir():
                shutil.rmtree(data)
