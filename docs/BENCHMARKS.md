# Benchmarks and SQL exports

[Home](../README.md) · [Installation](INSTALLATION.md) · [Archives](REPRODUCIBILITY.md#verify-the-release-archives) · [Paper map](PAPER_MAPPING.md)

The repository contains **358 migration operations**. An operation can have several candidate scripts, and a given script can run at multiple table sizes. Use the following counts to choose the right input for a paper result.

| Unit | Coverage | Entry point |
| --- | --- | --- |
| ORM operation | 60 Django development, 260 Django held out, 38 Alembic transfer | [Django](../benchmarks/django_320_corpus.json.gz) and [Alembic](../benchmarks/alembic_38_corpus.json) |
| Checker input | 776 canonical and 629 stress scripts | [Figure 4 checker inputs](#figure-4-checker-inputs) |
| Observer boundary probe | 450 scripts testing cases such as savepoints and compound DDL | [Boundary dataset](../benchmarks/boundary_450_dataset.jsonl) |
| Scale test | 203 attempted scripts, 202 with stored SQL hashes, 175 completed | [Scale and control exports](#scale-and-control-exports) |
| OLTP pair | 104 selected, 103 timed, three repeats per candidate | [Design](../benchmarks/green_oltp_design.json) and [replay](EXPERIMENTS.md#replay-the-oltp-design) |

## Export SQL without PostgreSQL

Run the [exporter](../eval_harness/export_runnable_inputs.py) from the artifact root with Python 3.10+ and a new or empty directory per export. The default summary checks counts, SQL hashes and operation links.

```sh
python -B eval_harness/export_runnable_inputs.py --summary
python -B eval_harness/export_runnable_inputs.py --list-ids ops
python -B eval_harness/export_runnable_inputs.py --export-op healthchecks:api:0115_flip_api_flip_owner_created:1 --out demo/django
python -B eval_harness/export_runnable_inputs.py --export-op mlflow-0584bdc529eb-024 --out demo/alembic
python -B eval_harness/export_runnable_inputs.py --export-boundary S1_001::pretalx:mail:0007_auto_20190327_2241:1::S1a_warn_fk_c3 --out demo/probe
python -B eval_harness/export_runnable_inputs.py --export-oltp-pair A002 --out demo/pair
python -B eval_harness/export_runnable_inputs.py --list-ids scale
python -B eval_harness/export_runnable_inputs.py --export-scale 05138077eba5 --out demo/scale
```

Use `--list-ids boundary` or `--list-ids oltp` for the other IDs. Add `--trajectories ../assets/migguard_v1_trajectories_9980.tar.gz` to a summary to check the [downloaded archive](REPRODUCIBILITY.md#verify-the-release-archives), or to an operation, boundary or OLTP export to include matching records in `trajectories.jsonl`. Development operations have no scored trajectories.

## Read the exported files

| File | Meaning |
| --- | --- |
| `S_pre.sql` | Setup for the shared starting state |
| `D.sql` | Native migration emitted by the ORM |
| `R_star.sql` | Reference migration used for evaluation |
| `metadata.json` | Operation identity, fixture information and execution settings |
| `boundary.sql` | Candidate for a boundary probe |
| `comparison.sql` and `migguard_repair.sql` | Paired candidates for a timing experiment |

Each export preserves UTF-8 SQL. Django setup defines the schema, with seed variant, keys and table scope in the metadata. Alembic setup includes historical data and the metadata records the native transaction mode. For paired timing, the [standalone runner](EXPERIMENTS.md#replay-the-oltp-design) builds fixtures and starts concurrent clients.

Treat generated SQL as untrusted. Inspect the files first and run each alternative on a **fresh copy** of the same pre-state in an isolated, disposable database. For a single operation, start with the [dry run](INSTALLATION.md#preview-a-migration).

## Corpus construction

- [Django census](../benchmarks/django_extraction_census.json) records 2,682 forward operations. Of 2,004 with schema statements, 785 had witnesses, including 432 with constant-default witnesses only and 353 with at least one other witness.
- [Formal frame](../benchmarks/django_frame_verification.json) gives the six gate outcomes per candidate. F0 passed 597/785 and F1 passed 216/220, yielding **813/1,005** eligible. All 320 sampled IDs passed.
- [Django SQL](../benchmarks/django_320_corpus.json.gz) is a gzip-compressed JSON array. [Alembic SQL](../benchmarks/alembic_38_corpus.json) stores its array under `operations`. Each record includes the operation ID, source migration, split, layer, pre-state SQL (S_pre), native SQL (D), reference SQL (R*) and a verification hash. The [Alembic reference map](../benchmarks/alembic_38_rstar.json) provides a second lookup. See [source provenance](../src/PROVENANCE.md) for reconstruction and hashing.

## Scale and control exports

Use a unique SHA-256 prefix to write exactly `S_pre.sql` and `candidate.sql`. The [scale bundle](../benchmarks/scale_replay_scripts.json) preserves the 202 script arms with a SQL digest in the [scale results](../results/r2_c_scale_oltp.json). Of 203 attempts, one failed before a script was recorded and 27 more were incomplete. The 175 complete arms represent 153 distinct SQL texts because some native and reference arms coincide. The exporter checks the SQL bytes and recorded events at 0, 8 and 1,000,000 rows. All five E2-positive scripts at both nonempty sizes are available by prefix.

`05138077eba5`, `7872a11e7563`, `53cfa774baba`, `464264c5ae45`, `a4e1833be43b`

The same command exports both sides of four convoy pairs, one deadlock pair and three [write-loss comparisons](../results/r2_e_production_hazards.json). These historical inputs are separate from the 9,980 trajectories. Exporting SQL does not recreate the row populations or concurrency schedules.

## Figure 4 checker inputs

Download the [Figure 4 manifest](REPRODUCIBILITY.md#verify-the-release-archives) to `../assets/`. The [receipt](../results/checkers_1405_manifest_sha256.json) records the two members, `checkers_1405_manifest.jsonl` and `checker_options.json`.

The **776 canonical** scripts comprise 60 calibration cases and 716 native/reference scripts across 358 operations. The **629 stress** scripts include 86 of the 92 C2 semantic failures. The remaining six C2 cases are canonical. Six other scripts are C1.

**Reading recall.** The stress cohort has 629 scripts. Its comparison of C3 and C4 outside the Type Rewrite group contains 224 C3 positives and 296 C4 negatives. MigOracle detected 223/224 hazards (99.6%) and the strongest external checker, pgfence, detected 187/224 (83.5%). Figure 4 counts an alert or a tool error as a flag. Check `stress_llm_629` and `c3_vs_c4_excl_tr` in the [matrix](../results/r2_b_results.json).

**Reading semantic failures.** Across both cohorts, the silent C2 fraction counts C2 cases with neither a flag nor a tool error, divided by 92. The selected external profiles silently passed 40.2%–60.9% of these cases. The verifier reconstructs both cohorts and compares the checker summaries with the frozen matrices, including the original 257-case measure subset and the full 1,405-case rerun.

### Inspect two individual scripts

Use Bash for these examples. The first export selects a calibration case and the second selects a stress case with a semantic discrepancy.

```sh
archive=../assets/migguard_v1_checkers_1405_manifest.tar.gz
python -B verify_reproducibility.py --checkers-manifest "$archive"
python -B eval_harness/export_runnable_inputs.py --summary --checkers-manifest "$archive"
python -B eval_harness/export_runnable_inputs.py --checkers-manifest "$archive" \
  --export-checker-item 'a:pretix:pretixbase:0257_item_default_price_not_null:1' --out calibration
python -B eval_harness/export_runnable_inputs.py --checkers-manifest "$archive" \
  --export-checker-item 'cand_0013::al_gpt_catalog_squawk_mlflow-f5a4f2784254-003_t2' --out stress-c2
```

Each export writes a complete seeded `S_pre.sql`, transaction-aware `D.sql`, original `candidate.sql`, `metadata.json`, and the empty configuration and masked input for Squawk. The metadata includes the offline reference SQL, recorded outcomes and profile definitions. Use `--dry-run` on the printed standalone command to check the files without executing SQL. The offline class compares against the reference. MigOracle makes its online decision using the native target and impact allowance.

### Recreate the checker profiles

For live replay, review the SQL first. Use a disposable Linux environment with PostgreSQL 16.15 and the [live dependencies](INSTALLATION.md#build-postgresql-on-linux). Run the printed commands from the artifact root, one at a time, since a rejection can return a nonzero status. If you used the linked build example, replace `--pg-root pg16` with `--pg-root "$build"`. Use private sockets and two fresh empty databases for Eugene trace and migrate-safe measure. Set `PGHOST`, `PGPORT`, `PGUSER`, `TRACE_DB`, `MEASURE_DSN` and `PGFENCE_JS` as indicated. Measure needs administrative access on its isolated clone. The commands load each setup separately and capture the snapshot and schema before trace. The [adapters](../eval_harness/checkers/checkers_runner.py) define the exact filters.

| Figure 4 profile | Invocation and scoring |
| --- | --- |
| MigOracle and MigObs-Lite | `python -B eval_harness/run_standalone_verify.py --pre-sql S_pre.sql --native-sql D.sql --candidate-sql candidate.sql --mode oracle --pg-root pg16 --observer migobs` or `--observer migobs-lite` |
| Squawk 2.74.0 + AX | `squawk --config empty.squawk.toml --pg-version=16.0 --no-assume-in-transaction --reporter=json candidate.sql`. Repeat with `masked.sql` for blanked ignore directives. Keep [A and X rules](../eval_harness/checkers/squawk.py) and count parse errors. |
| Eugene 0.8.3 | `eugene lint -f json candidate.sql` and `eugene trace --disable-temporary -H "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$TRACE_DB" -f json -c candidate.sql`. Both use the scan-only filter E1, E2, E5, E6, E7, E8, E10, E11 and W14. |
| @flvmnt/pgfence 0.9.0 | `node "$PGFENCE_JS" analyze --format sql --output json --min-pg-version 16 candidate.sql`. Insert `--snapshot snapshot.json` before the input for the snapshot profile. Count medium or higher risks and concurrent policy violations. |
| migrate-safe `88abaeca540deafa3f7d54e001bef24cd794c1d8` | `migrate-safe lint --pg 16 --json candidate.sql` with and without `--schema schema.sql` before the input. Count danger findings and unanalysed statements. Run `migrate-safe measure --dsn "$MEASURE_DSN" --in-place --workload none -q --json candidate.sql` for execution failures, rewrites, blocking scans and index locks. |

## Observer boundary cases

MigObs-Lite and MigOracle agreed on all 1,405 diagnostic pass decisions. The separate [450-script boundary suite](../benchmarks/boundary_450_dataset.jsonl) tests observer blind spots directly. MigObs-Lite matched exact event counts on 334/450 scripts and detected 61.4% of the labeled hazards. See `partition_summaries` in the [boundary results](../results/r2_d_kernel_necessity.json) for the breakdown by slice.

The [AST prescreen sensitivity file](../results/ast_prescreen_and_stage1_oltp.json) (`experiment_A`) also records combining a `pglast` AST prescreen with MigObs-Lite across all 450 boundary probes and 1,405 diagnostic scripts: boundary recall rises to 220/220 (100%), while boundary false positives climb from 6/230 (2.6%) to 155/230 (67.4%) and 381/870 (43.8%) diagnostic C4 scripts are flagged.
