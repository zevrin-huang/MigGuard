# MigGuard: Mechanism-Based Verification and Repair of Online PostgreSQL Migrations [Experiment, Analysis & Benchmark]

Artifact accompanying a manuscript submitted to PVLDB Volume 20 (under review).

Zebin Huang, Youhuan Li, Qin Wang, Yuncheng Shi, Yijun Huang, and Kui Xiong are affiliated with Hunan University. Youhuan Li is the corresponding author (liyouhuan@hnu.edu.cn). [Citation metadata](CITATION.cff)

## Scope of This Release

**Offline reanalysis.** One command verifies the frozen results and recomputes the reported summaries. A second command regenerates all six figures. Both run locally without a database, service credentials, or model calls.

**SQL export and live execution.** [Export the inputs](#live-execution--artifact-reconstruction) on Windows or Linux with Python alone. Run AST-Rules locally with pglast. On Linux, verify any released operation or your own SQL with MigOracle, or replay the one-million-row OLTP design. The live runners use private PostgreSQL 16.15 sockets.

## Paper-to-artifact identifier map

MigGuard coordinates **MigObs**, a lightweight PostgreSQL 16.15 kernel observer, **MigOracle**, the online verifier, and **MigRepair**, the two-stage repair engine. **MigObs-Lite** is the optional zero-patch fallback for MigObs on unpatched PostgreSQL. After checking native SQL, the full MigRepair Cascade applies **AST-Rules** and sends only unresolved operations to **Mech-LLM**. The Cascade ablation substitutes Catalog + Squawk for the second stage.

| Paper name | Frozen identifiers |
| --- | --- |
| MigOracle with MigObs | `migguard_f2obs_dcatalog_damp` |
| AST-Rules (Stage 1, verified deterministic rewrites) | `ast_rules_v2_*` |
| Mech-LLM (Stage 2, iterative mechanism feedback) | `migguard_repair` |
| MigObs-Lite (optional fallback) | `stock_pg_v2_*`, `stock_v2_*`, `src/observers/stock_pg_observer_v2.py` |

The frozen JSON keys and observer filename retain their pre-rename identifiers to preserve exact SHA-256 verification against the sealed archive. The `migguard_repair` arm records the LLM loop alone.

## Reproduce the paper offline

From the artifact root, use Python 3.10 or newer with PyYAML installed. The figures also require Matplotlib, NumPy, and PyMuPDF. For an offline installation, point pip at a local wheel directory containing the listed packages and their dependencies. [Requirements](requirements.txt)

```sh
python -B verify_reproducibility.py
python -B figures/plot_all.py
```

The verifier checks the release data hashes, recomputes all registered Django arm totals from operation-level scores, rebuilds both audit samples and bootstrap summaries, verifies first-author adjudication, and recomputes the peak-write comparisons from the 618 timing records. Its final line is `PASS Green release checks`. The plotting command writes six vector PDFs to `figures/output/` and 300-dpi PNGs to `figures/output/preview/`.

To reproduce the individual audit steps from the same directory, use the following commands.

```sh
python -B eval_harness/audits/build_green_audits.py
python -B eval_harness/audits/score_green_3family_audit.py
python -B eval_harness/audits/record_green_signoff.py --dry-run
```

## Live execution & artifact reconstruction

### Export SQL without PostgreSQL

The checkout includes all 358 SQL triples ([320 Django](benchmarks/django_320_corpus.json.gz) and [38 Alembic](benchmarks/alembic_38_corpus.json)), 450 [boundary scripts](benchmarks/boundary_450_dataset.jsonl), the [scale and control SQL](benchmarks/scale_replay_scripts.json), both candidates for all 104 [one-million-row OLTP pairs](benchmarks/green_oltp_design.json), [two blind audit bundles covering 200 items](eval_harness/audits/), and [19 result JSONs](results/). The three companion archives cover the 9,980 trajectories, raw OLTP streams and [Figure 4 checker inputs](#figure-4-checker-inputs). The default offline checks need no downloads.

Run the [exporter](eval_harness/export_runnable_inputs.py) from the artifact root with Python 3.10+ and a new or empty directory per export. The default summary checks counts, SQL hashes and operation links.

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

Use `--list-ids boundary` or `--list-ids oltp` for the other IDs. Add `--trajectories migguard_v1_trajectories_9980.tar.gz` to a summary to verify the archive digest and count, or to an operation, boundary or OLTP export to include matching records in `trajectories.jsonl`. Development operations have no scored trajectories.

Operation, boundary and OLTP exports preserve the original UTF-8 SQL in `S_pre.sql` (setup), `D.sql` (native) and `R_star.sql` (reference). A probe adds `boundary.sql`. A pair adds `comparison.sql` and `migguard_repair.sql`. Run each alternative on a **fresh copy** of the same pre-state in a disposable database. Treat generated SQL as untrusted. Django setup defines the schema, with seed variant, keys and table scope in `metadata.json`. Alembic setup includes historical data and the metadata records the native transaction mode. Pair exports contain SQL definitions only. The standalone runner below builds the fixtures and starts concurrent clients.

**Scale and control exports.** Use a unique SHA-256 prefix to write exactly `S_pre.sql` and `candidate.sql`. The [scale bundle](benchmarks/scale_replay_scripts.json) preserves the 202 script arms with a SQL digest in the [scale results](results/r2_c_scale_oltp.json). Of 203 attempts, one failed before a script was recorded and 27 more were incomplete. The 175 complete arms represent 153 distinct SQL texts because some native and reference arms coincide. The exporter checks the SQL bytes and recorded events at 0, 8 and 1,000,000 rows. All five E2-positive scripts at both nonempty sizes are available by prefix.

`05138077eba5`, `7872a11e7563`, `53cfa774baba`, `464264c5ae45`, `a4e1833be43b`

The same command exports both sides of four convoy pairs, one deadlock pair and three [write-loss comparisons](results/r2_e_production_hazards.json). These historical inputs are separate from the 9,980 trajectories. Exporting SQL does not recreate the row populations or concurrency schedules.

### Replay the Green OLTP design

The [standalone runner](eval_harness/oltp_standalone/run_green_oltp_standalone.py) defaults to the released design and both corpora. A dry run needs only Python 3.10+ and checks all 104 pairs, including both candidate hashes, native SQL and fixture links. Select a pair to limit the listing or the live replay.

```sh
python -B eval_harness/oltp_standalone/run_green_oltp_standalone.py --dry-run
python -B eval_harness/oltp_standalone/run_green_oltp_standalone.py --dry-run --pair-id A002
```

For live timing, use a non-root Linux account without other PostgreSQL processes, a quiet machine, Python 3.12, procps and util-linux. Install stock PostgreSQL 16.15 with pg_trgm and btree_gin using the build example below or an equivalent build. Set **PG_BIN** to its absolute bin directory. Use a new or empty output directory on a filesystem with space for the cluster, database clones and raw streams.

```bash
python -B -m pip install -r eval_harness/oltp_standalone/requirements_oltp.txt
python -B eval_harness/oltp_standalone/run_green_oltp_standalone.py --run \
  --design benchmarks/green_oltp_design.json \
  --django-corpus benchmarks/django_320_corpus.json.gz \
  --alembic-corpus benchmarks/alembic_38_corpus.json \
  --pg-bin "$PG_BIN" --out-dir demo/oltp-A002 --pair-id A002 \
  --rows 1000000 --repeats 3
```

Omit `--pair-id A002` and choose a fresh output directory to run both cohorts. The driver creates a private durable cluster, clones the shared fixture for each trial and alternates arm order across repeats. It writes `summary.json` and per-trial `raw/` request and lock streams. The published run skipped A022 at fixture creation. Timing depends on hardware and load. Smaller row counts or fewer repeats are useful for smoke tests only. The accompanying `bench_runner.py` and `workloads.py` implement the separate synthetic timing experiments.

### Verify one operation or a custom migration

The [standalone CLI](eval_harness/run_standalone_verify.py) accepts **all 358 operation IDs**, including the 260 held-out Django cases, or three UTF-8 SQL files. It checks the released SQL triples and their verification hashes. The live runner scopes registration to the selected input for the duration of the replay. It needs neither the original 60-ID development registration nor a specific working directory, CPU affinity or scheduling priority.

Use Python 3.10+ on Windows or Linux. A dry run checks input loading and prints the SQL digests, binary locations and command to run. It requires no database or third-party packages and does not parse or execute SQL.

```sh
python -B eval_harness/run_standalone_verify.py --dry-run --op-id healthchecks:api:0075_auto_20200805_1004:1
python -B eval_harness/run_standalone_verify.py --dry-run --op-id mlflow-0584bdc529eb-024 --observer migobs-lite
python -B eval_harness/run_standalone_verify.py --dry-run --pre-sql setup.sql --native-sql native.sql --candidate-sql candidate.sql
```

**AST-Rules** rewrites native SQL (`D`) without a database or model calls. Its JSON reports the rule, SQL and status. An abstention returns the original SQL. A rewrite alone provides no verdict.

```sh
python -B -m pip install pglast==6.17
python -B eval_harness/run_standalone_verify.py --mode ast-rules --op-id mlflow-0584bdc529eb-024
```

**MigOracle** compares the candidate with the native target on separate clones. By default the candidate is the released reference (`R_star.sql`) or your `--candidate-sql` file. Add `--rewrite` to verify AST-Rules output instead. Django uses the recorded seed variant, stable keys and table scope. Alembic restores the included rows and applies the recorded native transaction mode. For custom inputs, provide the complete setup, including inserts and primary keys for populated tables. Finish all setup transactions. Use plain SQL without psql commands. Native and candidate statements must fit the [replay protocol](src/oracle/protocol.py). Run only trusted setup SQL in an isolated environment.

Run the following example from the artifact root as a non-root Linux user with a C compiler, GNU Make, curl, tar, bzip2, patch and sha256sum. The [build script](migobs/build_pg16.sh) verifies the source SHA-256 and replaces build directories, so use a fresh directory. To use an existing PostgreSQL 16.15 source tarball, set `PG_TARBALL` to its absolute path. The exporter also prints this example with `--live-commands`.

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

For your own migration, reuse the build directory and supply all three files.

```bash
python -B eval_harness/run_standalone_verify.py --mode oracle --pg-root "$build" \
  --pre-sql setup.sql --native-sql native.sql --candidate-sql candidate.sql
```

`--pg-root` defaults to `pg16`. MigObs uses `stock/bin/` and `observe/bin/postgres`. MigObs-Lite uses only `stock/bin/` with transaction wrapping and DEBUG1 messages for the native target, type probes and candidate. Both start disposable servers on private Unix sockets (port 21639) and clean up the clusters on exit. The last JSON record reports the verdict and event counts. Exit status 0 means C4 or a completed dry run or rewrite, 1 means the candidate did not establish C4, and 2 indicates an input, dependency or replay error.

**Observer logs.** The [MigObs patch](migobs/observe.patch) emits space-delimited records through `ereport(LOG, ...)`. After the PostgreSQL log prefix, the payload is `F2OBS record_no statement_no action_no subtransaction_id nesting_level kind [arguments...]`. The final fields depend on the event kind. The harness selects replay backends by the `f2-replay-` prefix of `application_name`, a `USERSET` parameter that clients can change. For production use, replace this filter with a privileged `PGC_SUSET` setting or a backend-immutable flag.

### Archival harnesses

The standalone driver uses the released fixture, trial and concurrency code in [eval_harness/oltp](eval_harness/oltp/) and the [SQL protocol](src/oracle/protocol.py). The original selection and boundary dataset builders still require the pre-release run archives. The [OLTP firewall](benchmarks/green_oltp_firewall.json) records the original dependency hashes. The [public replay](results/green_oltp_replay.json) provides all 618 trial summaries for offline analysis. The [raw-stream inventory](results/green_oltp_raw_inventory_sha256.json) records the hashes of the 1,236 original files.

## Benchmark and release files

The benchmark contains **358 operations**. The generator evaluation uses the 260 held-out Django operations and 38 Alembic transfers. The other 60 Django operations form the development set.

- [Django census](benchmarks/django_extraction_census.json) records 2,682 forward operations. Of 2,004 with schema statements, 785 had witnesses, including 432 with constant-default witnesses only and 353 with at least one other witness.
- [Formal frame](benchmarks/django_frame_verification.json) gives the six gate outcomes per candidate. F0 passed 597/785 and F1 passed 216/220, yielding **813/1,005** eligible. All 320 sampled IDs passed.
- [Django SQL](benchmarks/django_320_corpus.json.gz) is a gzip-compressed JSON array. [Alembic SQL](benchmarks/alembic_38_corpus.json) stores its array under `operations`. Each record includes the operation ID, source migration, split, layer, pre-state SQL (S_pre), native SQL (D), reference SQL (R*) and a verification hash. The [Alembic reference map](benchmarks/alembic_38_rstar.json) provides a second lookup. See [source provenance](src/PROVENANCE.md) for reconstruction and hashing.
- The GitHub Release `v1.0-pvldb20` asset `migguard_v1_trajectories_9980.tar.gz` contains `trajectories.jsonl`. Each line identifies one model, arm and operation, with saved SQL attempts, online decisions, the incumbent verdict at each budget and a final verdict. Two Qwen turn-2 terminal tool errors were recorded with `stage=replay`, `error_class=ToolFailure`, and zero saved SQL turns. The remaining 9,978 cells contain 13,381 turns. [SHA-256 receipt](results/green_trajectories_9980_sha256.json)

To check the trajectory archive against the published scores, run the following command from this directory.

```sh
python -B verify_reproducibility.py --trajectories migguard_v1_trajectories_9980.tar.gz
```

The archive check also recomputes the **post-hoc Mode A advisory sensitivity** from the saved turn-zero decisions. Among initially C4 Django drafts, 217 had a `changing-column-type` alert, accounting for 640 calls. The simulated policy stops when execution and the catalog and data checks pass and that warning is the only alert. It uses the offline C4 label only to score the result. Catalog + Squawk drops from 1,232 to 604 scored Django calls and reaches 1,202 C4 passes. Mech-LLM uses 587 calls and reaches 1,233 passes (+2.38 percentage points). Both use 17 Alembic calls. The registered results below remain unchanged.

### Figure 4 checker inputs

The third GitHub Release `v1.0-pvldb20` asset, `migguard_v1_checkers_1405_manifest.tar.gz`, is **19,377,950 bytes** with SHA-256 `612ea30ddb460c289fbcdb8f4b706c1220d79edb6286ff1fb4e546148086b59f`. The [receipt](results/checkers_1405_manifest_sha256.json) also pins the two members, `checkers_1405_manifest.jsonl` and `checker_options.json`.

The **776 canonical** scripts comprise 60 calibration cases and 716 native/reference scripts across 358 operations. The **629 stress** scripts include 86 of the 92 C2 semantic failures. The remaining six C2 cases are canonical. Six other scripts are C1. For each profile, the silent C2 fraction counts C2 cases with neither a flag nor a tool error, divided by 92. The verifier reconstructs both cohorts and compares every checker summary with the frozen matrices, including the original 257-case measure subset and the full 1,405-case rerun.

```sh
archive=migguard_v1_checkers_1405_manifest.tar.gz
python -B verify_reproducibility.py --checkers-manifest "$archive"
python -B eval_harness/export_runnable_inputs.py --summary --checkers-manifest "$archive"
python -B eval_harness/export_runnable_inputs.py --checkers-manifest "$archive" \
  --export-checker-item 'a:pretix:pretixbase:0257_item_default_price_not_null:1' --out calibration
python -B eval_harness/export_runnable_inputs.py --checkers-manifest "$archive" \
  --export-checker-item 'cand_0013::al_gpt_catalog_squawk_mlflow-f5a4f2784254-003_t2' --out stress-c2
```

Each export writes a complete seeded `S_pre.sql`, transaction-aware `D.sql`, original `candidate.sql`, `metadata.json`, and the empty configuration and masked input for Squawk. The metadata includes the offline reference SQL, recorded outcomes and profile definitions. Use `--dry-run` on the printed standalone command to check the files without executing SQL. The offline class compares against the reference. MigOracle makes its online decision using the native target and impact allowance.

For live replay, review the SQL first. Use a disposable Linux environment with PostgreSQL 16.15 and the dependencies above. Run the printed commands from the artifact root, one at a time, since a rejection can return a nonzero status. If you used the build example above, replace `--pg-root pg16` with `--pg-root "$build"`. Use private sockets and two fresh empty databases for Eugene trace and migrate-safe measure. Set `PGHOST`, `PGPORT`, `PGUSER`, `TRACE_DB`, `MEASURE_DSN` and `PGFENCE_JS` as indicated. Measure needs administrative access on its isolated clone. The commands load each setup separately and capture the snapshot and schema before trace. The [adapters](eval_harness/checkers/checkers_runner.py) define the exact filters.

| Figure 4 profile | Invocation and scoring |
| --- | --- |
| MigOracle and MigObs-Lite | `python -B eval_harness/run_standalone_verify.py --pre-sql S_pre.sql --native-sql D.sql --candidate-sql candidate.sql --mode oracle --pg-root pg16 --observer migobs` or `--observer migobs-lite` |
| Squawk 2.74.0 + AX | `squawk --config empty.squawk.toml --pg-version=16.0 --no-assume-in-transaction --reporter=json candidate.sql`. Repeat with `masked.sql` for blanked ignore directives. Keep [A and X rules](eval_harness/checkers/squawk.py) and count parse errors. |
| Eugene 0.8.3 | `eugene lint -f json candidate.sql` and `eugene trace --disable-temporary -H "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$TRACE_DB" -f json -c candidate.sql`. Both use the scan-only filter E1, E2, E5, E6, E7, E8, E10, E11 and W14. |
| @flvmnt/pgfence 0.9.0 | `node "$PGFENCE_JS" analyze --format sql --output json --min-pg-version 16 candidate.sql`. Insert `--snapshot snapshot.json` before the input for the snapshot profile. Count medium or higher risks and concurrent policy violations. |
| migrate-safe `88abaeca540deafa3f7d54e001bef24cd794c1d8` | `migrate-safe lint --pg 16 --json candidate.sql` with and without `--schema schema.sql` before the input. Count danger findings and unanalysed statements. Run `migrate-safe measure --dsn "$MEASURE_DSN" --in-place --workload none -q --json candidate.sql` for execution failures, rewrites, blocking scans and index locks. |

## Generator and semantic results

All **9,980 trajectories** came from first-party APIs. The five models were `gemini-3.8-flash` on Vertex, `gpt-6-luna` and `gpt-6.2-sol` on OpenAI, `qwen3.8-flash` on DashScope, and `deepseek-flash` on DeepSeek. The snapshot contains 7,800 Django trajectories, 1,040 additional Django protocol trajectories from four registered models, and 1,140 Alembic trajectories. The provider receipt preserves unavailable Vertex fields as null and keeps USD and CNY spend separate. [Provider and parity receipt](results/green_provenance_and_parity.json)

| Measure | Result |
| --- | --- |
| Django Cascade | Stage 1 of MigRepair (AST-Rules with native gating) resolved 245/260 operations. Mech-LLM and Catalog + Squawk each resolved 69/75 residual model-operation pairs and tied at **1,294/1,300 (99.54%)**. They used 57 and 52 scored repair requests, respectively. |
| Mode A unconstrained review | Mech-LLM used 587 scored repair requests against 1,232 for Catalog + Squawk, a **52.4% reduction**, and produced 1,233 vs. 1,198 C4 outcomes. These counts use scored trajectories. |
| Alembic transfer | Mech-LLM produced **189/190** C4 outcomes on 38 operations across five models. Catalog + Squawk produced 188/190. |
| MigObs-Lite parity | Across all scored turns, verdict categories agreed on **11,999/12,006 Django** and **1,374/1,375 Alembic** turns. Exact executable-loop agreement for Mech-LLM was 1,716/1,718 and 194/194, respectively. |

The registered generator IDs are `default`, `zero_dt_prompt`, `zero_dt_protocol`, `squawk_k3`, `catalog_only`, `catalog_squawk`, and `migguard_repair`. Mode A reviews all drafts. Mode B checks native SQL first and skips repair on native C4 outcomes. C1–C4 are outcome classes. [Holdout analysis](results/green_holdout_260_analysis.json) · [Alembic analysis](results/green_alembic_38_analysis.json)

Three families (Claude, GPT, Gemini) independently rated **200 blind SQL items**. The forward Mech-LLM sample had 4/100 majority semantic failures, a Horvitz–Thompson (HT) estimate of **4.07%**. The cross-arm Catalog + Squawk sample had 2/50 and **3.95%** HT. In the 50 reverse items there were **0/50 unanimous false rejections**. First author Zebin Huang ratified all 200 decisions with zero overrides. The two bundles use distinct item namespaces. [Frozen summary](eval_harness/audits/green_3family_audit_summary.json) · [First-author sign-off](eval_harness/audits/green_3family_author_signoff.json)

The [post-hoc MigOracle replay](results/posthoc_online_hardening.json) records online ZDM-Template Map and AST-Rules passes and tests the hardened oracle against audited failures and 20 clean C4 controls.

## Peak write latency at one million rows

All 9,980 main trajectories and 103 timed pairs use the five first-party models (`gemini-3.8-flash`, `gpt-6-luna`, `gpt-6.2-sol`, `qwen3.8-flash`, `deepseek-flash`), while the auxiliary checker stress pool (`p0_2_checkers.json`) and physical controls (`r2_c_scale_oltp.json`, `r2_e_production_hazards.json`) retain SQL fixtures from earlier development models such as `qwen3.5-27b`, `glm-5.3-flash` and `gpt-5.4-mini` to preserve provenance.

Stock PostgreSQL 16.15 ran with `fsync`, `synchronous_commit`, and `full_page_writes` enabled. Each executable pair shared a fixture and ran three repeats per candidate under four readers and two writers. The unit of comparison is each candidate’s median peak write latency during DDL across the three repeats. The reported speedup is the median of the paired comparator-to-repair ratios.

| Cohort | Timed / selected | Comparator → Mech-LLM median | Wins / losses / ties | Paired speedup | Two-sided sign p |
| --- | ---: | ---: | ---: | ---: | ---: |
| A · hazard contrasts | 43/44 | 425.0 → 128.4 ms | 39 / 4 / 0 | **3.92×** | 3.11e−8 |
| B · disjoint stratified random sample | 60/60 | 26.6 → 3.7 ms | 27 / 33 / 0 | **0.98×** | 0.52 |
| Pooled · secondary | 103/104 | 224.7 → 62.0 ms | 66 / 37 / 0 | **1.28×** | 0.00554 |

Cohort A tests whether oracle-selected C3/C4 hazard contrasts translate into peak write differences at one million rows. Its paired ratio was 3.92× (95% CI 2.15–6.05), or 3.18× after excluding pairs with DDL errors. Cohort B showed near parity at 0.98× (95% CI 0.90–1.09). The two marginal medians in each row summarize separate distributions.

Both fixture strategies rejected A022 because of a foreign-key cycle before any timing trial began. Six timed pairs (A001, A023, A026, A030, B020, B041) had terminal DDL errors on both candidates in all repeats. In B059 both candidates completed DDL, while concurrent writers recorded six check violations under Mech-LLM and five lock timeouts under Catalog + Squawk. The analysis includes the successful-DDL sensitivity results and per-pair SQLSTATEs. [Design](benchmarks/green_oltp_design.json) · [Selection checks](benchmarks/green_oltp_firewall.json) · [Replay analysis](results/green_oltp_replay_analysis.json)

The **1.0 GB of uncompressed raw streams** contains 12,435,057 request rows and 201,968 lock snapshots in 1,236 files. The Git checkout ships their SHA-256 inventory (original bytes and LF-normalized content), and the complete compressed archive (`migguard_v1_oltp_raw_streams.tar.gz`, 144,292,211 bytes, SHA-256 `a049dbff42a67aab4b70838a8fb6c8fd45665c682f51d93e76895e6ea8fa547b`) is published as a companion asset under GitHub Release `v1.0-pvldb20`. The frozen raw recheck covered 618 trials and reported zero mismatches. The offline verifier checks those receipts against the published trials. The public replay retains every trial metric, fixture, PostgreSQL setting and the source summary’s LF SHA-256, with the hardware device listing omitted. [Public replay](results/green_oltp_replay.json) · [Raw archive inventory](results/green_oltp_raw_inventory_sha256.json)

## Paper-to-artifact map

Filenames in the figure column are under `figures/output/`. Result filenames are under `results/` unless a different directory is named.

| Paper location | Figure or table | Evidence |
| --- | --- | --- |
| Section 1, Section 6.3 | Figure 1 · `fig0_motivation.pdf` | `p1_4_oltp_replay.json` → part C, median SET NOT NULL scan DDL duration at 100K and 5M rows |
| Sections 2.1–2.3 | Table 1 · migration mechanics | `migobs/observe.patch`, `p0_2_checkers.json` and `r2_a_reconcile.json` → `item1_symbols` for the six effects and 309-line patch |
| Section 3.1 | Table 2 · corpora | `benchmarks/django_*.json`, `benchmarks/alembic_38_*.json`, `benchmarks/boundary_450_dataset.jsonl`, `green_provenance_and_parity.json`, OLTP design and replay for the selected/completed denominator |
| Section 3.2 | Figure 2 · `fig1_architecture.pdf` | `item1_symbols`, `r2_b_results.json` and `r2_d_kernel_necessity.json`; implementations in `src/oracle/`, `src/observers/` and `migobs/` |
| Section 2.2, Section 6.3 | Figure 3 · `fig2_scale_invariance.pdf` | `r2_c_scale_oltp.json` → `scale_summary` (175/175 event-set matches at 8 vs. 1M rows); `p1_4_oltp_replay.json` → part C deterministic scale trials and fits |
| Section 3.3 | Blind semantic audit | `eval_harness/audits/` contains both frozen inputs, sampling keys, three ratings per bundle, joint summary, and author sign-off |
| Section 4.1, Sections 4.3–4.4 | Figure 4 · `fig3_checkers_heatmap.pdf` | [1,405 checker inputs](#figure-4-checker-inputs), `p0_2_checkers.json`, `r2_a_reconcile.json` → `item3_checkers`, and `r2_b_results.json` → checker matrix |
| Section 4.2 | Table 3 · kernel necessity | `benchmarks/boundary_450_dataset.jsonl` and `r2_d_kernel_necessity.json` → `partition_summaries`; MigObs-Lite gives 334/450 exact event counts and 61.4% hazard sensitivity |
| Sections 5.1–5.3 | Table 4 · generator comparison and Figure 5 · `fig4_generators_pareto.pdf` | `green_holdout_260_scores_compact.json`, `green_holdout_260_analysis.json`, `p0_1_deterministic.json`; seven formal arms, per-operation gates, scored requests and uncertainty |
| Section 5.3 | Table 5 · per-model breakdown | [Holdout analysis](results/green_holdout_260_analysis.json) |
| Section 5.4 | Transfer and engine parity | `green_alembic_38_analysis.json`, `green_provenance_and_parity.json`, `green_stage2_diagnostics.json` |
| Post-hoc online verification and oracle hardening | Sensitivity checks | [`results/posthoc_online_hardening.json`](results/posthoc_online_hardening.json) → `check1` compares ZDM transaction framing and AST-Rules with companion `UPDATE` across 298 operations. `check2` records sequence resets, the G009 numeric probe, swaps, limited backfills and controls. |
| Sections 6.1–6.2 | Figure 6(a) · `fig5_oltp_locktimeout.pdf` | Green OLTP design, firewall, trial summary, paired analysis, and raw archive receipts |
| Sections 6.3–6.4 | Figure 6(b–c) and historical mechanisms | `r2_c_scale_oltp.json` retains the independent factorial, convoy and deadlock controls with their settings. Section 6.4 uses `r2_e_production_hazards.json` for three 300K-row write-loss comparisons and six 1M-row validation trials with and without an enclosing atomic transaction. |
| Sections 7–8 | Limitations and conclusions | Scope and denominators follow the signed Section 3.3 audit, Section 5.4 parity receipts, and the separate Section 6.2 cohorts above. |

The SQL in the blind bundles is already stripped of attribution. The [MIT license](LICENSE) covers the artifact.
