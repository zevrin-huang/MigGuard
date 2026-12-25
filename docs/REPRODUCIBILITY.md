# Reproduce the results

[Home](../README.md) · [Installation](INSTALLATION.md) · [Paper map](PAPER_MAPPING.md) · [Troubleshooting](TROUBLESHOOTING.md)

Start with the checkout alone. Download an archive only if you want to inspect the saved attempts, reconstruct Figure 4 from individual inputs or verify the raw timing streams. All examples use the repository root as the working directory.

## Check the frozen results

```sh
python -m pip install "PyYAML>=6.0"
python -B verify_reproducibility.py
```

The [verifier](../verify_reproducibility.py) should finish with `PASS Green release checks`. It checks the hashes of 44 data files, validates the SQL triples, recomputes Django scores from operation-level records, checks transfer results, rebuilds both audit samples and bootstrap summaries, and verifies the first author's adjudication. It recomputes paired peak-write statistics from the 618 recorded trials and verifies the supplementary AST prescreen, counterbalanced Stage-1 OLTP replays, and 1,300-pair `Catalog + pgfence --snapshot` repair checks.

By default, the verifier checks the **inventory** of raw files against the trial list and the frozen recheck summary. The optional `--oltp-streams` flag checks the downloaded bytes for each stream. Both paths use saved measurements. [Run a new PostgreSQL trial](EXPERIMENTS.md#replay-the-oltp-design) to collect new timings.

## Regenerate the figures

Install Arial, including its bold and italic styles. The [requirements](../requirements.txt) select the Matplotlib version used for the paper. The plotting scripts use a non-interactive backend.

```sh
python -m pip install -r requirements.txt
python -B figures/plot_all.py
```

Expect six vector PDFs in `figures/output/` and six 300-dpi PNGs in `figures/output/preview/`. The final message begins with `PASS All six vector PDFs`. The checks cover font embedding, minimum text size, clipping, collisions and raster images. The [paper map](PAPER_MAPPING.md) matches each generated filename to its figure number.

On Windows, Python 3.12.12, Matplotlib 3.10.1, NumPy 2.5.5, fontTools 4.56.0 and PyMuPDF 1.25.4 reproduced all six original PDFs byte for byte with the same Arial fonts. Font subsetting can change PDF checksums across environments even when the text, vector paths and rendered previews agree.

## Verify the release archives

Download any of the following files from [v1.0-pvldb20](https://github.com/zevrin-huang/MigGuard/releases/tag/v1.0-pvldb20). Save the compressed files in a directory named `assets` next to the repository. The commands below use the verifier on `main`. The release tag preserves the original source snapshot.

| Direct download | Size | What the check covers |
| --- | ---: | --- |
| [Model trajectories](https://github.com/zevrin-huang/MigGuard/releases/download/v1.0-pvldb20/migguard_v1_trajectories_9980.tar.gz) | 1.51 MiB | 9,980 trajectories, registered scores and the [advisory sensitivity analysis](EXPERIMENTS.md#advisory-sensitivity) |
| [Figure 4 checker inputs](https://github.com/zevrin-huang/MigGuard/releases/download/v1.0-pvldb20/migguard_v1_checkers_1405_manifest.tar.gz) | 18.48 MiB | 1,405 scripts, options, cohort membership and [checker matrices](BENCHMARKS.md#figure-4-checker-inputs) |
| [OLTP request and lock streams](https://github.com/zevrin-huang/MigGuard/releases/download/v1.0-pvldb20/migguard_v1_oltp_raw_streams.tar.gz) | 137.61 MiB | Compressed archive digest and individual sizes and SHA-256 values of [1,236 streams](../results/green_oltp_raw_inventory_sha256.json) |

Pass one or more flags in a single invocation. Keep the archives compressed. The verifier reads them directly and checks the original digests.

```sh
python -B verify_reproducibility.py --trajectories ../assets/migguard_v1_trajectories_9980.tar.gz
python -B verify_reproducibility.py --checkers-manifest ../assets/migguard_v1_checkers_1405_manifest.tar.gz
python -B verify_reproducibility.py --oltp-streams ../assets/migguard_v1_oltp_raw_streams.tar.gz
```

Each flag runs the corresponding archive check and prints a `PASS` line (`--checkers-manifest` replaces the default manifest receipt check). The OLTP check streams roughly 1 GB of uncompressed data without writing those files to disk. For an independent checksum comparison, use [SHA256SUMS](SHA256SUMS) with `(cd ../assets && sha256sum -c ../MigGuard/docs/SHA256SUMS)` on Linux after downloading all three, or compare `Get-FileHash -Algorithm SHA256 ..\assets\*.tar.gz | Format-List` in PowerShell.

## Rebuild the blind audit

The [audit directory](../eval_harness/audits/) includes both blind SQL bundles, sampling keys, ratings, combined scores and author sign-off. These commands reconstruct and check the saved records without contacting a model or recording a new adjudication.

```sh
python -B eval_harness/audits/build_green_audits.py
python -B eval_harness/audits/score_green_3family_audit.py
python -B eval_harness/audits/record_green_signoff.py --dry-run
```

The two bundles contain 150 and 50 items. The scorer checks both 20,000-draw bootstrap samples. To save a separate copy of the reconstructed inputs and keys, add `--output ../rebuilt-audits` to the first command.

## Limits of reproduction

The public data support independent reanalysis and replay of the released SQL. Prompts, raw provider responses, credentials and some earlier dataset-construction archives are absent. See [source provenance](../src/PROVENANCE.md) for the hashing rules, source identities and omitted fields. Historical timing and model results describe the recorded runs. New hardware, server settings and model versions may produce different observations.
