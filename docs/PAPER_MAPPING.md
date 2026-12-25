# From the paper to the evidence

[Home](../README.md) · [Reproduce the figures](REPRODUCIBILITY.md#regenerate-the-figures) · [Benchmarks](BENCHMARKS.md) · [Experiments](EXPERIMENTS.md)

The paper numbers figures from 1. The [plotting code](../figures/plot_all.py) numbers output files from 0. Run `python -B figures/plot_all.py` from the repository root to create the PDFs under `figures/output/`. The links below open the source data directly.

## Repository layout

| Directory | Contents |
| --- | --- |
| [benchmarks](../benchmarks/) | SQL inputs, sampling frames, operation IDs and replay designs |
| [results](../results/) | Frozen measurements, analysis summaries and archive digests |
| [figures](../figures/) | Scripts that render and validate the six figures |
| [eval_harness](../eval_harness/) | Standalone runners, checker adapters, input exporter and blind audits |
| [src](../src/) | Verifier, repair loop, rewriters, observer fallback and supporting modules |
| [migobs](../migobs/) | PostgreSQL 16.15 build script and observation patch |

## Figures

| Paper | Generated PDF | Where to look |
| --- | --- | --- |
| Figure 1 · Sections 1 and 6.3 | `fig0_motivation.pdf` | Part C of the [controlled replay](../results/p1_4_oltp_replay.json) gives median `SET NOT NULL` scan times at 100K and 5M rows. See the [statement order](../figures/plot_motivation.py). |
| Figure 2 · Section 3.2 | `fig1_architecture.pdf` | [Architecture preview](assets/migguard-architecture.png), [event symbols](../results/r2_a_reconcile.json) under `item1_symbols`, [diagnostic matrix](../results/r2_b_results.json) and [boundary results](../results/r2_d_kernel_necessity.json). |
| Figure 3 · Sections 2.2 and 6.3 | `fig2_scale_invariance.pdf` | [Scale summary](../results/r2_c_scale_oltp.json) under `scale_summary` records 175 completed scripts across 69 operations and 28 exclusions. Part C of the [controlled replay](../results/p1_4_oltp_replay.json) gives the deterministic trials and fits. |
| Figure 4 · Sections 4.1, 4.3 and 4.4 | `fig3_checkers_heatmap.pdf` | [Checker inputs and scoring](BENCHMARKS.md#figure-4-checker-inputs), [original checker data](../results/p0_2_checkers.json), [reconciliation](../results/r2_a_reconcile.json) under `item3_checkers` and [final matrix](../results/r2_b_results.json). |
| Figure 5 · Sections 5.1–5.3 | `fig4_generators_pareto.pdf` | [Operation-level scores](../results/green_holdout_260_scores_compact.json) and [holdout analysis](../results/green_holdout_260_analysis.json) give repair requests and pass rates. See [plot logic](../figures/plot_green_fig4.py). |
| Figure 6a · Sections 6.1–6.2 | `fig5_oltp_locktimeout.pdf` | [Pair selection](../benchmarks/green_oltp_design.json), [dependency checks](../benchmarks/green_oltp_firewall.json), [618 trial summaries](../results/green_oltp_replay.json), [paired analysis](../results/green_oltp_replay_analysis.json) and [raw inventory](../results/green_oltp_raw_inventory_sha256.json). |
| Figure 6b–c · Section 6.3 | `fig5_oltp_locktimeout.pdf` | [Factorial, convoy and deadlock controls](../results/r2_c_scale_oltp.json) retain the historical settings. See [plot logic](../figures/plot_green_fig5.py). |

## Tables

| Paper | Evidence |
| --- | --- |
| Table 1 · Sections 2.1–2.3 | [PostgreSQL patch](../migobs/observe.patch), [checker audit](../results/p0_2_checkers.json) and [symbol reconciliation](../results/r2_a_reconcile.json) under `item1_symbols` cover six event types and 309 added nonblank lines. |
| Table 2 · Section 3.1 | [Django census](../benchmarks/django_extraction_census.json), [eligibility gates](../benchmarks/django_frame_verification.json), [Django](../benchmarks/django_320_corpus.json.gz), [Alembic](../benchmarks/alembic_38_corpus.json), [boundary probes](../benchmarks/boundary_450_dataset.jsonl) and [provider records](../results/green_provenance_and_parity.json). For timing denominators, compare the design and replay in Figure 6a. |
| Table 3 · Section 4.2 | [Boundary suite](../benchmarks/boundary_450_dataset.jsonl) and [observer comparison](../results/r2_d_kernel_necessity.json) under `partition_summaries`. MigObs-Lite matched 334/450 exact event counts and reached 61.4% hazard sensitivity. |
| Table 4 · Sections 5.1–5.3 | [Deterministic baselines](../results/p0_1_deterministic.json), [compact scores](../results/green_holdout_260_scores_compact.json), [analysis](../results/green_holdout_260_analysis.json) and [schema-aware pgfence --snapshot repair](../results/pgfence_snapshot_repair_1300.json) cover eight generator policies, native checks, uncertainty and scored requests. |
| Table 5 · Section 5.3 | [Holdout analysis](../results/green_holdout_260_analysis.json) breaks the results down by model. See [route definitions](EXPERIMENTS.md#generator-and-semantic-results) before comparing totals. |

## Additional analyses

- **Section 3.3.** The [blind audit](../eval_harness/audits/) includes both sampled inputs, sampling keys, three ratings per bundle, the combined summary and first-author sign-off. [Rebuild the audit](REPRODUCIBILITY.md#rebuild-the-blind-audit).
- **Section 4.2.** The [AST prescreen and Stage-1 OLTP file](../results/ast_prescreen_and_stage1_oltp.json) (`experiment_A`) records the `pglast` AST prescreen combined with MigObs-Lite across all 450 boundary probes and 1,405 diagnostic scripts.
- **Section 5.4.** Compare the [Alembic transfer results](../results/green_alembic_38_analysis.json), [observer parity](../results/green_provenance_and_parity.json) and [second-stage diagnostics](../results/green_stage2_diagnostics.json).
- **Section 6.2.** In addition to Cohorts A and B, [AST prescreen and Stage-1 OLTP](../results/ast_prescreen_and_stage1_oltp.json) (`experiment_B`) records 210 counterbalanced 1M-row trials timing Stage-1 AST-Rules against native DDL across 20 Django and 15 Alembic operations.
- **Section 6.4.** The [concurrency controls](../results/r2_e_production_hazards.json) cover three 300K-row write-loss comparisons and six 1M-row validation trials with and without an enclosing atomic transaction.
- **Sections 7–8.** For limitations, read the [semantic audit](EXPERIMENTS.md#blind-semantic-audit), [boundary tests](BENCHMARKS.md#observer-boundary-cases) and [two timing cohorts](EXPERIMENTS.md#peak-write-latency-at-one-million-rows) separately.
- **Post-hoc tests.** In the [online hardening results](../results/posthoc_online_hardening.json), `check1` compares ZDM transaction framing and AST-Rules with companion `UPDATE` across 298 operations. `check2` records sequence resets, the G009 numeric probe, swaps, limited backfills and controls.

## Names in the frozen files

MigGuard coordinates **MigObs**, a lightweight PostgreSQL 16.15 kernel observer, **MigOracle**, the online verifier, and **MigRepair**, the two-stage repair engine. **MigObs-Lite** is the optional zero-patch fallback for MigObs on unpatched PostgreSQL. After checking native SQL, the full MigRepair Cascade applies **AST-Rules** and sends only unresolved operations to **Mech-LLM**. The Cascade ablation substitutes Catalog + Squawk for the second stage.

| Paper name | Frozen identifiers |
| --- | --- |
| MigOracle with MigObs | `migguard_f2obs_dcatalog_damp` |
| AST-Rules (Stage 1, verified deterministic rewrites) | `ast_rules_v2_*` |
| Mech-LLM (Stage 2, iterative mechanism feedback) | `migguard_repair` |
| MigObs-Lite (optional fallback) | `stock_pg_v2_*`, `stock_v2_*`, `src/observers/stock_pg_observer_v2.py` |

The frozen JSON keys and observer filename retain their pre-rename identifiers to preserve exact SHA-256 verification against the sealed archive. The `migguard_repair` arm records the LLM loop alone; in `results/pgfence_snapshot_repair_1300.json`, frozen shorthand keys such as `Mech` and the paired mechanism-comparator label likewise refer to `Mech-LLM`.

See [source provenance](../src/PROVENANCE.md) for the frozen file identities and [installation](INSTALLATION.md#read-the-verdict) for C1–C4 verdicts.
