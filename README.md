# MigGuard — Reproducibility Artifact

**Mechanism-Based Verification and Repair of Online PostgreSQL Migrations**  
*PVLDB Volume 20 (VLDB 2027) — Experiments, Analysis & Benchmarks (EA&B) Track*

---

## Key Verified Results

| Area | Paper Ref. | Headline Metric Verified in This Artifact |
|---|---|---|
| **MigObs Kernel Patch** | §2.1, Table 1 | `309` added non-blank C LOC on PostgreSQL `REL_16_15`; clean apply to official `postgresql-16.15.tar.bz2` |
| **Scale Invariance** | §2.2, Table 1, Fig. 2 | `175/175` (`100.0%`) exact `E1`–`E6` agreement (`8`-row vs `1M`-row); empty `0`-row fixtures miss all `5/5` `E2` backfills |
| **Diagnostic Checkers & Stock-PG v2** | §4.1, §4.3–§4.4, Fig. 3 | `1,405` scripts (`776` Canonical + `629` Stress); zero-patch `Stock-PG v2` has `0` disagreements vs `MigGuard-Oracle` across all `1,405` ORM scripts and `2,031/2,031` repair turns; existing checkers silently pass `39.1%–60.9%` of `C2` semantic bugs |
| **Boundary & Adversarial Suite** | §4.2, Table 3 | `N = 450` real-schema scripts (`S1`–`S4b`): `MigObs` `100.0%` TPR / `0.0%` FPR (`450/450` exact) vs `Stock-PG v2` `61.4%` TPR / `2.6%` FPR (`334/450` exact; `E4` `38.0%`, `E5` `42.2%`) |
| **Deterministic & Cascaded LLM Repair** | §5, Table 4, Fig. 4 | `AST-Rules v2` resolves `245/260` (`94.2%`) held-out Django & `38/38` Alembic at `$0`; `Django ZDM` `260/260`; Mode A `1,163` vs `1,055`, Mode B `1,243` vs `1,226`, 15-op residual `65/75` vs `54/75`; Determinism-First Cascade reaches `1,290/1,300` (`99.23%`) |
| **Concurrent 1M–5M Row OLTP** | §6, Fig. 5 | `56` paired 1M-row `fsync=on` replays (`50` wins / `6` losses): median peak write latency `493.7 -> 34.8 ms` (`4.56×` median paired speedup); global `lock_timeout=100ms` gives `5/5` `INVALID` CIC vs `0/5` under attach-only retry; constant-default comparator triggers `3/3` `40P01` deadlocks |
| **3-Family Blind Semantic Audit** | §3.3 | Forward `100` `C4`: `96/100` unanimous binary (Fleiss' $\kappa = 0.7752$, $\text{AC}_1 = 0.9697$, majority HT non-equivalence `2.31%`, all `5` non-equivalent items in Type Rewrite). Reverse `50` `C2`: `0/50` unanimous false rejections ($\text{AC}_1 = 1.0000$), `48/50` 4-class unanimous ($\kappa = 0.9199$, $\text{AC}_1 = 0.9700$, HT `87.72%` `true_semantic_break`), with first-author sign-off |

---

## Scope of This Release

This repository packages the **MigGuard** artifact across three distinct levels of support:

1. **Level 1 — Offline Metric, Audit & Figure Reproduction (Fully Supported):** All `58` headline assertions across Tables 1–4 and §§2–6 (`verify_reproducibility.py`), the standalone 150-item 3-family blind semantic audit & author sign-off verifier (`eval_harness/audits/score_3family_audit.py --check-only`), and all five vector figures (`figures/plot_all.py`) run offline in under one minute on Python ≥ 3.10 without PostgreSQL, GPUs, or LLM API keys.
2. **Level 2 — PostgreSQL 16.15 & MigObs Binary Build (Fully Supported):** `migobs/build_pg16.sh` downloads and SHA-256 verifies official `postgresql-16.15.tar.bz2`, applies `migobs/observe.patch` (`309` non-blank added LOC), and compiles both stock and `MigObs`-instrumented PostgreSQL `16.15` binaries on Linux.
3. **Level 3 — Reference Source Code (`src/` & `eval_harness/`, White-Box Inspection):** The oracle (`src/oracle/`), zero-patch observers (`src/observers/`), deterministic rewriters (`src/rewriters/`), repair feedback/prompts (`src/repair/`), and evaluation harnesses (`eval_harness/`) are released for white-box inspection and SHA-256 provenance verification against the frozen experiment archives. Several scripts import internal cluster/dataset orchestration modules that are not bundled in this snapshot; turnkey end-to-end live re-execution of the full benchmark pipeline is not packaged in this release.

The repair evaluation used five LLM families (Gemini, DeepSeek, GLM, GPT, and Qwen). The separate ?3.3 model-assisted semantic audit used Claude Opus 5.5, OpenAI Codex (gpt-6.2-astra), and Google Gemini 4 (gemini-4-carbon-high), with first-author sign-off.

---

## Quick Reproduction (< 1 Minute, Offline, Python ≥ 3.10)

All three offline verification commands run cross-platform (Linux, macOS, Windows) with zero external services.

### 1. Verify All 58 Headline Metrics (Tables 1–4 & §§2–6)

Uses only the Python standard library (Python ≥ 3.10):

```bash
PYTHONDONTWRITEBYTECODE=1 python -B verify_reproducibility.py
```

Expected final line: `ALL 58/58 REPRODUCIBILITY CHECKS PASSED!`

### 2. Independently Recompute & Cross-Check the 3-Family Blind Audit (§3.3)

Uses only the Python standard library (Python ≥ 3.10). Re-scores all 150 items (`100` Forward `C4` winners + `50` Reverse `C2` rejections) across `Claude Opus 5.5`, `OpenAI Codex (gpt-6.2-astra)`, and `Google Gemini 4 (gemini-4-carbon-high)`, verifies LF-normalized SHA-256 source hashes, and checks parity with the frozen summary and first-author sign-off:

```bash
PYTHONDONTWRITEBYTECODE=1 python -B eval_harness/audits/score_3family_audit.py --check-only
```

Expected final line: `CHECK-ONLY PASS: recomputed 3-family audit matches frozen summary and author sign-off exactly.`

### 3. Regenerate All 5 Publication Vector Figures (PDF + 200-DPI PNG)

Install plotting dependencies (Python ≥ 3.10) and run the standalone script:

```bash
pip install -r requirements.txt
PYTHONDONTWRITEBYTECODE=1 python -B figures/plot_all.py
```

Outputs `fig1_architecture.pdf`, `fig2_scale_invariance.pdf`, `fig3_checkers_heatmap.pdf`, `fig4_generators_pareto.pdf`, and `fig5_oltp_locktimeout.pdf` under `figures/output/` (with 200-DPI previews under `figures/output/preview/`). Every plotted coordinate and bootstrap CI is asserted against `results/*.json`.

---

## Paper-to-Artifact Mapping

| Paper Section / Element | Artifact Files | Key JSON Fields / Contents | `verify_reproducibility.py` Section |
|---|---|---|---|
| **§2.1, Table 1** — `MigObs` kernel hooks & 309-LOC audit | `migobs/observe.patch`, `migobs/pg_observe.py`, `results/p0_2_checkers.json`, `results/r2_a_reconcile.json` | `f2obs_patch_loc_audit`, `item1_symbols.patch_totals` | Section `1` |
| **§2.2, Table 1, Fig. 2** — `0` vs `8` vs `1M`-row scale invariance | `results/r2_c_scale_oltp.json`, `results/p1_4_oltp_replay.json`, `eval_harness/oltp/scale.py` | `scale_summary.All.{nonempty,empty}` | Section `1` |
| **§3.1, Table 2** — 358-op Django + Alembic benchmark cohorts | `benchmarks/django_*.json`, `benchmarks/alembic_38_{corpus,rstar}.json`, `benchmarks/boundary_450_dataset.jsonl` | Extraction funnel (`2682 -> 2004 -> 785 -> 320`), replay digests, `38` Alembic ops | Section `2` |
| **§3.2, Fig. 1** — `MigGuard-Oracle`, `Stock-PG v2` & repair architecture | `src/oracle/*`, `src/observers/*`, `figures/plot_all.py` | `D-Catalog`, `DAMP`, `C1` protocol, 8-row seed generator | Sections `1`, `3`, `4` |
| **§3.3** — Forward-100 & Reverse-50 3-family blind audit + author sign-off | `eval_harness/audits/{forward_100_verdicts,reverse_50_audit,reverse_50_verdicts,blind_audit_150_*,three_family_audit_summary,three_family_author_signoff}.json`, `results/p0_3_deep_stats.json`, `results/r2_a_reconcile.json` | `s5_c2_audit`, `item6_c2`, `three_rater`, `horvitz_thompson.majority_vote`, `final_*_counts` | Sections `2`, `2b` |
| **§4.1, §4.3–§4.4, Fig. 3** — 1,405-script checker comparison & `Stock-PG v2` parity | `results/p0_2_checkers.json`, `results/r2_b_results.json`, `eval_harness/checkers/*` | `suite_counts`, `task3_and_5_stockpg_v2_and_migrate_safe_1405`, `task4_closed_loop_divergence_scan` | Section `3` |
| **§4.2, Table 3** — `N = 450` boundary & adversarial suite (`MigObs` vs `Stock-PG v2`) | `benchmarks/boundary_450_dataset.jsonl`, `results/r2_d_kernel_necessity.json`, `eval_harness/boundary/*` | `partition_summaries.all_450.stock_variants.stock_v2_txwrap_debug1_steelman` | Section `4` |
| **§5, Table 4, Fig. 4** — Deterministic baselines, 5-family Mode A/B repair & Cascade | `results/p0_1_deterministic.json`, `results/r2_a_reconcile.json`, `results/r2_b_results.json`, `results/holdout_260_scores_compact.json`, `src/rewriters/*`, `src/repair/*` | `task1_multi_stmt_ast_rules_v2`, `item2_fair_gate.primary_5family`, `determinism_first_cascade_d2v2_plus_llm_1300` | Section `5` |
| **§6, Fig. 5** — Concurrent `1M`–`5M` row `fsync=on` OLTP, convoys, `lock_timeout` & deadlocks | `benchmarks/oltp_60_pairs_design.json`, `results/r2_c_scale_oltp.json`, `results/p1_4_oltp_replay.json`, `eval_harness/oltp/{concurrency,selection}.py` | `paired_tests.60_pooled.write_max_ms`, `factorials`, `oltp.trials` | Section `6` |

---

## Building & Activating MigObs on PostgreSQL 16.15

### Build Requirements

- Linux (`x86_64` or `arm64`), `gcc`/`clang`, `make`, `patch`, `curl`, `sha256sum`
- Optional Python packages referenced by the live harness source files are listed as commented entries in root `requirements.txt` (`psycopg[binary]>=3.1`, `psycopg2-binary>=2.9`, `pglast>=6.0`, `scipy>=1.11`)
- Third-party checkers evaluated in §§4–5: `Squawk 2.74.0`, `Eugene 0.8.3`, `@flvmnt/pgfence 0.9.0`, `migrate-safe`, and `pg-schema-diff`

### Compile Stock PostgreSQL 16.15 and MigObs

```bash
mkdir -p /tmp/migguard-pg && cd /tmp/migguard-pg
bash /path/to/MigGuard-artifact/migobs/build_pg16.sh
```

The script downloads official `postgresql-16.15.tar.bz2`, verifies its SHA-256 (`c1575341fa7bd40f5274ea465b34390f4dc64cdd0770af327005caaeb9f6b7ed`), and builds both `stock/bin/postgres` (with `pg_trgm` and `btree_gin`) and the `MigObs`-patched `observe/bin/postgres` binary using `migobs/observe.patch`.

### Activating MigObs Event Tracing

`MigObs` stays silent for normal database sessions and activates only when a client connection's `application_name` begins with `f2-replay-` (`f2_enabled()` in `migobs/observe.patch`), e.g.:

```sql
SET application_name = 'f2-replay-demo';
```

(or via connection string `application_name=f2-replay-demo`). Once active, kernel hooks write structured `F2OBS ...` event lines via `ereport(LOG, ...)` directly to PostgreSQL's server log (`stderr`/`pg.log`), unaffected by client `SET client_min_messages`. The `f2` / `f2-replay-` / `F2OBS` prefix is the frozen internal project identifier preserved verbatim in the hash-bound C patch.

---

## Repository Structure

```text
MigGuard-artifact/
├── README.md
├── LICENSE
├── CITATION.cff                           # Citation metadata (PVLDB Vol. 20)
├── requirements.txt                       # Plotting deps + optional live-harness deps
├── .gitattributes                         # Enforces LF line endings across platforms
├── verify_reproducibility.py              # Offline verifier for all 58 headline checks
├── migobs/
│   ├── observe.patch                      # 309-LOC PostgreSQL REL_16_15 C patch
│   ├── pg_observe.py                      # Patch utility & MigObs event trace parser
│   └── build_pg16.sh                      # Portable Stock PG 16.15 + MigObs build script
├── src/
│   ├── oracle/                            # D-Catalog, DAMP, C1 protocol, 8-row seed gen, sandbox
│   ├── observers/                         # Zero-patch Stock-PG v1 & Stock-PG v2 observers
│   ├── rewriters/                         # AST-Rules v1, AST-Rules v2, Django ZDM wrapper
│   └── repair/                            # Multi-turn repair loop, feedback builder, LLM prompts
├── benchmarks/
│   ├── django_dev_60_ids.json             # 60 Django dev operation IDs
│   ├── django_holdout_260_ids.json        # 260 Django holdout operation IDs
│   ├── django_frame_verification.json     # Replay-digest verification across 4 Django repos
│   ├── django_extraction_census.json      # 2,682 -> 320 extraction funnel census
│   ├── alembic_38_corpus.json             # 38 Alembic cross-framework ops (prefect + mlflow)
│   ├── alembic_38_rstar.json              # Alembic reference SQL & ground truth
│   ├── boundary_450_dataset.jsonl         # N=450 adversarial boundary suite (S1-S4b)
│   └── oltp_60_pairs_design.json          # 60-pair stratified 1M-row OLTP design
├── eval_harness/
│   ├── checkers/                          # Squawk, Eugene, pgfence, migrate-safe runners & metrics
│   ├── boundary/                          # N=450 boundary builder & MigObs vs Stock-PG v2 evaluator
│   ├── oltp/                              # 0/8/1M scale invariance & 1M-5M concurrent OLTP harness
│   └── audits/                            # Forward-100 & Reverse-50 audits, 3-family blind audit,
│                                          # author sign-off, and standalone score_3family_audit.py
├── results/                               # 8 canonical experiment JSONs + Fig. 4 compact holdout archive
└── figures/
    ├── plot_all.py                        # Standalone script regenerating Figures 1-5
    └── requirements.txt                   # Plotting-only requirements
```

---

## Citation & License

Citation metadata is provided in [`CITATION.cff`](CITATION.cff).

Released under the [MIT License](LICENSE). Third-party open-source migration histories (`healthchecks`, `pretalx`, `pretix`, `wger`, `PrefectHQ/prefect`, and `mlflow/mlflow`) retain their respective upstream licenses.
