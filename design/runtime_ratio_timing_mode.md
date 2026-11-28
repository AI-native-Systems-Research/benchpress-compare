# Runtime-ratio timing mode: plan

Prepared 2026-11-27. **Status: implemented** in `src/benchpress_timing/` (user guide: [docs/timing.md](../docs/timing.md)). Where the implementation differs from the original plan, §13 says so. §14 describes the later move to the Full profile's circuits, which replaces the default circuit set, schedule and report of §5 and §6.

## 1. Goal

Add a separate **timing mode** that measures how long evolve takes to transpile
compared with baseline, as one ratio:

```
runtime ratio = evolve transpile time / baseline transpile time   (< 1: evolve is faster)
```

It follows the same convention as the N2/D2 scores: evolve divided by baseline,
lower is better.

| Requirement | How the plan meets it |
| --- | --- |
| ABBA pattern | Each measurement **block** runs on one host and alternates **B E E B** (baseline, evolve, evolve, baseline), repeated as cycles. Half of the replicates use the mirror order **E B B E**. |
| Small jobs | Short blocks are packed into jobs of about **3 minutes**. A long block runs alone in its own job. The longest job is about 11 minutes. |
| Variety of circuits | By default, the 44 `evolve`-profile circuits: all 8 families and all S/M/L bands, on `heavy-hex` at L2. |
| Runs in parallel, about 20 minutes | About 80 one-CPU LSF jobs, all submitted in one wave. The run takes about 15–18 minutes end to end when it reuses an already prepared results root (§7). |
| Existing code and logic unchanged | Only new files are added. No file under `src/benchpress_compare/`, `data/`, `pyproject.toml` or `uv.lock` is edited (§9). |

### Non-goals

- The timing mode does not change N2/D2 scoring, admission or the existing reports.
- It does not build Qiskit. It reuses builds from a prepared run (§8).
- It gives no pass/fail threshold, only the ratio, a confidence interval and diagnostics.

## 2. Why the existing receipts cannot answer this

The comparison run already records time (`receipt.resources.elapsed_seconds`, and
the per-pass `seconds` in `diagnostics.json`). These numbers do not give a
trustworthy ratio:

| Problem in existing data | Effect | Timing-mode fix |
| --- | --- | --- |
| Baseline and evolve observations run in different LSF jobs, often on different hosts and at different times. | Differences between CPU models and host load go straight into the ratio. | Both arms run in the **same job** on the **same host**, interleaved ABBA. |
| `elapsed_seconds` includes interpreter start, `import qiskit`, fixture loading, metrics, validation and artifact writes. In `results/full-block-pairs`, this overhead has a median of **2.1 s** (p90 8.6 s), while 613 of 878 cases compile in **under 1 s**. | Fixed overhead hides the compile time. | Only the transpile call is timed (§4.1). |
| The adapter's instrumentation runs inside the timed region: a callback on every pass, wrappers around native SABRE calls, and export of the initialization circuit. | It adds Python work to both arms, but not necessarily in the same proportion. | The timing path calls the preset pass manager **without** callback or instrumentation. |
| Baseline results can be cache hits from the store, measured in another run. | The two arms are measured at different times and under different conditions. | Both arms are always measured in the same block. |

As an example, the median instrumented pass time in `results/full-block-pairs`
(heavy-hex L2) is 0.63 s on baseline and 2.45 s on evolve for
`H/ham_enc_gray_dvalues_4-4-4-4-4-4-4`. That difference could be real, or it could
come from the hosts. This mode is built to tell the two apart.

## 3. Measurement unit and terminology

| Term | Meaning |
| --- | --- |
| **Case** | One circuit × target × level, taken from a frozen plan (default: heavy-hex, L2). |
| **Unit** | A case plus one comparison seed. The seeds are the case's own `case["seeds"]`, so the compiles timed here are the same compiles that N2/D2 measured. |
| **Compile** | `preset(target, level, seed)` followed by `manager.run(circuit)`, timed. |
| **Cycle** | Four compiles of one unit in order: B E E B, or E B B E for mirrored blocks. |
| **Block** | `c` consecutive cycles of one unit inside one job, plus warm-up. It yields one ratio. |
| **Replicate** | The same unit measured again in another block, in **another job**, so usually on another host. Half of the replicates are mirrored. |
| **Timing job** | One LSF job holding a sequence of blocks for different units, with one warm server per arm. |

## 4. Inside a timing job

```mermaid
flowchart LR
    S["Job supervisor<br/>(harness env, no Qiskit)"] -- JSON lines --> B["Baseline server<br/>baseline venv python"]
    S -- JSON lines --> E["Evolve server<br/>evolve venv python"]
    S --> R["job receipt.json<br/>raw per-compile times"]
```

1. The supervisor starts **two persistent arm servers**: the baseline and evolve
   venv Pythons from the frozen build manifests. When LSF binds the job to a
   core (`LSB_BIND_CPU_LIST`), or the job's affinity is a single CPU, both
   servers are pinned to that CPU. Otherwise they stay unpinned (§13).
   Only one server works at a time. The other waits on its input pipe and uses
   no CPU, so the job asks LSF for 1 slot.
2. Each server starts up the way the comparison worker does. It reuses the thread
   environment from `benchpress_compare.worker._environment` (one native
   thread, `QISKIT_PARALLEL=FALSE`) and the build attestation from
   `_attest_runtime`. Both are imported **read-only** from the harness wheel
   already installed in each venv.
3. **Job warm-up**: each server compiles a small fixed warm-up circuit once. This
   pays one-time costs, such as lazy imports, plugin entry-point discovery and
   native module start-up, before any timing.
4. For each block, in the frozen order:
   - The supervisor sends a `load` command. Both servers read the fixture and
     target JSON and check their hashes against the plan.
   - **Block warm-up**: for units whose reference time is at most 10 s, each arm
     runs one untimed compile of the same unit.
   - The supervisor then runs `c` cycles, sending one `compile` per letter. For
     B E E B, that is baseline, evolve, evolve, baseline, each one compile.
5. The supervisor writes `receipt.json` with every raw timing, host facts and the
   block status, then shuts the servers down.

### 4.1 What one `compile` measures

| Step | Timed? |
| --- | --- |
| Build a fresh `QuantumCircuit` (`import_circuit`) and a fresh `Target` (`import_target`) from the cached JSON | No. A fresh object each time means no caches carry over from the previous compile. |
| `gc.collect()` | No. Each compile starts with the same garbage-collector state. The collector stays enabled while timing, because allocation behaviour is part of the cost. |
| `preset(target, level, seed)`: `generate_preset_pass_manager` with the adapter's SABRE trial settings (20/20/20) | Yes, recorded as `t_pm` |
| `manager.run(circuit)`, with no callback | Yes, recorded as `t_run` |
| `export_circuit` → `measure` → N2/D2 and output structural hash, on the first timed compile of each arm only | No |

`preset` is imported from `benchpress_compare.worker.adapter` in each venv, so
the pass-manager configuration is exactly the one the comparison used.

For each compile the server records the following values. The headline uses
**CPU time** (`process_time_ns`) of `t_pm + t_run`.

| Field | Source |
| --- | --- |
| `wall_ns` | `perf_counter_ns` |
| `cpu_ns` | `process_time_ns` (user + sys) |
| `ctx_involuntary`, `ctx_voluntary`, `minor_faults`, `major_faults` | `getrusage(RUSAGE_SELF)` deltas |
| `rss_after` | psutil |

Why CPU time comes first: LSF hosts are shared, and wall time also counts time
the process spent descheduled. Workers are pinned to one native thread, so CPU
time and wall time should agree. A compile where `wall/cpu > 1.15` is flagged
as contended. The report shows the wall-time ratio as a second result next to
the CPU ratio. If evolve ever adds intra-process threads, CPU time would
overstate its cost; the `wall/cpu` diagnostic exposes that.

### 4.2 Work-identity check

The timed output's N2, D2 and structural hash must:

1. be identical across all timed compiles of the same arm and unit (determinism);
   and
2. when the source run has a committed observation for the same case, seed and
   arm, match its N2/D2.

A mismatch marks the block `WORK_MISMATCH`, which means a different compile was
timed. The block is excluded from the ratio and listed in the report.

### 4.3 Server protocol (JSON lines)

The protocol runs over stdin and stdout. The server first sets the real stdout
aside for the protocol and points `sys.stdout` at stderr, so a library `print`
cannot corrupt the protocol stream.

| Request | Response |
| --- | --- |
| `{"op":"hello"}` | runtime facts: Python, Qiskit version and origin, attestation, CPU affinity |
| `{"op":"warmup"}` | timings of the fixed warm-up compile |
| `{"op":"load","fixture_path","fixture_hash","target_path","target_hash"}` | `ok` or an error |
| `{"op":"compile","level","seed","warm":bool,"measure":bool}` | `{t_pm, t_run, wall_ns, cpu_ns, rusage, N2?, D2?, output_hash?}` or `{"error", "traceback"}` |
| `{"op":"exit"}` | none |

## 5. Default circuit set and schedule

### 5.1 Timing profile

Timing profiles live in a **new** file, `data/timing_profiles.json`.
`data/profiles.json` is part of the coordinator hash, so it is not touched.

| Profile | Circuits | Target / level | Seeds | Use |
| --- | --- | --- | --- | --- |
| `evolve-hh-l2` (default) | the 44 `evolve` circuits | heavy-hex / 2 | 3 comparison seeds | runtime companion to the `evolve` fitness signal |
| `small-hh-l2` | the 22 `small` circuits | heavy-hex / 2 | 3 | quick check, about 8 min |
| `smoke` | 3 fast circuits from 3 families | heavy-hex / 2 | 1 | CI and wiring tests |

### 5.2 Repetition rules

Every rule below uses a reference time per unit, `t_ref = max(baseline, evolve)`,
in seconds per compile. The reference comes from the first source that has it:

1. the source run's own committed observations: the median pass time of that
   case, per arm;
2. the checked-in `reference_seconds` in the timing profile, taken from the
   `results/full-block-pairs` heavy-hex L2 medians; or
3. a conservative default of 30 s.

The resulting schedule is **frozen into the timing plan**. Nothing adapts at run
time, so the same plan always runs the same work.

| Rule | Value |
| --- | --- |
| Cycles per block `c` | `clamp(ceil(8 s / (2·t_B + 2·t_E)), 1, 50)`: at least about 8 s of timed work per block |
| Block warm-up | one untimed compile per arm when `t_ref ≤ 10 s` |
| Replicates per seed | 4 when `t_ref < 10 s`, otherwise 2 |
| Order | Replicates alternate B E E B / E B B E. The starting order comes from a hash of `(case_id, seed)`, as `observations_for` does for arm order. |
| Different hosts | Two replicates of the same unit are never placed in the same job. |

### 5.3 Per-circuit schedule (default profile)

The first two columns are median **instrumented** pass seconds from
`results/full-block-pairs`, heavy-hex L2, per compile. They are planning
estimates, not results. The estimated block time includes about 20 % for
untimed object rebuilding.

| Fam | Circuit | Base s | Evolve s | Cycles | Reps/seed | Blocks | Est. block s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| F1 | `Q/medium/factor247_n15` | 67.96 | 115.37 | 1 | 2 | 6 | 440 |
| F1 | `Q/medium/qf21_n15` | 0.03 | 0.04 | 50 | 4 | 12 | 19 |
| F1 | `Q/medium/qft_n18` | 0.09 | 0.12 | 19 | 4 | 12 | 14 |
| F1 | `Q/large/qft_n63` | 0.87 | 1.09 | 3 | 4 | 12 | 17 |
| F1 | `S/test_QFT_100_transpile` | 2.09 | 2.85 | 1 | 4 | 12 | 18 |
| F2 | `Q/medium/multiplier_n15` | 0.08 | 0.13 | 20 | 4 | 12 | 14 |
| F2 | `F/qcla_com_7.qasm` | 0.07 | 0.09 | 25 | 4 | 12 | 15 |
| F2 | `F/gf2^10_mult.qasm` | 0.25 | 0.31 | 8 | 4 | 12 | 13 |
| F2 | `Q/large/adder_n64` | 0.16 | 0.21 | 11 | 4 | 12 | 12 |
| F2 | `F/gf2^32_mult.qasm` | 4.00 | 4.49 | 1 | 4 | 12 | 31 |
| F2 | `Q/large/adder_n118` | 0.51 | 0.87 | 3 | 4 | 12 | 12 |
| F3 | `F/hwb10.qasm` | 18.10 | 30.97 | 1 | 2 | 6 | 118 |
| F3 | `F/ham15-med.qasm` | 0.18 | 0.29 | 9 | 4 | 12 | 13 |
| F3 | `F/barenco_tof_10.qasm` | 0.04 | 0.07 | 35 | 4 | 12 | 17 |
| F3 | `Q/large/swap_test_n41` | 0.08 | 0.12 | 20 | 4 | 12 | 14 |
| F3 | `S/test_BV_100_transpile` | 0.16 | 0.18 | 12 | 4 | 12 | 12 |
| F3 | `Q/large/knn_129` | 0.75 | 0.65 | 3 | 4 | 12 | 12 |
| F4 | `Q/large/dnn_n33` | 0.10 | 0.15 | 16 | 4 | 12 | 13 |
| F4 | `Q/large/qugan_n39` | 0.13 | 0.18 | 14 | 4 | 12 | 13 |
| F4 | `Q/large/dnn_n51` | 0.16 | 0.22 | 11 | 4 | 12 | 13 |
| F4 | `S/test_circSU2_89_transpile` | 4.59 | 4.69 | 1 | 4 | 12 | 34 |
| F4 | `Q/large/qugan_n111` | 0.41 | 0.57 | 5 | 4 | 12 | 14 |
| F5 | `H/ham_complbipart-n-10_a-5_b-5` | 0.03 | 0.06 | 45 | 4 | 12 | 19 |
| F5 | `Q/medium/sat_n11` | 0.06 | 0.10 | 26 | 4 | 12 | 15 |
| F5 | `H/ham_reg-5_n-10_rinst-07` | 0.66 | 1.19 | 3 | 4 | 12 | 16 |
| F5 | `H/ham_gnp-k_5_n-90_rinst-02` | 2.29 | 4.05 | 1 | 4 | 12 | 23 |
| F5 | `H/ham_tsp_prob-pr76_Ncity-10_enc-unary` | 0.84 | 1.08 | 3 | 4 | 12 | 17 |
| F5 | `S/test_QAOA_100_transpile` | 1.71 | 2.23 | 2 | 4 | 12 | 24 |
| F6 | `H/ham_bh_graph-1D-grid-pbc-qubitnodes_Lx-4_U-40_enc-gray_d-8` | 0.63 | 1.24 | 3 | 4 | 12 | 16 |
| F6 | `Q/medium/bwt_n21` | 129.02 | 144.20 | 1 | 2 | 6 | 656 |
| F6 | `H/ham_bh_graph-2D-triag-nonpbc-qubitnodes_Lx-3_Ly-5_U-30_enc-gray_d-4` | 0.47 | 1.19 | 3 | 4 | 12 | 15 |
| F6 | `H/ham_bh_graph-1D-grid-nonpbc-qubitnodes_Lx-12_U-40_enc-unary_d-4` | 0.48 | 1.10 | 3 | 4 | 12 | 14 |
| F6 | `H/ham_graph-2D-triag-pbc-qubitnodes_Lx-13_Ly-13_h-0.1` | 0.34 | 0.44 | 6 | 4 | 12 | 13 |
| F6 | `H/ham_fh-graph-1D-grid-pbc-qubitnodes_Lx-50_U-2_enc-jw` | 0.31 | 0.47 | 6 | 4 | 12 | 13 |
| F7 | `Q/small/vqe_uccsd_n8` | 1.58 | 2.09 | 2 | 4 | 12 | 22 |
| F7 | `Q/medium/gcm_h6` | 0.19 | 0.26 | 9 | 4 | 12 | 12 |
| F7 | `H/ham_enc_gray_dvalues_4-4-4-4-4-4-4` | 0.63 | 2.45 | 2 | 4 | 12 | 19 |
| F7 | `H/ham_ham_JW14` | 1.14 | 3.18 | 1 | 4 | 12 | 16 |
| F7 | `H/ham_ham_JW-18` | 5.58 | 13.89 | 1 | 2 | 6 | 47 |
| F7 | `Q/large/vqe_uccsd_n28` | 68.50 | 120.58 | 1 | 2 | 6 | 454 |
| F8 | `Q/large/32` | 1.10 | 1.27 | 2 | 4 | 12 | 15 |
| F8 | `Q/large/100` | 34.91 | 37.74 | 1 | 2 | 6 | 175 |
| F8 | `S/test_QV_100_transpile` | 35.88 | 39.85 | 1 | 2 | 6 | 182 |
| F8 | `S/test_clifford_100_transpile` | 9.38 | 15.97 | 1 | 2 | 6 | 61 |

That is about **480 blocks** and roughly **330 CPU-minutes**.

### 5.4 Packing blocks into jobs

1. A block whose estimate is larger than `job_target_seconds` (default **180 s**)
   gets a job of its own.
2. The remaining blocks are packed first-fit-decreasing into jobs of at most
   `job_target_seconds`. Two blocks of the same unit never share a job, and
   blocks inside a job run in a deterministic hash order, which mixes circuits.
3. Jobs have **no time limit of their own** and run until they finish. LSF
   gets the site's maximum (`job_wall_seconds`). `--job-wall-cap-seconds`
   opts back in to `min(cap, 2 × estimate + 120 s)`.
4. Each job asks for 1 slot and `2 × worker_memory_gb + headroom` (default
   2 × 4 GB + 1 GB). The largest default circuit peaks at about 2.5 GB per arm.

For the default profile this gives about **80 jobs**, all of which fit in one
dispatch wave (site `max_jobs` = 300). The median job is about 3 min; the
longest is the `bwt_n21` block at about 11 min.

### 5.5 Time budget (LSF, reusing a prepared root)

| Phase | Expected |
| --- | --- |
| Controller job starts; freeze the timing plan (read and verify the source plan, builds and fixtures; schedule) | about 1–2 min |
| Submit about 80 jobs with 16 submit threads | < 1 min |
| Queue pending | 0–3 min, depending on the cluster |
| Longest job (`bwt_n21` block) | about 11 min |
| Collect receipts and write the report | about 1 min |
| **Total** | **about 15–18 min** |

If the queue is busy, `--max-block-seconds` (opt-in, no default) leaves out any unit
whose estimated block is longer than that. Left-out units are listed in the
report, and the run is labelled as a reduced design (§6).

## 6. Statistics and report

For block `k`, with `c` cycles, `B_k` and `E_k` are the sums of the primary time
over every timed compile of each arm in the block (`2c` compiles per arm):

| Quantity | Definition |
| --- | --- |
| Block ratio | `r_k = E_k / B_k`, log ratio `l_k = ln r_k`. ABBA cancels any linear drift in host speed within the block exactly. |
| Within-block drift | `d_k = (B_second − B_first) / B_first`, comparing the two baseline positions of each cycle. A block with `|d_k| > 10 %` is flagged but kept. |
| Circuit ratio | `R_i = exp(mean of l_k over all blocks of circuit i)` |
| **Headline ratio** | `R = exp(Σ_i w_i · ln R_i)`, where `w_i` are the profile's weights from `benchpress_compare.weights.allocate_weights` (imported read-only). Each family gets 1/8, as in the N2/D2 headline. |
| Unweighted ratio | geometric mean of `R_i` over the circuits |
| Total-time ratio | `Σ_i mean E / Σ_i mean B` per compile. This answers "how much longer does a whole fitness evaluation take" and is dominated by the slow circuits. |
| 95 % CI | Bootstrap with 2,000 draws and a fixed seed. Blocks are resampled within each circuit; the circuit set is fixed, because it is the design, not a sample. |

The report breaks the ratio down by family, band, circuit, CPU model (from
`/proc/cpuinfo`), order (B E E B vs E B B E), and `t_pm` vs `t_run`. The order
breakdown checks for position effects.

**Exclusions:** a block counts only if every compile in it succeeded and the
work-identity check passed. A circuit with no valid block has no `R_i`. The
headline then has no value, unless `--allow-missing` was set at freeze time; in
that case weights are renormalized over the measured circuits and the result is
labelled `reduced`. The run never silently redistributes weight.

### 6.1 Outputs (`<timing-root>/reports/`)

| File | Content |
| --- | --- |
| `timing.md` | headline (CPU and wall), CI, coverage, breakdown tables, flagged blocks, excluded circuits |
| `timing_summary.json` | the authoritative model behind every number |
| `timing_result.json` | small machine-readable result: `{"runtime_ratio", "ci95": [lo, hi], "wall_ratio", "total_time_ratio", "state", "explanation"}`, with `state` one of `ok`, `reduced`, `unavailable` |
| `blocks.csv` | one row per block |
| `compiles.csv` | one row per timed compile (raw) |

## 7. Command-line workflow

There is **no new subcommand** in `benchpress-compare`. The mode has its own
module entry point:

```bash
# Normal use: reuse the builds, fixtures and targets of a prepared or finished run.
uv run python -m benchpress_timing run \
  --from-run ./results/evolve-candidate-42 \
  --timing-root ./results/evolve-candidate-42-timing \
  --profile evolve-hh-l2 \
  --executor lsf --lsf-config lsf-site.toml --wait

uv run python -m benchpress_timing status  --timing-root ...
uv run python -m benchpress_timing report  --timing-root ...   # rebuild offline
uv run python -m benchpress_timing cancel  --timing-root ...
uv run python -m benchpress_timing result  --timing-root ...   # prints timing_result.json
```

| Option | Meaning |
| --- | --- |
| `--from-run` | A results root whose `plan.json` is **FROZEN or later**: `evolve`, or `full` (its heavy-hex L2 cases). It is opened **read-only** and is never leased or written. |
| `--timing-root` | New, empty output directory. It must not be inside the source run. |
| `--aa` | A/A calibration: both servers use the **baseline** build. Expected ratio 1.0; measures the noise floor. |
| `--profile` | timing profile (§5.1) |
| `--replicates`, `--job-target-seconds`, `--max-block-seconds`, `--allow-missing` | override the profile defaults; frozen into the timing plan |
| `--executor local` | development and smoke tests only: jobs run as local process groups |

If you have only source trees and no prepared run, first run the existing
command, unchanged:
`benchpress-compare prepare --profile evolve ... --results-root R`. Then use
`--from-run R`. Preparation builds evolve, which takes about 14–19 minutes.
That time comes on top of the 20-minute measurement target.

The timing plan (`timing-plan.json` and `timing-plan.sha256`) records the
following. `status`, `report` and resume verify all of them.

- the source plan hash
- the build ids, env Python paths and manifest hashes
- the fixture and target hashes
- the profile
- the frozen schedule: blocks, orders and jobs
- the hash of the timing code

## 8. Execution on LSF

The timing mode reuses existing building blocks read-only. It does not reuse
the comparison `ExecutionEngine`, whose spec, receipt and journal contract is
specific to observations.

| Concern | Approach |
| --- | --- |
| Controller | A small LSF controller job, submitted the same way as `controller.submit_controller` but by timing code: `python -m benchpress_timing _controller`. `--wait` follows it from the client. |
| Submit / poll | `benchpress_compare.executors.lsf.LSFExecutor` (`submit`, `poll_many`, `cancel`) with a `SiteConfig` read from the same `lsf-site.toml`. Timing-specific limits go in a new optional `[timing]` table: `max_jobs`, `job_target_seconds`, `job_wall_cap_seconds`, `worker_memory_gb`, `host_select`. The existing reader only looks at `[lsf]`, so it ignores this table. |
| Job names | `bpt-<timing-root-hash8>-<job#>`, so they never collide with comparison jobs (`bpc-…`) |
| Concurrency | All jobs at once, up to `[timing].max_jobs` (default 150) |
| State | `jobs/<n>/{spec.json, job.json, receipt.json, stdout.log, stderr.log}` plus `state/status.json`. A job with a verified receipt is final. On resume, a job whose scheduler state is terminal and that has no receipt is resubmitted once, as an infrastructure failure. If the scheduler state is uncertain, the run stops with `NEEDS_RECONCILIATION`, as the main mode does. |
| Host homogeneity | Optional `[timing].host_select` (for example a CPU model) restricts jobs to one host type. By default it is off, and the report breaks results down by CPU model. |

### 8.1 Failure handling inside a job

| Event | Effect |
| --- | --- |
| A compile raises an error | The block is `COMPILER_FAILED`. If evolve failed and baseline did not, the report lists it as an evolve failure, the same rule as N2/D2. Later blocks continue. |
| A compile exceeds `max(f × t_ref, 60 s)`, only when `--compile-timeout-factor f` is set (no compile timeout by default) | The supervisor kills both servers and marks the block `TIMEOUT`. It restarts the servers, warms them up again and continues. |
| A server's RSS exceeds its budget (sampled every 0.1 s, as in the local executor) | Same as a timeout, with status `RESOURCE_LIMIT` |
| Attestation fails at `hello` | The job is `HARNESS_FAILED` and the controller stops the run. |
| The job is killed by LSF (`TERM_RUNLIMIT`, `TERM_MEMLIMIT`) | Finished blocks are kept: the supervisor appends each block result to `blocks.jsonl` with fsync. Unfinished blocks are `RESOURCE_LIMIT`. |

## 9. Code layout and the no-change guarantee

### 9.1 New files only

| Path | Role |
| --- | --- |
| `src/benchpress_timing/__init__.py`, `__main__.py`, `cli.py` | entry point and commands |
| `src/benchpress_timing/source.py` | open and verify the `--from-run` root read-only; select cases; load reference times |
| `src/benchpress_timing/schedule.py` | units → blocks → orders → jobs; freeze `timing-plan.json` |
| `src/benchpress_timing/controller.py` | LSF and local dispatch, polling, collection, resume |
| `src/benchpress_timing/supervisor.py` | in-job ABBA driver (runs in the harness env; does not import Qiskit) |
| `src/benchpress_timing/arm_server.py` | per-arm compile server. It runs **by file path** with each venv's Python (`python -I …/arm_server.py`) and imports only the harness modules already installed in that venv. |
| `src/benchpress_timing/stats.py`, `report.py` | §6 statistics and outputs |
| `data/timing_profiles.json` | timing profiles and reference seconds |
| `src/benchpress_timing/common.py` | shared constants, code hash, status file |
| `tests/timing/test_timing_*.py` | §10 |
| `docs/timing.md` | user guide, linked from the README once the mode is accepted |

### 9.2 Why this placement keeps existing behaviour unchanged

| Existing mechanism | Why it stays unaffected |
| --- | --- |
| `identity.harness_identity()` hashes every `*.py` under `src/benchpress_compare/`, plus `profiles.json` and the catalogue. | Nothing is added there. `benchpress_timing` is a sibling package, and `profiles.json` is untouched, so coordinator hashes stay the same and live or frozen runs can still resume. |
| The harness wheel's hash is part of the baseline build key in the store. | `pyproject.toml` (packages, scripts) is not edited, so the wheel bytes stay the same and there is **no baseline rebuild**. `benchpress_timing` is importable in the project env through the existing editable `src/` path entry. It is never installed into arm venvs. |
| Arm venvs and their attestation | The venvs are not modified. The server script runs from outside them, and attestation still checks the installed dependency inventory. |
| The source results root | It is read-only: `verify_plan(check_harness=False)` and `read_results` are both read-only, and no lease is taken. Timing writes only under `--timing-root`. |
| A concurrent comparison run | Separate job names, a separate root and a separate `[timing].max_jobs` budget. Its jobs do compete for cluster slots (see §12). |

The timing package imports these read-only from `benchpress_compare`:
`identity` (`canonical_hash`, `atomic_write_json`, `read_json`, `file_hash`),
`config.SiteConfig`, `executors.lsf.LSFExecutor`, `executors.local.LocalExecutor`,
`orchestrator.verify_plan` and `read_results`, `weights.allocate_weights`, and
`profiles.load_profile`. Inside the arm venvs, it uses `worker._environment`,
`worker._attest_runtime`, `worker._fixture`, `worker.adapter.preset`,
`corpus.ir.import_circuit` and `export_circuit`, `targets.import_target` and
`metrics.measure`.

Three of these are private helpers (`_environment`, `_attest_runtime`,
`_fixture`). A contract test (§10) pins their signatures, so a future change to
them fails a timing test instead of silently changing timing behaviour.

## 10. Test and acceptance plan

| Level | Test |
| --- | --- |
| Unit: schedule | Every unit gets the configured replicates; replicates never share a job; orders alternate and balance per unit; packing respects `job_target_seconds`; the plan is byte-identical across two freezes. |
| Unit: stats | Synthetic times with a known ratio. **Linear drift injected across a job: the ABBA estimator stays unbiased, while a naive AB estimator is biased** (this pins the reason for ABBA). Bootstrap determinism; weighting matches `allocate_weights`; the exclusion and `reduced` rules. |
| Unit: protocol | `arm_server` against a fake `preset` and fake circuit modules: stdout isolation, errors, timeouts. |
| Contract | The signatures and return shapes of the reused private helpers; the coordinator hash and the wheel bytes are unchanged by the timing package (assert `harness_identity()` equals a value computed without it). |
| Integration (`-m integration`, pinned Qiskit) | `--executor local --aa --profile smoke` on a temporary prepared root: ratio within ±10 %, work identity matches. |
| LSF smoke (`-m lsf`) | `--profile smoke` on the cluster: jobs dispatch, receipts are collected, the report is written. |

**Acceptance runs on LSF, before trusting the mode:**

1. **A/A** (`--aa`, default profile): the headline CI contains 1.0, `|R − 1| ≤ 2 %`,
   and the median `|d_k|` is reported. This calibrates the noise floor.
2. **A/A repeated** on another day: the two headlines agree within their CIs.
3. **Real pair**, using `results/full-block-pairs` as `--from-run`: finishes in
   ≤ 20 min wall (excluding queue time above 3 min), and the order (B E E B vs
   E B B E) breakdown shows no significant difference.

## 11. Implementation steps

| # | Step | Est. |
| --- | --- | --- |
| 1 | `data/timing_profiles.json`, plus a script that regenerates the reference seconds from a results root | 0.5 d |
| 2 | `source.py`: read-only open and verify of the source root; case and seed selection | 0.5 d |
| 3 | `arm_server.py` and its protocol, run locally against the pinned integration Qiskit | 1 d |
| 4 | `supervisor.py`: ABBA driver, warm-ups, timeouts and RSS watchdog, receipt | 1 d |
| 5 | `schedule.py`: blocks, replicates, orders, packing, frozen plan | 0.5 d |
| 6 | `controller.py` (local, then LSF), resume, cancel | 1 d |
| 7 | `stats.py` and `report.py`, plus the `result` command | 1 d |
| 8 | Tests (§10) and `docs/timing.md` | 1 d |
| 9 | LSF acceptance runs (A/A ×2, real pair) and tuning of defaults (cycles, `job_target_seconds`) | 0.5 d |

Develop in a git worktree and test there via `PYTHONPATH`, never with `uv run`
in the live checkout while a comparison run is active.

## 12. Risks and open questions

| Item | Risk / question | Proposed default |
| --- | --- | --- |
| What the 20-minute target covers | It is met for **measurement from a prepared root**. Building evolve from source adds about 15–19 min. | Measurement-only target. Confirm with the user. |
| CPU vs wall as the headline | CPU time is robust to descheduling, but not to cache or memory-bandwidth contention from neighbours. | CPU time as the headline, wall time beside it, contended compiles flagged. |
| Heterogeneous hosts | The ratio can depend on the microarchitecture. ABBA makes each block host-relative, but the mix of hosts can still shift the headline. | Report by CPU model. Offer `host_select` to pin one model. |
| Cluster contention with a live full run | The full run uses up to 300 slots, so timing jobs can sit pending. | Document it. `--max-block-seconds` lets you drop the long units. |
| Long circuits have few blocks | `bwt_n21`, `factor247_n15` and `vqe_uccsd_n28` get 6 blocks each, and `vqe_uccsd_n28` carries 7.5 % of the weight. | 2 replicates × 3 seeds in parallel jobs. This adds no wall time, only CPU. |
| Persistent servers vs fresh processes | Some caches could persist inside a server across compiles. | Fresh circuit and target objects per compile, `gc.collect()` before each, a job warm-up; the A/A run validates the setup. |
| `PYTHONHASHSEED` | It is left unset, as in the comparison worker, so the work-identity check compares like with like. Both letters of an arm share one process, so they also share its hash seed. | Unset; recorded in the receipt. |
| Coverage | Only heavy-hex L2 by default. | Later profiles could add square, FakeTorino or L3 for variety. |

## 13. Implementation notes (2026-11-27)

| Plan item | As implemented | Why |
| --- | --- | --- |
| Pin both servers to one core | Pinned only when LSF binds the job (`LSB_BIND_CPU_LIST`) or the affinity is one CPU; otherwise unpinned. The receipt and report record the policy. | This site does not bind cores: a job sees every CPU of the host (112–256). Pinning to an arbitrary core could stack several jobs on one core. |
| Job wall cap 15 min | 20 min (`job_wall_cap_seconds = 1200`) | The `bwt_n21` block is estimated at 11.5 min; 15 min left too little margin for a slow host. Typical runs end well before the cap. |
| Adjacent blocks from different circuits | Deterministic hash order inside a job | Simpler, and still mixes circuits. |
| Plan frozen by the controller job | Frozen on the launch host by `run` | Errors in `--from-run` or the profile show up at once instead of inside an LSF job. |
| `[timing]` table fields | `max_jobs`, `host_select`, `controller_wall_seconds` | Job sizing (`job_target_seconds`, wall cap, memory) lives in the timing profile and can be overridden on the command line, so it is frozen into the plan. |
| Reference seconds | `data/timing_profiles.json` holds all 147 heavy-hex L2 circuits from `results/full-block-pairs`; regenerate with `python -m benchpress_timing reference --from-run R`. A source run with committed results always takes precedence. | |

### 13.1 First LSF runs (2026-11-27)

| Run | Result |
| --- | --- |
| Local A/A, `smoke` | ratio 1.002 (per-circuit 0.997–1.011) |
| LSF `smoke`, `full-block-pairs` builds | 6/6 blocks, 2 hosts, build attestation verified, about 2 min |
| LSF `evolve-hh-l2`, `results/full-block-pairs` → `results/timing-block-pairs` | **20 min 14 s** end to end; 82 jobs on 19 hosts; 479/480 blocks valid; state `ok`; runtime ratio **1.548** (95% CI 1.523–1.579), wall 1.546, total-time 1.637 |

The one failed block was a `bwt_n21` block whose job landed on a slow, shared
Intel host (`Xeon Gold 6258R`). It hit the 20-minute job cap and decided the
run's wall time. The ratio also depends on the CPU model: 1.546 on EPYC 7763
(267 blocks), 1.719 on EPYC 7742 (182), 1.785 on Xeon 6258R (30). For a
homogeneous and faster run, set `[timing].host_select` to one CPU model. An
LSF A/A run of the full profile has not been done yet.

### 13.2 No time limits (2026-11-27)

At the user's request, the default timing run has **no time gate**:

- jobs run until they finish (LSF `-W` is the site maximum, 48 h);
- no per-compile timeout;
- no unit is left out for being slow.

`--job-wall-cap-seconds`, `--compile-timeout-factor` and `--max-block-seconds`
remain as opt-in flags. The memory watchdog stays on. The run's wall time is
therefore set by its slowest job, which is usually a `bwt_n21` block on the
slowest host.

## 14. Full-profile timing, slices and balance (2026-11-27)

At the user's request the timing mode now times **the same circuits as the Full
profile**, reports the ratio by slice with a chart like the comparison's
`slice_change.svg`, keeps ABBA in small jobs, and guarantees a balanced design.
Sections 1–13 describe the first version; this section describes what changed.
Only `src/benchpress_timing/`, `data/timing_profiles.json`, `tests/timing/` and
the docs were edited. Nothing under `src/benchpress_compare/` changed, so the
coordinator hash and the harness wheel are the same as before.

### 14.1 Design

| Item | First version (§5) | Now |
| --- | --- | --- |
| Default profile | `evolve-hh-l2`: 44 circuits, heavy-hex, L2 | `full`: all 147 Full-profile circuits on `square`, `heavy-hex` and `fake_torino` at L2 and L3 (882 cases) |
| Measurement unit | circuit (one case each) | **case** = circuit × target class × level; a circuit ratio is the geometric mean of its cases |
| Replicates per seed | 4 if `t_ref < 10 s`, else 2 | 2 for every case: one B E E B and one E B B E block |
| Blocks | about 480 | 5,292 (6 per case) |
| Jobs | about 80 | about 1,030; packing rule unchanged (180 s target, long blocks alone) |
| Weights | input weights of the `evolve` design | the Full profile's **case weights**, from `assign_case_weights` |
| Structural duplicates | not present | timed, zero weight (5 circuits), as in the Full score's admission |
| Reference times | the source run first | the checked-in table first (`reference_source: profile-table`), for all six target/level tables |
| Worker memory | 4 GB for every job | 6 GB, and 24 GB for `Q/large/bwt_n37`; blocks with different budgets never share a job |
| Controller | serial `bsub`; reads every job on each status update; 2 h wall limit | parallel `bsub` (`submit_workers`); progress cached per job; no wall limit of its own |

The older profiles (`evolve-hh-l2`, `small-hh-l2`, `smoke`) still exist, and
`smoke-full` exercises every target and level with three fast circuits.

### 14.2 Balance

| Property | Guarantee |
| --- | --- |
| Orders | `balance_audit` runs at freeze and rejects a plan in which any unit (case × seed) does not run both orders equally often. Replicate counts must be even. |
| Effort | With 2 replicates per seed, every case has exactly 6 blocks, 3 per order. |
| Weights | `audit_case_weights` checks the exact fractions: 1/8 per family, 1/3 per target class, 1/2 per level; within a circuit, its six cases weigh the same. |
| Candidates | With `reference_source: profile-table` the blocks, cycles, orders and jobs are a function of the profile only. Two prepared roots of the same design freeze to the same schedule (checked: `results/full-block-pairs-simplified-memfix` and `results/full-block-pairs-1b808d1ff`). |
| After the run | The report's Balance section gives valid blocks per order, units with both orders, cases with an even split, and the order effect: the within-case mean log ratio of B E E B blocks minus that of E B B E blocks. |

The frozen `full` plan has 2,646 blocks of each order, in total and split
evenly inside every level, target class, band and family.

### 14.3 Statistics and report

| Quantity | Definition |
| --- | --- |
| Case ratio | `R_c = exp(mean of l_k over the blocks of case c)` |
| Headline | `R = exp(Σ_c w_c · ln R_c / Σ_c w_c)` over the weighted cases, `w_c` the Full case weights |
| Slice | the same weighted mean restricted to the cases of one level, target class, width band or family |
| Circuit | `exp(mean of ln R_c over the circuit's cases)` |
| Intervals | one bootstrap (2,000 draws, fixed seed) resamples blocks within each case; the headline, every slice, every circuit and every case read their interval from the same draws |
| CPU-model table | adds "within case": each block against the mean of its own case, which removes the effect of which circuits ran on which hosts |

`reports/charts/slice_change.svg` (and `.png`) is the comparison report's
"Change by slice" chart for transpile time: one panel of CPU time, the headline
metric, with the same sections, colors and reading rule, plus a 95% interval
whisker on each bar. Wall time stays in the report's tables and is not drawn.
It is drawn with the comparison's public SVG primitives
(`benchpress_compare.report.svg`), imported read-only. `cases.csv` has one row
per case, and `timing_result.json` carries the ratio of every slice.

The work-identity check (§4.2) now compares **N2 and D2**, the quantities the
comparison scores, instead of the output hash. In the first full run, two
compiles of `bv_n30` and `bv_n70` with the same seed gave different output
circuits with identical N2/D2 on `square` and `heavy-hex`, in both arms; the
hash rule rejected every block of those eight cases. Such blocks are now kept
and counted (`varying_output` in the summary, and a section in `timing.md`).
A change in N2 or D2 between repeats, or against the committed comparison,
still rejects the block.

### 14.4 Comparing two timing runs

`python -m benchpress_timing compare --timing-root A --against B` reads two
finished timing roots and writes `compare.md`, `compare.json`, `circuits.csv`
and `charts/slice_compare.svg`. With a shared baseline build,
`A against B = R_A / R_B` is the transpile time of A's evolve build relative to
B's. It is computed over the cases measured in both runs, for the headline and
every slice, with an interval from independent bootstraps of the two runs. The
report also checks that the two designs match (cases, weights, baseline build,
schedule) and repeats the comparison per CPU model.

### 14.5 Cost

| Item | Value |
| --- | --- |
| Timed work | about 100 CPU-hours |
| Longest block | `bwt_n37` on heavy-hex or fake_torino at L3: about 50 min of timed compiles plus about 20 min of untimed circuit rebuilding and output checks |
| Wall time | about 1 hour with the default 150 concurrent jobs; the longest blocks are submitted first and set the wall time. 99% of blocks finish within 50 minutes. |
| Disk | about 0.2 GB per timing root (raw per-compile records) |

### 14.6 First full runs (2026-11-27)

Both runs use baseline `30577bfdd` (`qiskit-block-pairs-before`) and the same
frozen schedule. A is `results/timing-full-block-pairs-simplified-memfix`, B is
`results/timing-full-block-pairs-1b808d1ff`.

| | A: evolve `7c6f1f571` | B: evolve `1b808d1ff` |
| --- | ---: | ---: |
| Runtime ratio (CPU) | 1.399 (95% CI 1.389–1.411) | 1.351 (1.343–1.361) |
| Valid blocks | 5,288 / 5,292 | 5,292 / 5,292 |
| Cases measured | 852 / 852 | 852 / 852 |
| Order effect, B E E B ÷ E B B E | 0.995 (0.988–1.002) | 0.998 (0.995–1.002) |
| Hosts | 79 | 62 |
| Wall time | 2 h 34 min | 65 min |

A against B is **1.036** (95% CI 1.025–1.046): the later commit transpiles 3.6%
slower. Restricted to blocks on the Xeon 6258R hosts, which cover 83% of the
weight in both runs, the result is the same 1.036.

| Observation | Detail |
| --- | --- |
| Run A's wall time | One `bwt_n37` block landed on `cccxc550` at load 356 and took 154 min; every other block had finished 75 min earlier. |
| Rejected blocks in A | 4 blocks whose evolve N2/D2 differed from the committed comparison (`ham_ham_JW24`, `ham_ham_JW-22` on fake_torino L2). B's source root has no committed results, so this cross-check does not apply there. |
| Varying output | 48 blocks in each run: `bv_n30` and `bv_n70` on square and heavy-hex (see §14.3). |
| Host-dependent compile time | The same baseline compile of `vqe_uccsd_n28` took 56 s on one host and 85 s on another, with the same output and the same Python hash seed. Block-to-block spread on large circuits is host load, not hash randomization. |
