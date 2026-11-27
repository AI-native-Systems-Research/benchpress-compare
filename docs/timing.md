# Measure the transpile runtime ratio

`benchpress_timing` measures how long evolve takes to transpile compared with
baseline, as one number:

```
runtime ratio = evolve transpile time / baseline transpile time   (< 1: evolve is faster)
```

It is a separate mode. It does not change `benchpress-compare`, its scores, or
any run. It reuses the builds, circuits and targets of a run that
`benchpress-compare` has already prepared, and it only reads that run.
The design is in [design/runtime_ratio_timing_mode.md](../design/runtime_ratio_timing_mode.md).

## How it measures

| | |
| --- | --- |
| Pattern | Each **block** runs on one host and alternates baseline and evolve: **B E E B**, or **E B B E** for half of the repeats. Linear drift in host speed cancels exactly. |
| What is timed | Building the preset pass manager and `PassManager.run`, in CPU time; wall time is reported beside it. Python start-up, imports, metrics and validation are not timed. |
| Processes | One persistent Python per arm, warmed up, in the arm's own build environment. Each compile gets fresh circuit and target objects. |
| Same work | The output's N2/D2 must match across repeats and match the committed comparison result for the same circuit, seed and arm. Otherwise the block is rejected. |
| Circuits | By default the 44 `evolve` circuits, heavy-hex, level 2, the comparison's 3 seeds |
| Jobs | About 80 one-CPU LSF jobs of about 3 minutes; the slowest circuits (`bwt_n21`, `vqe_uccsd_n28`, `factor247_n15`) get a job per block |
| Headline | Family-weighted geometric mean of circuit ratios, with the same weights as the `evolve` score, plus a 95% bootstrap interval |

## Run it

You need a results root that `benchpress-compare` has prepared (FROZEN or
later) with the `evolve` or `full` profile. If you only have source trees,
prepare one first. This builds evolve and takes about 15–19 minutes:

```bash
uv run benchpress-compare prepare --profile evolve \
  --baseline ../qiskit-baseline --evolve ../qiskit-evolve \
  --corpus ../benchpress --store ./store --results-root ./results/cand-42 \
  --executor lsf --lsf-config lsf-site.toml --wait
```

Then measure. There is no time limit: every job runs until it finishes. The default profile usually takes about 15–25 minutes on LSF, set by the slowest block on the slowest host.

```bash
.venv/bin/python -m benchpress_timing run \
  --from-run ./results/cand-42 \
  --timing-root ./results/cand-42-timing \
  --executor lsf --lsf-config lsf-site.toml --wait
```

If no comparison run is live, `uv run python -m benchpress_timing ...` works
too. While a run is live, call `.venv/bin/python` directly, so `uv` does not
re-sync the environment that run is using.

| Command | What it does |
| --- | --- |
| `run` | Freezes the timing plan and measures. Run it again on the same root to continue. |
| `resume --timing-root R [--wait]` | Continues from the saved request |
| `status --timing-root R` | Run state and blocks finished |
| `result --timing-root R` | Prints `timing_result.json` |
| `report --timing-root R` | Rebuilds the reports offline |
| `cancel --timing-root R` | Cancels the controller and its jobs |
| `reference --from-run R` | Prints per-circuit reference seconds from a finished run (for `data/timing_profiles.json`) |

| `run` option | Meaning |
| --- | --- |
| `--from-run` | Prepared comparison results root; read-only |
| `--timing-root` | New, empty output directory |
| `--profile` | `evolve-hh-l2` (default), `small-hh-l2`, or `smoke` |
| `--aa` | A/A calibration: the baseline build in both slots. The ratio should be about 1.000. |
| `--executor local --workers N` | Runs on this machine, for development and smoke tests |
| `--replicates`, `--seeds`, `--job-target-seconds`, `--worker-memory-gb` | Override the profile; frozen into the plan |
| `--job-wall-cap-seconds`, `--compile-timeout-factor`, `--max-block-seconds` | Opt-in time limits, all off by default: a job time limit, a per-compile timeout (multiple of the reference time), and leaving out units with longer blocks |
| `--allow-missing` | Accept circuits that fail or are absent, and report a `reduced` ratio over the rest |
| `--plan-only` | Freeze and print the job layout without running |

Optional site settings go in a `[timing]` table in the LSF config:
`max_jobs` (default 150), `host_select` (for example to restrict jobs to one CPU
model), and `controller_wall_seconds`.

## Read the result

`<timing-root>/reports/`:

| File | Content |
| --- | --- |
| `timing.md` | Headline (CPU and wall), interval, coverage, by family, band, circuit, CPU model, block order and pinning, flagged and failed blocks |
| `timing_result.json` | `runtime_ratio`, `ci95`, `wall_ratio`, `total_time_ratio`, `state`, `explanation` |
| `timing_summary.json` | Every number behind the report |
| `blocks.csv`, `compiles.csv` | One row per block, and one per timed compile |

| `state` | Meaning |
| --- | --- |
| `ok` | Every circuit has at least one valid block |
| `reduced` | Some circuits were excluded (`--max-block-seconds`), absent from the source run, or failed with `--allow-missing`; weights are renormalized over the rest |
| `unavailable` | A circuit has no valid block. `partial_runtime_ratio` gives the ratio over the circuits that worked; read it with the failures. |

The **total-time ratio** answers a different question: how much longer a whole
evaluation takes. It is dominated by the slowest circuits.

The interval treats the circuit set as fixed and resamples blocks within each
circuit. With few blocks per circuit it can be narrower than the true run-to-run
spread, because each process carries its own small offset (about ±1% in local
A/A runs). Run `--aa` once on a new cluster or after a toolchain change to see
the noise floor.
