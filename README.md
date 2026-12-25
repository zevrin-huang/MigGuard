# MigGuard

[![Offline checks](https://github.com/zevrin-huang/MigGuard/actions/workflows/verify.yml/badge.svg?branch=main)](https://github.com/zevrin-huang/MigGuard/actions/workflows/verify.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-346995)](docs/INSTALLATION.md)
[![PostgreSQL 16.15](https://img.shields.io/badge/PostgreSQL-16.15-336791)](migobs/)
[![Release v1.0-pvldb20](https://img.shields.io/badge/release-v1.0--pvldb20-197568)](https://github.com/zevrin-huang/MigGuard/releases/tag/v1.0-pvldb20)
[![License MIT](https://img.shields.io/badge/license-MIT-555555)](LICENSE)

**Can a migration pass CI on eight rows and still block writes on a million?** MigGuard checks online PostgreSQL migrations for avoidable blocking and unintended changes to the schema or stored data. It uses PostgreSQL execution events to guide repairs.

This repository accompanies *MigGuard: Mechanism-Based Verification and Repair of Online PostgreSQL Migrations [Experiment, Analysis & Benchmark]*, submitted to PVLDB Volume 20 (under review).

[Quick start](#quick-start) · [Paper figures and tables](docs/PAPER_MAPPING.md) · [Benchmarks](docs/BENCHMARKS.md) · [Experiments](docs/EXPERIMENTS.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

## Quick start

To check the published results, use Python 3.10+ in a [fresh environment](docs/INSTALLATION.md#choose-an-environment). The default check needs only PyYAML. Once installed, it runs offline without PostgreSQL, model credentials, or release downloads.

```sh
git clone https://github.com/zevrin-huang/MigGuard.git
cd MigGuard
python -m pip install "PyYAML>=6.0"
python -B verify_reproducibility.py
```

Look for **`PASS Green release checks`** on the last line. “Green” is the name of the frozen experiment run. The verifier checks file hashes, recomputes scores and audit summaries, and compares peak write latencies across 618 recorded trials. It reads the saved observations without executing SQL or calling a model.

| I want to… | Start here | Requirements |
| --- | --- | --- |
| Find the data behind a figure or table | [Paper map](docs/PAPER_MAPPING.md) | Browser |
| Regenerate all six figures | [Plot the results](docs/REPRODUCIBILITY.md#regenerate-the-figures) | Python packages and Arial |
| Export a migration or inspect a checker input | [Benchmark guide](docs/BENCHMARKS.md) | Python and the optional checker archive for Figure 4 |
| Verify the three release downloads | [Archive checks](docs/REPRODUCIBILITY.md#verify-the-release-archives) | PyYAML and the selected archives |
| Test my own migration | [Live verification](docs/INSTALLATION.md#verify-your-own-migration) | Linux and a disposable PostgreSQL 16.15 build |
| Repeat a million-row timing run | [OLTP replay](docs/EXPERIMENTS.md#replay-the-oltp-design) | Linux, stock PostgreSQL 16.15 and a quiet host |

## How MigGuard works

Consider a validated `CHECK (c IS NOT NULL)` constraint. Combining `SET NOT NULL` and `DROP CONSTRAINT` in one `ALTER TABLE` can force a full scan. PostgreSQL drops the constraint before it can use it as proof. In the [Figure 1 example](figures/plot_motivation.py), setting `NOT NULL` first and dropping the constraint in a separate statement avoids the scan.

![MigGuard architecture showing PostgreSQL observation, native and candidate replay, repair routes and the four possible verdicts](docs/assets/migguard-architecture.png)

1. **[MigObs](migobs/observe.patch)** records six types of PostgreSQL events during replay. [MigObs-Lite](src/observers/stock_pg_observer_v2.py) works on an unpatched server with lower sensitivity on the boundary tests.
2. **[MigOracle](src/oracle/)** compares the candidate with the native ORM migration on separate copies of the same fixture. It checks schema and data changes, then looks for excess blocking events.
3. **[MigRepair](src/repair/)** keeps native SQL when it passes and tries [deterministic rewrites](src/rewriters/) next. For unresolved cases, a language model uses MigOracle’s feedback to revise the SQL. Each proposed rewrite goes back through verification.

## What the experiments show

| Question | Finding | Evidence |
| --- | --- | --- |
| Do small fixtures expose the same events at scale? | Of 203 attempted scripts, 175 completed. All 175 produced matching event sets at eight and one million rows. Execution times still varied with table size. | [Figure 3](results/r2_c_scale_oltp.json) |
| Can existing checkers detect avoidable blocking? | Of 224 avoidable blocking hazards in the targeted stress set, MigOracle detected 223 (99.6%). The strongest of four existing checkers detected 187 (83.5%). | [Figure 4](docs/BENCHMARKS.md#figure-4-checker-inputs) |
| When does model feedback help? | On Django drafts, mechanism feedback raised passes from 1,198 to 1,233 out of 1,300 compared with catalog checks plus Squawk. Native SQL and deterministic rules alone resolved 245 of 260 operations. After that step, both feedback policies passed 69 of 75 remaining cases. | [Tables 4–5](docs/EXPERIMENTS.md#generator-and-semantic-results) |
| Do repairs reduce peak write latency? | The median paired speedup was 3.92× for selected hazard contrasts and 0.98× for a separate random sample. | [Figure 6](docs/EXPERIMENTS.md#peak-write-latency-at-one-million-rows) |
| Does passing a serial check protect concurrent writes? | Three triggerless column swaps each lost all 32 writes committed between copy and swap. The native rewrite blocked writers and preserved all 32 writes. | [Section 6.4](docs/EXPERIMENTS.md#concurrent-writes) |

## Scope of This Release

The verifier pins 44 files by SHA-256, including [21 result JSON files](results/). The checkout includes [358 Django and Alembic operations](benchmarks/), [450 boundary probes](benchmarks/boundary_450_dataset.jsonl), the [104-pair timing design](benchmarks/green_oltp_design.json) and [blind audits](eval_harness/audits/).

Two supplementary files support offline checks.

- [AST prescreen and Stage-1 OLTP](results/ast_prescreen_and_stage1_oltp.json) records predictions for 450 boundary and 1,405 diagnostic scripts, plus million-row peak write latencies for 20 Django and 15 Alembic operations across SET NOT NULL, ADD UNIQUE, ADD FK and CREATE INDEX. The median paired peak-write speedup with AST-Rules v2 was 3.14× for Django (3.56× across 19 DDL-clean pairs) and 45.79× for Alembic (45.88× across 14 DDL-clean pairs).
- [Catalog + pgfence --snapshot](results/pgfence_snapshot_repair_1300.json) records 1,300 Django draft outcomes across five models. In Mode A, 1,191 passed compared with 1,233 for mechanism feedback. The file also covers native and deterministic gates, repair requests and false alarms.

Inspect the inputs and preview a replay from the repository root with Python alone.

```sh
python -B eval_harness/export_runnable_inputs.py --summary
python -B eval_harness/run_standalone_verify.py --dry-run --op-id mlflow-0584bdc529eb-024
```

The summary starts with `358 SQL triples (320 Django, 38 Alembic)`. The dry run loads a migration and prints its SQL hashes and replay command. To see a concrete rewrite without a server, [try AST-Rules on the same migration](docs/INSTALLATION.md#try-a-deterministic-rewrite).

The [release archives](docs/REPRODUCIBILITY.md#verify-the-release-archives) add 9,980 model trajectories, 1,405 checker inputs and 1,236 raw timing streams. The [provenance notes](src/PROVENANCE.md) describe which inputs were preserved. The release supports analysis of saved model outputs. Original provider sessions and some pre-release inputs for dataset construction are unavailable.

**A C4 pass applies to the tested fixture.** Check concurrent writes, transaction boundaries and workload-specific effects separately before deployment. Review SQL before replay and use isolated, disposable databases.

<details>
<summary>Run two live MigOracle examples on Linux</summary>

Use a non-root account and the [build prerequisites](docs/INSTALLATION.md#build-postgresql-on-linux). Start in the repository root. The build script replaces named directories in its working directory, so keep the fresh temporary directory in this example. The exporter prints the same commands with `--live-commands`.

<!-- live-demo -->
```bash
root="$PWD"
build=$(mktemp -d -t migguard.XXXXXXXX)
(cd "$build" && bash "$root/migobs/build_pg16.sh")
python -B -m pip install 'pglast==6.17' 'psycopg[binary]>=3.2'
python -B eval_harness/run_standalone_verify.py --mode oracle --pg-root "$build" \
  --op-id healthchecks:api:0075_auto_20200805_1004:1 --observer migobs
python -B eval_harness/run_standalone_verify.py --mode oracle --pg-root "$build" \
  --op-id mlflow-0584bdc529eb-024 --observer migobs-lite --rewrite
```

</details>

## Citation and license

If you use MigGuard or its benchmark, cite the manuscript listed under `preferred-citation` in [CITATION.cff](CITATION.cff).

| Manuscript authors in order | Affiliation |
| --- | --- |
| Zebin Huang, Youhuan Li, Qin Wang, Yuncheng Shi, Yijun Huang, Kui Xiong | Hunan University, China |
| Quanqing Xu, Chuanhui Yang | OceanBase, Ant Group, China |

[Youhuan Li](CITATION.cff) is the corresponding author. The software authors are listed separately in the citation file. The artifact is available under the [MIT license](LICENSE).
