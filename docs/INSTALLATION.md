# Set up MigGuard

[Home](../README.md) · [Offline checks](REPRODUCIBILITY.md) · [SQL inputs](BENCHMARKS.md) · [Troubleshooting](TROUBLESHOOTING.md)

Run commands from the repository root unless a step says otherwise. Use the same Python interpreter for installation and execution.

## Choose an environment

| Task | Platform | Packages or tools |
| --- | --- | --- |
| Inspect SQL and dry-run a replay | Windows or Linux, Python 3.10+ | Standard library |
| Verify frozen results and release archives | Windows or Linux, Python 3.10+ | PyYAML 6+ |
| Rebuild the paper figures | Python 3.10+ with Arial installed | [Figure dependencies](../figures/requirements.txt) |
| Apply deterministic rules | Windows or Linux | pglast 6.17 |
| Run MigOracle | Non-root Linux account | PostgreSQL 16.15, pglast 6.17 and psycopg 3.2+ |
| Run the timing experiment | Non-root Linux account, Python 3.12 | Stock PostgreSQL 16.15, procps, util-linux and [OLTP dependencies](../eval_harness/oltp_standalone/requirements_oltp.txt) |

Create an environment next to the checkout. The verifier compiles the Python files under the repository, so keep installed packages outside that tree.

```sh
python -m venv ../migguard-env
```

Activate with `source ../migguard-env/bin/activate` in Bash or `..\migguard-env\Scripts\Activate.ps1` in PowerShell. Install just PyYAML for the [quick start](../README.md#quick-start), or install all offline and figure dependencies together.

```sh
python -m pip install -r requirements.txt
```

For a disconnected host, prepare a compatible wheel directory with all dependencies first, then run `python -m pip install --no-index --find-links ../wheels -r requirements.txt`. Arial is a system font and must be installed separately for plotting.

## Preview a migration

The [standalone CLI](../eval_harness/run_standalone_verify.py) accepts **all 358 operation IDs**, including the 260 held-out Django cases, or three UTF-8 SQL files. It checks the released SQL triples and their verification hashes. The live runner scopes registration to the selected input for the duration of the replay. It needs neither the original 60-ID development registration nor a specific working directory, CPU affinity or scheduling priority.

Use Python 3.10+ on Windows or Linux. A dry run checks input loading and prints the SQL digests, binary locations and command to run. It requires no database or third-party packages and does not parse or execute SQL.

```sh
python -B eval_harness/run_standalone_verify.py --dry-run --op-id healthchecks:api:0075_auto_20200805_1004:1
python -B eval_harness/run_standalone_verify.py --dry-run --op-id mlflow-0584bdc529eb-024 --observer migobs-lite
```

The Alembic example prints `alembic / mlflow-0584bdc529eb-024 / oracle` followed by three SQL hashes. The native SQL has 157 bytes and the reference has 248 bytes.

## Try a deterministic rewrite

**AST-Rules** rewrites native SQL (`D`) without a database or model calls. Its JSON reports the rule, SQL and status. An abstention returns the original SQL. A rewrite alone provides no verdict.

```sh
python -B -m pip install pglast==6.17
python -B eval_harness/run_standalone_verify.py --mode ast-rules --op-id mlflow-0584bdc529eb-024
```

For the MLflow migration, look for `"status": "rewritten"` and `"rule": "staged_foreign_key"`. The output adds a foreign key with `NOT VALID` and then validates the constraint in a separate statement. To test this rewrite on PostgreSQL, use the second live example below.

## Build PostgreSQL on Linux

Use a disposable Linux host with a non-root account, a C compiler, GNU Make, curl, tar, bzip2, patch and sha256sum. The [build script](../migobs/build_pg16.sh) checks the PostgreSQL 16.15 source digest. For an existing source tarball, set `PG_TARBALL` to its absolute path.

**Use a new temporary directory for every build.** The script replaces `postgresql-16.15/`, `build/`, `stock/` and `observe/` under its working directory. Run these commands from the repository root in one Bash session. The subshell keeps the build separate from your checkout.

```bash
root="$PWD"
build=$(mktemp -d -t migguard.XXXXXXXX)
(cd "$build" && bash "$root/migobs/build_pg16.sh")
python -B -m pip install 'pglast==6.17' 'psycopg[binary]>=3.2'
```

The build produces a stock installation with `pg_trgm` and `btree_gin` and a separate instrumented server. Keep the value of `$build` for the next commands. If you only need [OLTP timing](EXPERIMENTS.md#replay-the-oltp-design), the runner uses `$build/stock/bin`.

## Run MigOracle

**MigOracle** compares the candidate with the native target on separate clones. By default the candidate is the released reference (`R_star.sql`) or your `--candidate-sql` file. Add `--rewrite` to verify AST-Rules output instead. Django uses the recorded seed variant, stable keys and table scope. Alembic restores the included rows and applies the recorded native transaction mode.

```bash
python -B eval_harness/run_standalone_verify.py --mode oracle --pg-root "$build" \
  --op-id healthchecks:api:0075_auto_20200805_1004:1 --observer migobs
python -B eval_harness/run_standalone_verify.py --mode oracle --pg-root "$build" \
  --op-id mlflow-0584bdc529eb-024 --observer migobs-lite --rewrite
```

The first command tests a released Django reference using MigObs. The second tests the MLflow rewrite on stock PostgreSQL with MigObs-Lite. Print the complete build and replay example at any time with `python -B eval_harness/export_runnable_inputs.py --live-commands`.

## Verify your own migration

Use three UTF-8 files with plain SQL. Include all setup statements, seed data and primary keys for populated tables in `setup.sql`. Close every setup transaction. The runner expects the original migration in `native.sql` and the proposed replacement in `candidate.sql`. Both must follow the [replay protocol](../src/oracle/protocol.py). Omit psql meta-commands. Review all SQL first and run only trusted setup code on an isolated host.

```bash
python -B eval_harness/run_standalone_verify.py --dry-run --pre-sql setup.sql --native-sql native.sql --candidate-sql candidate.sql
python -B eval_harness/run_standalone_verify.py --mode oracle --pg-root "$build" \
  --pre-sql setup.sql --native-sql native.sql --candidate-sql candidate.sql
```

## Read the verdict

The final JSON record contains the verdict, raw event counts and allowed event counts. A successful dry run or rewrite only confirms that the corresponding step completed.

| Class | Meaning on this fixture | Oracle exit code |
| --- | --- | --- |
| C1 | Execution failed | 1 |
| C2 | The schema or seeded data differs from the target | 1 |
| C3 | The state matches, but observed events exceed the allowance | 1 |
| C4 | The state matches and events stay within the allowance | 0 |

Exit code 2 identifies an input, dependency or replay error. A serial C4 verdict leaves [concurrent effects](EXPERIMENTS.md#concurrent-writes) open.

## Observer details

`--pg-root` defaults to `pg16`. MigObs uses `stock/bin/` and `observe/bin/postgres`. MigObs-Lite uses only `stock/bin/` with transaction wrapping and DEBUG1 messages for the native target, type probes and candidate. Both start disposable servers on private Unix sockets (port 21639) and clean up the clusters on exit.

**Observer logs.** The [MigObs patch](../migobs/observe.patch) emits space-delimited records through `ereport(LOG, ...)`. After the PostgreSQL log prefix, the payload is `F2OBS record_no statement_no action_no subtransaction_id nesting_level kind [arguments...]`. The final fields depend on the event kind. The harness selects replay backends by the `f2-replay-` prefix of `application_name`, a `USERSET` parameter that clients can change. For production use, replace this filter with a privileged `PGC_SUSET` setting or a backend-immutable flag.
