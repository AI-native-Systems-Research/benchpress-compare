"""Block ratios, circuit ratios, the weighted headline and bootstrap intervals.

Time of one compile = pass-manager construction + ``PassManager.run``. The
headline uses CPU time; wall time is reported beside it. For block ``k``,
``B_k`` and ``E_k`` sum the time of every timed compile of each arm, so ABBA
cancels any linear drift in host speed exactly.
"""

from __future__ import annotations

from collections import defaultdict
import math
import random
import statistics

from .common import BLOCK_OK

METRICS = ("cpu", "wall", "pm", "run")
CONTENDED_WALL_OVER_CPU = 1.15
DRIFT_FLAG = 0.10
BOOTSTRAP_DRAWS = 2000
BOOTSTRAP_SEED = 20261127


def compile_seconds(compile_row: dict, metric: str) -> float:
    if metric == "cpu":
        return (compile_row["pm_cpu_ns"] + compile_row["run_cpu_ns"]) / 1e9
    if metric == "wall":
        return (compile_row["pm_wall_ns"] + compile_row["run_wall_ns"]) / 1e9
    if metric == "pm":
        return compile_row["pm_cpu_ns"] / 1e9
    if metric == "run":
        return compile_row["run_cpu_ns"] / 1e9
    raise ValueError(metric)


def work_identity(row: dict, committed: dict) -> str | None:
    """Return a mismatch reason, or None when the timed work is the compared work."""
    for arm in ("baseline", "evolve"):
        measured = [c for c in row["compiles"] if c["arm"] == arm and "N2" in c]
        if not measured:
            return f"{arm}: no measured output"
        signatures = {(c["N2"], c["D2"], c.get("output_hash")) for c in measured}
        if len(signatures) > 1:
            return f"{arm}: timed outputs differ between repeats"
        expected = committed.get(f"{row['case_id']}/{row['seed']}/{arm}")
        if expected and (measured[0]["N2"], measured[0]["D2"]) != (expected["N2"], expected["D2"]):
            return (
                f"{arm}: N2/D2 {measured[0]['N2']}/{measured[0]['D2']} differ from the "
                f"committed comparison {expected['N2']}/{expected['D2']}"
            )
    return None


def block_metrics(row: dict) -> dict:
    compiles = row["compiles"]
    sums = {arm: {metric: 0.0 for metric in METRICS} for arm in ("baseline", "evolve")}
    counts = defaultdict(int)
    for item in compiles:
        counts[item["arm"]] += 1
        for metric in METRICS:
            sums[item["arm"]][metric] += compile_seconds(item, metric)
    result = {"compiles_per_arm": dict(counts)}
    for metric in METRICS:
        base, evolve = sums["baseline"][metric], sums["evolve"][metric]
        result[f"B_{metric}"] = base
        result[f"E_{metric}"] = evolve
        result[f"log_{metric}"] = (
            math.log(evolve / base) if base > 0 and evolve > 0 else None
        )
    # Drift: the earlier vs the later baseline position within each cycle.
    first, second = 0.0, 0.0
    for cycle in {item["cycle"] for item in compiles}:
        baseline = sorted(
            (item for item in compiles if item["cycle"] == cycle and item["arm"] == "baseline"),
            key=lambda item: item["position"],
        )
        if len(baseline) == 2:
            first += compile_seconds(baseline[0], "cpu")
            second += compile_seconds(baseline[1], "cpu")
    result["drift"] = (second / first - 1) if first > 0 else None
    result["contended_compiles"] = sum(
        1
        for item in compiles
        if item["pm_cpu_ns"] + item["run_cpu_ns"] > 1_000_000
        and compile_seconds(item, "wall") / compile_seconds(item, "cpu") > CONTENDED_WALL_OVER_CPU
    )
    result["involuntary_switches"] = sum(item.get("ctx_involuntary", 0) for item in compiles)
    return result


def evaluate_blocks(plan: dict, rows: list[dict]) -> list[dict]:
    """Attach metrics and the derived status (OK, WORK_MISMATCH, failures)."""
    evaluated = []
    for row in rows:
        row = dict(row)
        if row["status"] == BLOCK_OK:
            mismatch = work_identity(row, plan.get("committed_metrics", {}))
            if mismatch:
                row["status"], row["error"] = "WORK_MISMATCH", mismatch
            else:
                row["metrics"] = block_metrics(row)
                if row["metrics"]["log_cpu"] is None:
                    row["status"], row["error"] = "INVALID_TIMING", "zero measured time"
        evaluated.append(row)
    return evaluated


def _weighted(values: dict, weights: dict) -> float | None:
    total = sum(weights[key] for key in values)
    if not values or total <= 0:
        return None
    return sum(weights[key] * value for key, value in values.items()) / total


def _ratio(log_value):
    return None if log_value is None else math.exp(log_value)


def _percentile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    index = (len(ordered) - 1) * q
    low, high = math.floor(index), math.ceil(index)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def summarize(plan: dict, rows: list[dict]) -> dict:
    blocks = evaluate_blocks(plan, rows)
    cases = {case["case_id"]: case for case in plan["cases"]}
    weights = {
        input_id: record["numerator"] / record["denominator"]
        for input_id, record in plan["weights"].items()
    }
    valid = defaultdict(list)
    for row in blocks:
        if row["status"] == BLOCK_OK:
            valid[row["case_id"]].append(row)

    circuits = []
    logs = {metric: {} for metric in METRICS}
    for case in plan["cases"]:
        rows_i = valid.get(case["case_id"], [])
        planned = sum(1 for b in plan["blocks"] if b["case_id"] == case["case_id"])
        entry = {
            "input_id": case["input_id"],
            "case_id": case["case_id"],
            "family": case["family"],
            "band": case["band"],
            "recipe": case["recipe"],
            "weight": weights.get(case["input_id"], 0.0),
            "blocks_planned": planned,
            "blocks_valid": len(rows_i),
            "excluded": not case.get("measured", True),
        }
        if rows_i:
            for metric in METRICS:
                values = [r["metrics"][f"log_{metric}"] for r in rows_i]
                if all(v is not None for v in values):
                    logs[metric][case["input_id"]] = statistics.fmean(values)
                    entry[f"ratio_{metric}"] = math.exp(logs[metric][case["input_id"]])
            per_compile = {}
            for arm, letter in (("baseline", "B"), ("evolve", "E")):
                per_compile[arm] = statistics.fmean(
                    r["metrics"][f"{letter}_cpu"] / r["metrics"]["compiles_per_arm"][arm]
                    for r in rows_i
                )
            entry["seconds_per_compile"] = per_compile
            ratios = [math.exp(r["metrics"]["log_cpu"]) for r in rows_i]
            entry["block_ratio_min"] = min(ratios)
            entry["block_ratio_max"] = max(ratios)
            entry["block_log_sd"] = (
                statistics.stdev(r["metrics"]["log_cpu"] for r in rows_i) if len(rows_i) > 1 else None
            )
        circuits.append(entry)

    # Coverage and state.
    without_value = [c for c in circuits if "ratio_cpu" not in c]
    failed_at_run = [c for c in without_value if not c["excluded"]]
    allow_missing = bool(plan.get("allow_missing"))
    if failed_at_run and not allow_missing:
        state = "unavailable"
        explanation = (
            f"{len(failed_at_run)} circuit(s) have no valid block "
            f"(first: {failed_at_run[0]['input_id']}); the headline needs every circuit. "
            "The partial ratio over the measured circuits is shown separately."
        )
    elif without_value or plan.get("missing_inputs"):
        state = "reduced"
        explanation = (
            f"Reduced design: {len(without_value)} circuit(s) without a value "
            f"and {len(plan.get('missing_inputs', []))} missing from the source run; "
            "weights are renormalized over the measured circuits."
        )
    else:
        state = "ok"
        explanation = "Every circuit measured; family-balanced weighted geometric mean."

    headline = {}
    for metric in METRICS:
        headline[metric] = _ratio(_weighted(logs[metric], weights))
    headline["unweighted_cpu"] = (
        math.exp(statistics.fmean(logs["cpu"].values())) if logs["cpu"] else None
    )
    measured = [c for c in circuits if "seconds_per_compile" in c]
    base_total = sum(c["seconds_per_compile"]["baseline"] for c in measured)
    evolve_total = sum(c["seconds_per_compile"]["evolve"] for c in measured)
    headline["total_time_cpu"] = evolve_total / base_total if base_total > 0 else None

    # Bootstrap: circuits fixed (the design), blocks resampled within each circuit.
    rng = random.Random(BOOTSTRAP_SEED)
    by_input = {
        cases[case_id]["input_id"]: [r["metrics"] for r in rows_i]
        for case_id, rows_i in valid.items()
    }
    draws = {"cpu": [], "wall": []}
    circuit_draws = defaultdict(list)
    for _ in range(BOOTSTRAP_DRAWS if by_input else 0):
        sample = {"cpu": {}, "wall": {}}
        for input_id, metrics in by_input.items():
            picked = [metrics[rng.randrange(len(metrics))] for _ in metrics]
            for metric in ("cpu", "wall"):
                sample[metric][input_id] = statistics.fmean(m[f"log_{metric}"] for m in picked)
            circuit_draws[input_id].append(sample["cpu"][input_id])
        for metric in ("cpu", "wall"):
            draws[metric].append(_weighted(sample[metric], weights))
    intervals = {
        metric: [_ratio(_percentile(values, 0.025)), _ratio(_percentile(values, 0.975))]
        if values
        else [None, None]
        for metric, values in draws.items()
    }
    for entry in circuits:
        values = circuit_draws.get(entry["input_id"])
        if values:
            entry["ci95"] = [_ratio(_percentile(values, 0.025)), _ratio(_percentile(values, 0.975))]

    def group(key):
        result = {}
        for name in sorted({c[key] for c in circuits}):
            members = {c["input_id"]: logs["cpu"][c["input_id"]] for c in circuits
                       if c[key] == name and c["input_id"] in logs["cpu"]}
            result[name] = {
                "ratio_cpu": _ratio(_weighted(members, weights)),
                "circuits": len(members),
                "weight": sum(c["weight"] for c in circuits if c[key] == name),
            }
        return result

    def block_group(label):
        grouped = defaultdict(list)
        for row in blocks:
            if row["status"] == BLOCK_OK:
                grouped[label(row)].append(row)
        return {
            name: {
                "blocks": len(rows_g),
                "hosts": len({(r.get("host") or {}).get("hostname") for r in rows_g}),
                "unweighted_block_ratio_cpu": math.exp(
                    statistics.fmean(r["metrics"]["log_cpu"] for r in rows_g)
                ),
            }
            for name, rows_g in sorted(grouped.items())
        }

    ok_rows = [r for r in blocks if r["status"] == BLOCK_OK]
    drifts = [abs(r["metrics"]["drift"]) for r in ok_rows if r["metrics"]["drift"] is not None]
    failures = [
        {
            key: row.get(key)
            for key in ("input_id", "seed", "replicate", "order", "status", "failed_arm", "error")
        }
        for row in blocks
        if row["status"] != BLOCK_OK
    ]
    hosts = sorted({(r.get("host") or {}).get("hostname") or "?" for r in blocks if r.get("host")})
    return {
        "state": state,
        "explanation": explanation,
        "headline": headline,
        "ci95": intervals,
        "circuits": circuits,
        "families": group("family"),
        "bands": group("band"),
        "cpu_models": block_group(lambda r: (r.get("host") or {}).get("cpu_model", "unknown")),
        "orders": block_group(lambda r: r["order"]),
        "pinning": block_group(lambda r: (r.get("pinning") or {}).get("policy", "unknown")),
        "flags": {
            "drift_over_10_percent": sum(1 for d in drifts if d > DRIFT_FLAG),
            "median_abs_drift": statistics.median(drifts) if drifts else None,
            "contended_compiles": sum(r["metrics"]["contended_compiles"] for r in ok_rows),
            "timed_compiles": sum(len(r["compiles"]) for r in ok_rows),
        },
        "failures": failures,
        "evolve_failures": [
            f for f in failures if f["status"] == "COMPILER_FAILED" and f["failed_arm"] == "evolve"
        ],
        "hosts": hosts,
        "counts": {
            "circuits": len(circuits),
            "circuits_measured": len(logs["cpu"]),
            "blocks_planned": len(plan["blocks"]),
            "blocks_reported": len(blocks),
            "blocks_valid": len(ok_rows),
            "blocks_failed": len(plan["blocks"]) - len(ok_rows),
        },
        "blocks": blocks,
    }
