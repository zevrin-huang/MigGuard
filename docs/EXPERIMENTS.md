# Experiments and interpretation

[Home](../README.md) · [Paper map](PAPER_MAPPING.md) · [Archive checks](REPRODUCIBILITY.md#verify-the-release-archives) · [Checker profiles](BENCHMARKS.md#figure-4-checker-inputs)

The first sections explain the published measurements. To collect new PostgreSQL timings, skip to [Replay the OLTP design](#replay-the-oltp-design). For inference, the public artifact contains saved outputs and verdicts. The original provider sessions are unavailable.

## Generator and semantic results

All **9,980 trajectories** came from first-party APIs. The five models were `gemini-3.8-flash` on Vertex, `gpt-6-luna` and `gpt-6.2-sol` on OpenAI, `qwen3.8-flash` on DashScope, and `deepseek-flash` on DeepSeek. The snapshot contains 7,800 Django trajectories, 1,040 additional Django protocol trajectories from four registered models, and 1,140 Alembic trajectories. The provider receipt preserves unavailable Vertex fields as null and keeps USD and CNY spend separate. [Provider and parity receipt](../results/green_provenance_and_parity.json)

The paper reports multiple routes. Mode A reviews every model draft. Mode B first accepts native SQL when it passes. The Cascade then tries deterministic rules before asking a model to repair the remaining cases. A [C4 outcome](INSTALLATION.md#read-the-verdict) means the tested script passed on the fixture.

| Measure | Result |
| --- | --- |
| Django Cascade | Stage 1 of MigRepair (AST-Rules with native gating) resolved 245/260 operations. Mech-LLM and Catalog + Squawk each resolved 69/75 residual model-operation pairs and tied at **1,294/1,300 (99.54%)**. They used 57 and 52 scored repair requests, respectively. |
| Mode A unconstrained review | Mech-LLM used 587 scored repair requests against 1,232 for Catalog + Squawk, a **52.4% reduction**, and produced 1,233 vs. 1,198 C4 outcomes. These counts use scored trajectories. |
| Alembic transfer | Mech-LLM produced **189/190** C4 outcomes on 38 operations across five models. Catalog + Squawk produced 188/190. |
| MigObs-Lite parity | Across all scored turns, verdict categories agreed on **11,999/12,006 Django** and **1,374/1,375 Alembic** turns. Exact executable-loop agreement for Mech-LLM was 1,716/1,718 and 194/194, respectively. |

The Cascade residual set contains 15 operations across five models. Mode A contains all 260 operations across the same five models. The registered generator IDs in the 9,980-trajectory archive are `default`, `zero_dt_prompt`, `zero_dt_protocol`, `squawk_k3`, `catalog_only`, `catalog_squawk` and `migguard_repair`. See the [Django scores](../results/green_holdout_260_scores_compact.json), [Django analysis](../results/green_holdout_260_analysis.json) and [Alembic analysis](../results/green_alembic_38_analysis.json).

The supplementary [schema-aware pgfence --snapshot repair file](../results/pgfence_snapshot_repair_1300.json) evaluates an eighth policy across all 1,300 Django draft pairs using the same five first-party models. In Mode A it reaches 1,191/1,300 C4 passes with 1,085 scored repair requests (versus 1,233/1,300 and 587 for Mech-LLM, paired p = 5.71e−8 on passes and 45.9% fewer calls), flagging 142/939 already-C4 drafts (407 wasted calls and 1 C3 regression). In Mode B it reaches 1,260/1,300 (605 requests), and under the Cascade it resolves 64/75 residual pairs (1,289/1,300 total, 67 requests).

### Advisory sensitivity

The [trajectory archive](REPRODUCIBILITY.md#verify-the-release-archives) contains `trajectories.jsonl`. Each line identifies one model, arm and operation, with saved SQL attempts, online decisions, the incumbent verdict at each budget and a final verdict. Two Qwen turn-2 terminal tool errors were recorded with `stage=replay`, `error_class=ToolFailure`, and zero saved SQL turns. The remaining 9,978 cells contain 13,381 turns. [SHA-256 receipt](../results/green_trajectories_9980_sha256.json)

The `--trajectories` check recomputes the **post-hoc Mode A advisory sensitivity** from the saved turn-zero decisions. Among initially C4 Django drafts, 217 had a `changing-column-type` alert, accounting for 640 calls. The simulated policy stops when execution and the catalog and data checks pass and that warning is the only alert. It uses the offline C4 label only to score the result. Catalog + Squawk drops from 1,232 to 604 scored Django calls and reaches 1,202 C4 passes. Mech-LLM uses 587 calls and reaches 1,233 passes (+2.38 percentage points). Both use 17 Alembic calls. The table above reports the registered policy.

### Blind semantic audit

Three families (Claude, GPT, Gemini) independently rated **200 blind SQL items**. The forward Mech-LLM sample had 4/100 majority semantic failures, a Horvitz–Thompson (HT) estimate of **4.07%**. The cross-arm Catalog + Squawk sample had 2/50 and **3.95%** HT. In the 50 reverse items there were **0/50 unanimous false rejections**. First author Zebin Huang ratified all 200 decisions with zero overrides. The two bundles use distinct item namespaces. [Frozen summary](../eval_harness/audits/green_3family_audit_summary.json) · [First-author sign-off](../eval_harness/audits/green_3family_author_signoff.json)

The [post-hoc MigOracle replay](../results/posthoc_online_hardening.json) records online ZDM-Template Map and AST-Rules passes and tests the hardened oracle against audited failures and 20 clean C4 controls.

[Rebuild the two audit samples and scores](REPRODUCIBILITY.md#rebuild-the-blind-audit) from the released records.

## Peak write latency at one million rows

Stock PostgreSQL 16.15 ran with `fsync`, `synchronous_commit`, and `full_page_writes` enabled. Each executable pair shared a fixture and ran three repeats per candidate under four readers and two writers. The unit of comparison is each candidate’s median peak write latency during DDL across the three repeats. The reported speedup is the median of the paired comparator-to-repair ratios.

| Cohort | Timed / selected | Comparator → Mech-LLM median | Wins / losses / ties | Paired speedup | Two-sided sign p |
| --- | ---: | ---: | ---: | ---: | ---: |
| A · hazard contrasts | 43/44 | 425.0 → 128.4 ms | 39 / 4 / 0 | **3.92×** | 3.11e−8 |
| B · disjoint stratified random sample | 60/60 | 26.6 → 3.7 ms | 27 / 33 / 0 | **0.98×** | 0.52 |
| Pooled · secondary | 103/104 | 224.7 → 62.0 ms | 66 / 37 / 0 | **1.28×** | 0.00554 |

Cohort A tests whether oracle-selected C3/C4 hazard contrasts translate into peak write differences at one million rows. Its paired ratio was 3.92× (95% CI 2.15–6.05), or 3.18× after excluding pairs with DDL errors. Cohort B showed near parity at 0.98× (95% CI 0.90–1.09). The two marginal medians in each row summarize separate distributions. The paired speedup uses within-pair ratios, so dividing the two displayed medians can give a different answer.

**Comparator mix matters.** In cohort A, 38 of the 43 timed pairs used unhinted Default as the comparator and five used Catalog + Squawk. In cohort B, the 57 clean pairs included 46 with byte-identical SQL. The 11 distinct-SQL pairs had a median paired ratio of 1.01×.

Both fixture strategies rejected A022 because of a foreign-key cycle before any timing trial began. Six timed pairs (A001, A023, A026, A030, B020, B041) had terminal DDL errors on both candidates in all repeats. In B059 both candidates completed DDL, while concurrent writers recorded six check violations under Mech-LLM and five lock timeouts under Catalog + Squawk. The analysis includes the successful-DDL sensitivity results and per-pair SQLSTATEs. [Design](../benchmarks/green_oltp_design.json) · [Selection checks](../benchmarks/green_oltp_firewall.json) · [Replay analysis](../results/green_oltp_replay_analysis.json)

**Counterbalanced Stage-1 AST-Rules replays.** The [AST prescreen and Stage-1 OLTP file](../results/ast_prescreen_and_stage1_oltp.json) (`experiment_B`) additionally times Stage-1 AST-Rules v2 against native DDL across 210 counterbalanced 1M-row trials spanning four strata (`SET NOT NULL`, `ADD UNIQUE`, `ADD FK` and `CREATE INDEX`). Median paired peak-write speedups are **3.14×** on Django (n = 20, 95% CI 1.79–9.64, p = 4.02e−4; **3.56×** across 19 DDL-clean pairs) and **45.79×** on Alembic (n = 15, 95% CI 3.40–72.41, p = 0.0074; **45.88×** across 14 DDL-clean pairs), with both arm-order starts consistent.

### Concurrent writes

Three historical add-copy-swap scripts each lost all 32 writes committed between the copy and swap steps on a 300,000-row fixture. The native rewrite blocked writers and preserved all 32 writes. These [write-loss controls](../results/r2_e_production_hazards.json) are separate from the 103 timed pairs. A serial C4 result alone cannot establish concurrent write safety.

### What the timing archive contains

The [raw stream archive](REPRODUCIBILITY.md#verify-the-release-archives) contains 12,435,057 request rows and 201,968 lock snapshots in 1,236 files (1,004,504,882 bytes before compression). The [inventory](../results/green_oltp_raw_inventory_sha256.json) records SHA-256 digests of both original and LF-normalized bytes. The frozen raw recheck covered 618 trials with zero mismatches. The [public replay](../results/green_oltp_replay.json) keeps trial metrics, fixtures, PostgreSQL settings and the source summary's LF digest. The hardware device listing is omitted.

## Replay the OLTP design

The [standalone runner](../eval_harness/oltp_standalone/run_green_oltp_standalone.py) defaults to the released design and both corpora. A dry run needs only Python 3.10+ and checks all 104 pairs, including both candidate hashes, native SQL and fixture links. Select a pair to limit the listing or the live replay.

```sh
python -B eval_harness/oltp_standalone/run_green_oltp_standalone.py --dry-run
python -B eval_harness/oltp_standalone/run_green_oltp_standalone.py --dry-run --pair-id A002
```

The second command should report `Verified 104 pairs against both corpora. Selected 1 pair(s)`. A dry run validates bindings without creating databases or collecting timings.

### Collect new timings on Linux

For live timing, use a non-root Linux account without other PostgreSQL processes, a quiet machine, Python 3.12, procps and util-linux. Install stock PostgreSQL 16.15 with pg_trgm and btree_gin using the [PostgreSQL build](INSTALLATION.md#build-postgresql-on-linux) or an equivalent build. In the same Bash session, set `PG_BIN` to the absolute path of the stock binaries. Use a new or empty output directory on a filesystem with space for the cluster, database clones and raw streams.

```bash
PG_BIN="$build/stock/bin"
python -B -m pip install -r eval_harness/oltp_standalone/requirements_oltp.txt
python -B eval_harness/oltp_standalone/run_green_oltp_standalone.py --run \
  --design benchmarks/green_oltp_design.json \
  --django-corpus benchmarks/django_320_corpus.json.gz \
  --alembic-corpus benchmarks/alembic_38_corpus.json \
  --pg-bin "$PG_BIN" --out-dir demo/oltp-A002 --pair-id A002 \
  --rows 1000000 --repeats 3
```

Omit `--pair-id A002` and choose a fresh output directory to run both cohorts. The driver creates a private durable cluster, clones the shared fixture for each trial and alternates arm order across repeats. It writes `summary.json` and per-trial `raw/` request and lock streams. The published run skipped A022 at fixture creation. Timing depends on hardware and load. Smaller row counts or fewer repeats are useful for smoke tests only. The accompanying `bench_runner.py` and `workloads.py` implement the separate synthetic timing experiments.

## Archival harnesses and provenance

The standalone driver uses the released fixture, trial and concurrency code in [eval_harness/oltp](../eval_harness/oltp/) and the [SQL protocol](../src/oracle/protocol.py). The original selection and boundary dataset builders still require the pre-release run archives. The [OLTP firewall](../benchmarks/green_oltp_firewall.json) records the original dependency hashes. The [public replay](../results/green_oltp_replay.json) provides all 618 trial summaries for offline analysis. The [raw-stream inventory](../results/green_oltp_raw_inventory_sha256.json) records the hashes of the 1,236 original files.

All 9,980 main trajectories and 103 timed pairs use the five first-party models (`gemini-3.8-flash`, `gpt-6-luna`, `gpt-6.2-sol`, `qwen3.8-flash`, `deepseek-flash`), while the auxiliary checker stress pool (`p0_2_checkers.json`) and physical controls (`r2_c_scale_oltp.json`, `r2_e_production_hazards.json`) retain SQL fixtures from earlier development models such as `qwen3.5-27b`, `glm-5.3-flash` and `gpt-5.4-mini` to preserve provenance.
