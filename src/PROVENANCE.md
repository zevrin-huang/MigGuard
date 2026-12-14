# Execution and release provenance

The offline verifier consumes released observations. Live execution additionally needs Linux, PostgreSQL 16.15, cluster roles, original evidence and tool installations. The artifact does not include a live inference service, credentials or cluster images. To inspect the shared flat modules from the artifact root use `python -B -c "import src, loop, zero_r_oracle, case_inputs"`. Importing `src` or `eval_harness` registers the source directories. The rewriters also need pglast 6.17. The ORM extraction paths require their original framework environments.

## Source identities

Digests below use SHA-256 over UTF-8 with LF line endings for individual Python files. Frozen tree digests include names and file digests in the execution environment. Standalone directories contain selected modules, so their tree digests differ.

| Component | Frozen SHA-256 | Release relationship |
| --- | --- | --- |
| Formal frame code, v2.4.2 | `ba269087c807c5f407c7bb691769c460a9e77c3e5ab6e83e1c0732391ebdb14c` | Catalog, protocol, score, seed, feedback, prompts and supporting evidence code |
| Phase 2 code, v2.4.2b | `0cebbd8ec0d6ececc10e6c991d63a09b666b7f9583dd1d2ea138db861d98c6b0` | MigOracle, MigRepair, sandbox and registration |
| `oracle/zero_r_oracle.py` | `052e110f48c890dab8998d1dc60a3f7e31108b95f69ef32ed6316ded32cc0fcc` | Identical LF digest |
| `repair/loop.py` | `9f1caa58cab33d1a2fee8df7e5a72179946f86a1d4ba473903499139c428eaee` | Public policy and interface names, release LF `6852fdba3bb6fb385f757ec468995fd40fda0ff3e1a565b83765f664252f3c5a` |
| `observers/stock_pg_observer_v2.py` | `9c365e832aca999c0c80aaf2a04c22b0ceebe0d91f31d8b4fb7a5a152923f34b` | Release LF `2f35bdf89436da5701b86830a836df3727d291d8a0b58a5929068a6fa58e73a2` |

**Paper-to-artifact identifiers.** MigGuard pairs the MigObs kernel observer or its optional zero-patch fallback MigObs-Lite with the MigOracle verifier. MigRepair combines AST-Rules (Stage 1, deterministic rewrites, `ast_rules_v2_*`) and Mech-LLM (Stage 2, iterative feedback, `migguard_repair`). MigObs-Lite uses `stock_pg_v2_*` and `stock_v2_*`. These frozen JSON keys and the frozen source filename `src/observers/stock_pg_observer_v2.py` retain their pre-rename identifiers for exact SHA-256 verification against the sealed archive.

The MigObs-Lite digest in R2-B and R2-D refers to the frozen file. The only change is the path to its predecessor in the module docstring. The executable Python ASTs match after removing that docstring. The verifier restores the original docstring path in memory and checks the frozen hash. The observer logic is behaviorally equivalent. No new database trials were run for this packaging check.

## Repair and replay interfaces

| Frozen execution role | Public arm |
| --- | --- |
| Plain first draft, K = 0 | `default` |
| Availability prompt and PostgreSQL errors | `zero_dt_prompt` |
| Prompt with protocol disclosure | `zero_dt_protocol` |
| Squawk with availability warnings | `squawk_k3` |
| Execution and catalog | `catalog_only` |
| Execution, catalog and Squawk | `catalog_squawk` |
| Mech-LLM with physical and semantic feedback | `migguard_repair` |

`migguard_repair_loop` retains the original ranking, strictly improving incumbent rule and ablation branches. Exported labels also replace embedded policy names in historical checker IDs. Historical loaders expect the public spellings. The release retains the pre-projection source receipts embedded in the results. The previous LF digests for the two checker projections were `4730f601d2bd0de093c28e61f6a153695cb192deb51a2b592b5e73ce02d16ecf` (P0-2) and `070ad68bffbbeb583bf3ae001e4271e1e07f5ab7dc3abe354d85cd513fb2f2ec` (R2-B).

`support/` contains the registration, schema reconstruction, replay, observation, catalog-fact, quota and fault helpers. It uses artifact-relative data roots and the public dev IDs. The registration guard defers frozen inventory checks to live holdout authorization. `provenance.source_snapshot()` inventories the public Python files and split lists by default. An explicit frozen root uses the original two registration files. The offline adapter retains response, mock and cached interfaces, with an abstract remote interface. The model, pipeline, frame, freeze, opportunity and pre-state modules expose just the definitions used here.

The boundary harness includes the checker dataset loader and Alembic extraction helpers. The OLTP harness combines P1-4 candidate selection, fixtures, trial, DDL and cluster helpers with the R2-C scale and concurrency code. `oltp_metrics.py` separates P1-4 metrics from checker metrics. The `phase2` helper retains prior-pair loading. The frozen firewall hashes describe the original execution dependencies.

## Corpus and archive construction

- Formal `F.json` SHA-256 was `b5e0b5ae7c5337b2af68dbc06945d3a10962c0ab035a73ecbccd9e0a0eb69939`. Each of the 1,005 evidence files matched its recorded digest. The census projects `operations.json` to per-ID operation, statement count and unique witness kinds.
- For Django, `schema_ddl` reconstructs `D.pre`. The SQL joins immediate and deferred original statements in order, with the original separator. Both D and R* matched the handoff digests. Pre-state SQL specifies the schema. Seed variant, keys and case tables are separate fields.
- For Alembic, the sealed 38-line `tasks.jsonl` digest was `109b0e4c2b114048fae7debe45bb0ed71e44823045b3a720335bc5ce102eadf1`. Pre-state SQL is the historical setup script. Native SQL retains the recorded transaction mode as metadata. References come from the operation-keyed R* map.
- Recompute `verification_sha256` after removing that field, using `json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")`. The release inventory hashes LF-normalized text and exact gzip bytes.
- The external JSONL asset joins the saved attempt SQL and online decisions to frozen scores by framework, model, public arm and operation. `best_by_budget` scores the incumbent at each budget. Terminal errors have no saved turns. Prompts, raw provider responses, ledgers and endpoint metadata are omitted. Treat generated SQL as untrusted input and use disposable databases for replay.
