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

## What it times

By default it times the same work the Full profile scores:

| | |
| --- | --- |
| Circuits | All 147 Full-profile circuits |
| Targets and levels | `square`, `heavy-hex` and `fake_torino`, each at L2 and L3: 882 cases |
| Seeds | The comparison's own 3 seeds per case, so the timed compiles are the scored compiles |
| Blocks | 2 per seed, one in each order: 6 per case, 5,292 in total |
| Jobs | About 1,000 one-CPU LSF jobs. Short blocks are packed into jobs of about 3 minutes; a block longer than that gets a job of its own |
| Weights | The Full profile's weights. The 5 structural duplicates are timed but carry no weight, as in the Full score |
| Wall time | About 1 hour on LSF, set by the slowest block (`bwt_n37` at L3). One block on an overloaded host can stretch a run past 2 hours. |

## How it measures

| | |
| --- | --- |
| Pattern | Each **block** runs on one host and alternates baseline and evolve: **B E E B**, or **E B B E**. Linear drift in host speed cancels exactly. |
| What is timed | Building the preset pass manager and `PassManager.run`, in CPU time; wall time is reported beside it. Python start-up, imports, metrics and validation are not timed. |
| Processes | One persistent Python per arm, warmed up, in the arm's own build environment. Each compile gets fresh circuit and target objects. |
| Same work | The output's N2/D2 must match across repeats and match the committed comparison result for the same case, seed and arm. Otherwise the block is rejected. A different output circuit with the same N2/D2 is kept and listed in the report. |
| Case ratio | Geometric mean of the block ratios of one circuit on one target at one level |
| Headline | Weighted geometric mean of the case ratios, plus a 95% bootstrap interval |

## Why the result is balanced

| Balance | How it is guaranteed |
| --- | --- |
| Block order | Every case and seed runs once as B E E B and once as E B B E, in two different jobs. The plan is rejected at freeze if any unit lacks an order. |
| Same effort everywhere | Every case gets the same 6 blocks, whatever its target, level or family. |
| Weights | Each family counts 1/8, each target class 1/3 and each level 1/2, exactly as in the N2/D2 score. The freeze audits the exact fractions. |
| Same schedule for every candidate | Cycles and job packing come from a checked-in table of reference times, not from the run being measured. Two candidates get the identical plan. |
| Checked after the run | The report's **Balance** section shows valid blocks per order, the cases left uneven by failures, and the measured order effect, which should be 1.000. |

## Run it

You need a results root that `benchpress-compare` has prepared (FROZEN or
later) with the `full` profile. A finished full run works, and so does a
prepare-only one:

```bash
uv run benchpress-compare prepare --profile full \
  --baseline ../qiskit-baseline --evolve ../qiskit-evolve \
  --corpus ../benchpress --store ./store --results-root ./results/cand-42 \
  --executor lsf --lsf-config lsf-site.toml --wait
```

Then measure. There is no time limit: every job runs until it finishes.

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
| `report --timing-root R` | Rebuilds the reports and charts offline |
| `compare --timing-root A --against B` | Compares two finished runs slice by slice |
| `cancel --timing-root R` | Cancels the controller and its jobs |
| `reference --from-run R` | Prints reference seconds for every target and level (for `data/timing_profiles.json`) |

| `run` option | Meaning |
| --- | --- |
| `--from-run` | Prepared comparison results root; read-only |
| `--timing-root` | New, empty output directory |
| `--profile` | See the table below |
| `--aa` | A/A calibration: the baseline build in both slots. The ratio should be about 1.000. |
| `--executor local --workers N` | Runs on this machine, for development and smoke tests |
| `--replicates`, `--seeds`, `--job-target-seconds`, `--worker-memory-gb` | Override the profile; frozen into the plan. `--replicates` must be even. |
| `--job-wall-cap-seconds`, `--compile-timeout-factor`, `--max-block-seconds` | Opt-in time limits, all off by default |
| `--allow-missing` | Accept circuits that fail or are absent, and report a `reduced` ratio over the rest |
| `--plan-only` | Freeze and print the job layout and balance without running |

| Profile | Circuits | Targets × levels | Blocks | Use |
| --- | ---: | --- | ---: | --- |
| `full` (default) | 147 | 3 × 2 | 5,292 | The runtime companion of a Full comparison |
| `evolve-hh-l2` | 44 | heavy-hex, L2 | 480 | About 20 minutes; the earlier default |
| `small-hh-l2` | 22 | heavy-hex, L2 | about 250 | Quick check |
| `smoke-full` | 3 | 3 × 2 | 36 | Wiring test of every target and level |
| `smoke` | 3 | heavy-hex, L2 | 6 | Wiring test |

Optional site settings go in a `[timing]` table in the LSF config:
`max_jobs` (default 150), `host_select` (for example to restrict jobs to one CPU
model), and `controller_wall_seconds`.

## Read the result

`<timing-root>/reports/`:

| File | Content |
| --- | --- |
| `timing.md` | Headline (CPU and wall), the slice chart, the ratio by slice, balance, coverage, every circuit, CPU model, block order, failed blocks |
| `charts/slice_change.svg`, `.png` | Change in CPU time for the whole benchmark and for each level, target class, width band and family, with 95% intervals. Wall time is in the tables of `timing.md`, not in the chart. |
| `timing_result.json` | `runtime_ratio`, `ci95`, `wall_ratio`, `total_time_ratio`, `state`, and the ratio of every slice |
| `timing_summary.json` | Every number behind the report |
| `cases.csv`, `blocks.csv`, `compiles.csv` | One row per case, per block, and per timed compile |

The chart reads like the comparison report's "Change by slice": percent
change against baseline, negative is better, blue is faster and red is slower.
The whisker on each bar is its 95% interval.

| `state` | Meaning |
| --- | --- |
| `ok` | Every weighted case has at least one valid block |
| `reduced` | Some cases were excluded (`--max-block-seconds`), absent from the source run, or failed with `--allow-missing`; weights are renormalized over the rest |
| `unavailable` | A weighted case has no valid block. `partial_runtime_ratio` gives the ratio over the cases that worked; read it with the failures. |

The **total-time ratio** answers a different question: how much longer a whole
evaluation takes. It is dominated by the slowest circuits.

The interval treats the cases as fixed and resamples blocks within each case.
A few circuits take a different amount of time in each process, with the same
output; the interval of such a circuit is wide, and more blocks narrow it.
Run `--aa` once on a new cluster or after a toolchain change to see the noise
floor.

## Compare two candidates

Two timing runs made from the same baseline build compare directly:

```bash
.venv/bin/python -m benchpress_timing compare \
  --timing-root ./results/timing-new --against ./results/timing-old
```

It writes `compare.md`, `compare.json`, `circuits.csv` and
`charts/slice_compare.svg` (and `.png`) under
`<timing-root>/reports/compare/<name of --against>/`, or under `--output`.

| Column | Meaning |
| --- | --- |
| A, B | Each run's runtime ratio against the shared baseline |
| A against B | A divided by B. The baseline cancels, so this is the transpile time of A's evolve build relative to B's. Below 1 means A is faster. |
| 95% CI | Blocks resampled within each case, independently in each run |

The report repeats the comparison for every slice, lists the circuits that
differ most, and checks that both runs used the same cases, weights, baseline
build and schedule. Its same-CPU table recomputes the result from blocks that
ran on one CPU model in both runs, to show the difference does not come from
where the jobs landed.
