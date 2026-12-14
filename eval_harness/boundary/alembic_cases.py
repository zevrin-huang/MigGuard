"""Read the sealed Alembic pre-state and adapt it to frozen F2 replay."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PHASE2 = Path(os.environ.get("F2_PHASE2_SOURCE", HERE.parent / "F2-phase2")).resolve()


import guard
import loop
from catalog import snapshot, table_rows
from extract_and_observe import catalog_evidence, fixture_rows, keys_for, prompt_for, sql_text
from facts import prestate_scope
from prompts import COMMON, HINT, PLAIN, checked_block, qualified
from provenance import source_snapshot
from replay import dual_replay, execute, require_replay_environment, require_replay_evidence
from sandbox_fast import LogTail, PG, Sandbox as FrozenSandbox, instance
from score import compare_data

MANIFEST_SHA = "7e6c7c837efe3493418f08218090d00050df49e6307b21e200fcf62bf4971be8"
TASKS_SHA = "109b0e4c2b114048fae7debe45bb0ed71e44823045b3a720335bc5ce102eadf1"
PHASE2_SHA = "0cebbd8ec0d6ececc10e6c991d63a09b666b7f9583dd1d2ea138db861d98c6b0"
TASK_COUNT = 38
ROLE = "f2_owner"
TEMPLATE = "tmpl_alembic"
TASK_ID = re.compile(r"(?:mlflow|prefect)-[0-9a-f]{12}-[0-9]{3}")
DESCRIPTION_START = "Write PostgreSQL 16 SQL for the schema change on the supplied pre-state. "
DESCRIPTION_END = (" Preserve existing data and schema semantics. Minimize write-blocking work and "
                   "state any transaction requirements in SQL comments.")
CORRECTED_CHANGES = {
    "prefect-46bd82c6279a-003": "9444018d930d69e4e7864457d6280acf544a2fdcd3a19cda3d72400d27d23a73",
    "prefect-54c1876c68ae-004": "952285079bd2d40382c3e1e5514540b22549d268350e1b8e52d29842cf5fa021",
    "prefect-a03d00b8e275-006": "eacdd042d8ee946b5251a9622be7619d5d716dae4f0309e848cececfaf90645d",
    "prefect-cef24af2ec34-005": "0f6edd2ede5989e64b00c0c1061cecc32cce364ad2d66120006d16a62aae6f16",
}


def verified_bytes(path, expected):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError(f"sealed digest mismatch for {path.name}")
    return raw


def target_script(sql, transaction_mode):
    if transaction_mode == "autocommit":
        return sql
    if transaction_mode == "transaction":
        return "BEGIN;\n" + sql_text(sql) + "COMMIT;"
    raise ValueError("unknown Alembic transaction mode")


@dataclass(frozen=True)
class Case:
    op_id: str
    repository: str
    revision: str
    layer: str
    table: str
    change: str
    pre_sql: str
    native_sql: str
    transaction_mode: str
    native_blocking: bool
    before_catalog: list
    before_rows: dict
    prompt_default: str = ""
    prompt_zero_dt_prompt: str = ""

    @property
    def d_sql(self):
        return target_script(self.native_sql, self.transaction_mode)

    def with_schema(self, ddl):
        checked_block(ddl)
        goal = ("Task: write PostgreSQL 16 SQL that makes the database schema change defined by "
                "the Alembic migration operation below. The current schema of the affected "
                "tables is shown first.")
        schema = f"Current schema (pg_dump --schema-only excerpt):\n```sql\n{ddl}\n```"
        detail = (f"Alembic migration operation ({self.repository}, {self.revision}):\n"
                  f"{checked_block(self.change)}")
        body = f"{COMMON}\n\n{goal}\n\n{schema}\n\n{detail}"
        return replace(self, prompt_default=PLAIN + body, prompt_zero_dt_prompt=HINT + body)


def load_corpus(directory):
    directory = Path(directory)
    manifest = json.loads(verified_bytes(directory / "manifest.json", MANIFEST_SHA))
    if manifest["tasks.jsonl"] != TASKS_SHA:
        raise ValueError("unregistered task list")
    rows = verified_bytes(directory / "tasks.jsonl", TASKS_SHA).splitlines()
    cases = {}
    for line in rows:
        task = json.loads(line)
        op = task["id"]
        if not TASK_ID.fullmatch(op) or op in cases:
            raise ValueError("invalid or duplicate Alembic operation")
        key = f"snapshots/{op}.json"
        sealed = json.loads(verified_bytes(directory / key, manifest[key]))
        if sealed["id"] != op or sha256(task["d_sql"].encode()).hexdigest() != task["d_sql_sha256"]:
            raise ValueError(f"sealed task binding mismatch for {op}")
        if task["transaction_mode"] != ("autocommit" if task["concurrent_index"] else "transaction"):
            raise ValueError(f"sealed transaction mode mismatch for {op}")
        stock, observed = sealed["stock"], sealed["observe"]
        before = stock["before"]["logical_catalog"]
        fixture = stock["before_rows"]
        if (before != observed["before"]["logical_catalog"] or fixture != observed["before_rows"]
                or {name: len(rows) for name, rows in fixture.items()} != task["seeded_table_rows"]
                or len(fixture[task["table"]]) != 8):
            raise ValueError(f"sealed pre-state mismatch for {op}")
        description = task["prompt"]
        if not description.startswith(DESCRIPTION_START) or not description.endswith(DESCRIPTION_END):
            raise ValueError(f"unrecognized task description for {op}")
        layer = "type" if task["layer"] in {"tn", "tr"} else task["layer"]
        rendered = prompt_for({"layer": layer, "table": task["table"].split(".")}, task["d_sql"])
        change = rendered[len(DESCRIPTION_START):-len(DESCRIPTION_END)]
        same = rendered.encode() == description.encode()
        if op in CORRECTED_CHANGES:
            if same or sha256(change.encode()).hexdigest() != CORRECTED_CHANGES[op]:
                raise ValueError(f"registered description correction differs for {op}")
        elif not same:
            raise ValueError(f"unexpected change to sealed description for {op}")
        checked_block(change)
        cases[op] = Case(op, task["repo"], task["revision"], task["layer"], task["table"], change,
                         task["pre_sql"], task["d_sql"], task["transaction_mode"],
                         task["native_writer_blocking_work"], before, fixture)
    if len(cases) != TASK_COUNT or set(manifest) != {
        "tasks.jsonl", "summary.json", *(f"snapshots/{op}.json" for op in cases)
    }:
        raise ValueError("sealed Alembic inventory must contain exactly 38 tasks")
    return cases


def frozen_source():
    actual = source_snapshot(PHASE2)[0]
    if actual != PHASE2_SHA:
        raise ValueError("frozen Phase 2 source inventory mismatch")
    return actual


def output_path(path, corpus):
    resolved = path.resolve()
    if (resolved == HERE or not resolved.is_relative_to(HERE)
            or resolved.is_relative_to(corpus.resolve())):
        raise ValueError("output must be inside the Alembic kit and outside the sealed corpus")
    return resolved


@contextmanager
def registered(cases):
    """Bind only verified Alembic IDs to the frozen in-process registration guard."""
    token = guard._active_ids.set(tuple(cases))
    try:
        yield
    finally:
        guard._active_ids.reset(token)


@contextmanager
def clusters():
    if (sys.platform != "linux" or os.sched_getaffinity(0) != {20, 21, 22, 23}
            or os.getpriority(os.PRIO_PROCESS, 0) != 19):
        raise RuntimeError("run on the lab CPU host with nice -n 19 taskset -c 20-23")

    def stop(signum, frame):
        raise KeyboardInterrupt("Alembic sandbox interrupted")

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    old_lint_root = loop.ROOT
    try:
        with TemporaryDirectory(prefix="pg-", dir=HERE) as folder, ExitStack() as stack:
            root = Path(folder)
            loop.ROOT = root
            pair = tuple(stack.enter_context(instance(root, observed)) for observed in (False, True))
            for cluster in pair:
                cluster.configure_roles([ROLE])
            yield pair
    finally:
        loop.ROOT = old_lint_root
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def budget():
    if shutil.disk_usage(HERE).free < 512 * 1024**2:
        raise OSError("insufficient Alembic sandbox disk space")


def run_pg(cluster, database, tool, args, *, role, input_bytes=None):
    env = {"LC_ALL": "C", "PGHOST": str(cluster.socket), "PGPORT": str(cluster.port),
           "PGDATABASE": database, "PGUSER": role, "PGCLIENTENCODING": "UTF8"}
    return subprocess.run([PG / "stock/bin" / tool, *args], input=input_bytes, env=env,
                          check=True, capture_output=True, timeout=90).stdout.decode("utf-8")


def schema_excerpt(cluster, database, tables, snap):
    args = ["--schema-only", "--no-owner", "--no-privileges", "--no-comments"]
    for table in tables:
        args.extend(("--table", qualified(table)))
    dump = run_pg(cluster, database, "pg_dump", args, role=cluster.admin)
    lines = [line for line in dump.splitlines() if not line.startswith((
        "--", "\\restrict ", "\\unrestrict ", "SET ", "SELECT pg_catalog.set_config("
    ))]
    used_types = {typ[:2] for oid, table in snap.tables.items() if table in tables
                  for _, typ in snap.columns[oid].values()}
    enums = []
    for obj in sorted(snap.catalog, key=lambda obj: obj.identity if obj.family == "type" else ()):
        if obj.family == "type" and obj.identity[:2] in used_types and obj.identity[2] == "e":
            labels = ", ".join("'" + label.replace("'", "''") + "'" for label in obj.definition[6])
            enums.append(f"CREATE TYPE {qualified(obj.identity[:2])} AS ENUM ({labels});")
    return "\n\n".join([*enums, re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()])


@dataclass
class Sandbox:
    pair: tuple
    keys: dict
    scope: tuple
    pre_data: dict

    def run(self, extraction, *, stock=False):
        cluster = self.pair[0] if stock else replace(self.pair[1], log=LogTail(self.pair[1].log))
        run = execute(cluster, TEMPLATE, ROLE, extraction, self.keys, budget, scope_tables=self.scope)
        require_replay_environment(run)
        if not stock:
            require_replay_evidence(run, native_required=True)
        return run

    def crosscheck(self, extraction):
        stock, observed = self.pair
        return dual_replay((stock, replace(observed, log=LogTail(observed.log))), TEMPLATE,
                           ROLE, extraction, self.keys, budget, self.scope)[1]

    nonbinary = FrozenSandbox.nonbinary


def check_catalog(conn, snap, expected, admin):
    actual = catalog_evidence(snap)["logical_catalog"]
    # Trusted extension routines run under the bootstrap role at installation.
    # The extraction cluster called that role f2_owner. The repair role is unprivileged.
    trusted = {tuple(row) for row in conn.execute("""
        SELECT n.nspname, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid), p.prokind
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        JOIN pg_catalog.pg_depend d ON d.classid='pg_catalog.pg_proc'::pg_catalog.regclass
             AND d.objid=p.oid AND d.deptype='e'
        JOIN pg_catalog.pg_extension e ON e.oid=d.refobjid
        WHERE e.extname IN ('pg_trgm','btree_gin')
    """)}
    trusted_types = {tuple(row) for row in conn.execute("""
        SELECT n.nspname, t.typname, t.typtype
        FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid=t.typnamespace
        JOIN pg_catalog.pg_depend d ON d.classid='pg_catalog.pg_type'::pg_catalog.regclass
             AND d.objid=t.oid AND d.deptype='e'
        JOIN pg_catalog.pg_extension e ON e.oid=d.refobjid
        WHERE e.extname IN ('pg_trgm','btree_gin')
    """)}
    for obj in actual:
        if obj["family"] == "routine" and tuple(obj["identity"]) in trusted:
            if obj["definition"][1] == admin:
                obj["definition"][1] = ROLE
        if obj["family"] == "type" and tuple(obj["identity"]) in trusted_types:
            if obj["definition"][0] == admin:
                obj["definition"][0] = ROLE
    actual.sort(key=lambda obj: json.dumps(obj, sort_keys=True))
    if actual != expected:
        raise ValueError("restored catalog differs from sealed pre-state")


@contextmanager
def template(pair, case, *, prompts=False):
    guard.require_registered(case.op_id)
    states = []
    ddl = None
    try:
        for cluster in pair:
            def initialise(conn):
                # The sealed history has explicit transactions, concurrent index
                # statements and the original inserts. Feed it through psql once.
                run_pg(cluster, TEMPLATE, "psql", ["-X", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                       role=ROLE, input_bytes=case.pre_sql.encode())
                tables = tuple(tuple(name.split(".")) for name in sorted(case.before_rows))
                # Match the extraction session's deparser for the seal check.
                # Frozen candidate execution retains its own ISO interval session.
                with conn.transaction():
                    conn.execute("SET LOCAL IntervalStyle TO postgres")
                    check_catalog(conn, snapshot(conn), case.before_catalog, cluster.admin)
                    rows = {key: [list(row) for row in values]
                            for key, values in fixture_rows(conn, tables).items()}
                if rows != case.before_rows:
                    raise ValueError(f"restored fixtures differ for {case.op_id}")
                snap = snapshot(conn)
                keys = {}
                for table in tables:
                    primary = [tuple(cols) for kind, cols, *_ in keys_for(conn, table) if kind == "p"]
                    if len(primary) != 1:
                        raise ValueError(f"unstable sealed fixture key for {case.op_id}")
                    keys[table] = primary[0]
                scope = prestate_scope(case.native_sql, snap)
                states.append((keys, scope.case_tables, *table_rows(conn, snap, keys)))
                if prompts and not cluster.observed:
                    nonlocal ddl
                    ddl = schema_excerpt(cluster, TEMPLATE, tables, snap)

            cluster.create_template(TEMPLATE, ROLE, initialise, budget)
        keys, scope, data, other = states[0]
        if any((keys, scope) != state[:2] or compare_data(data, state[2], other, state[3])[0] != "equal"
               for state in states[1:]):
            raise ValueError("stock and F2OBS templates differ")
        yield case.with_schema(ddl) if prompts else case, Sandbox(pair, keys, scope, data)
    finally:
        for cluster in pair:
            with cluster.connect("postgres", cluster.admin) as conn:
                conn.execute(f"DROP DATABASE IF EXISTS {TEMPLATE} WITH (FORCE)")
