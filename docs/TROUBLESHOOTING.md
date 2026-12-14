# Troubleshooting

[Home](../README.md) · [Installation](INSTALLATION.md) · [Offline checks](REPRODUCIBILITY.md) · [Experiments](EXPERIMENTS.md)

## The quick start fails

| Symptom | What to check |
| --- | --- |
| `No module named 'yaml'` | Install `python -m pip install "PyYAML>=6.0"` in the interpreter that runs the verifier. Use `python -m pip --version` to locate it. |
| Syntax errors in third-party code | Use Python 3.10+ and [keep the virtual environment outside the checkout](INSTALLATION.md#choose-an-environment). The release check compiles Python sources under the repository root. |
| An inventory or digest mismatch | Check `git status --short`. Save local work and compare with a new checkout. Files added to the data directories, edited JSON, and recompressed archives can change the release inventory or its digests. |
| `--oltp-streams` is unrecognized | The original `v1.0-pvldb20` tag predates this option. Use the verifier from `main` with the original [release archives](REPRODUCIBILITY.md#verify-the-release-archives). |
| An archive digest differs | Download the original compressed asset again. Compare its filename and [SHA-256](SHA256SUMS). GitHub's source-code archive is a separate file. |
| An export fails on the output directory | Choose a new or empty directory for each export, including repeated examples. Keep previous outputs for comparison. |

## A figure fails its layout checks

Use the [figure requirements](../figures/requirements.txt) and verify which Matplotlib and font files the interpreter finds.

```sh
python -c "import matplotlib as m, matplotlib.font_manager as f; print(m.__version__); print(f.findfont('Arial', fallback_to_default=False))"
```

The original PDF renderer used Matplotlib 3.10.1. Version 3.11.2 can produce an overlap warning at the C2 label in Figure 2. Reinstall with `python -m pip install -r figures/requirements.txt` and rerun `python -B figures/plot_all.py`.

Install Arial with its bold and italic styles if the font lookup fails. If Matplotlib still uses an older font list, start a new process with `MPLCONFIGDIR` set to a fresh writable directory. Keep the built-in checks enabled. The offline score verifier runs independently of the figure renderer.

## A live run exits early

- **No PostgreSQL binaries.** Set `--pg-root` to the [build directory](INSTALLATION.md#build-postgresql-on-linux) containing `stock/` and, for MigObs, `observe/`. For timing, `--pg-bin` expects the absolute path to `stock/bin/`.
- **Oracle exit code 1.** Examine the last JSON record. The [verdict](INSTALLATION.md#read-the-verdict) distinguishes execution failure, a state difference and excess events. Exit code 2 points to an input, dependency or replay problem.
- **Custom inputs fail.** Start with `--dry-run`. Check file encoding, transaction boundaries and the [protocol](../src/oracle/protocol.py). A dry run loads files and prints hashes without parsing or executing SQL.
- **A timing pair fails before the first trial.** The published run excluded A022 because its fixture contained a foreign-key cycle. The 104 selected pairs therefore yielded 103 timed pairs and 618 trials. To test the environment first, use [A002](EXPERIMENTS.md#replay-the-oltp-design) on a dedicated, non-root Linux account.

## Results look different

Check the denominator first. Figure 4 uses 224 stress-set C3 positives for recall and 92 C2 cases across both cohorts for silent semantic failures. The repair evaluation distinguishes operations from model-operation pairs. The latency comparison uses the median of paired ratios. The [paper map](PAPER_MAPPING.md) links each result to its source and the [experiment guide](EXPERIMENTS.md) explains those choices.

When reporting a discrepancy, include the commit from `git rev-parse HEAD`, Python and PostgreSQL versions, the command and the first failing check. Remove credentials, private SQL and identifying data from logs.
