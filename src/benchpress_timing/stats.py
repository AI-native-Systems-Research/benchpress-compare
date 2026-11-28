"""Block ratios, case ratios, the weighted headline, slices and bootstrap intervals.

Time of one compile = pass-manager construction + ``PassManager.run``. The
headline uses CPU time; wall time is reported beside it. For block ``k``,
``B_k`` and ``E_k`` sum the time of every timed compile of each arm, so ABBA
cancels any linear drift in host speed exactly.

A **case** is one circuit on one target class at one level. Its ratio is the
geometric mean of its block ratios. The headline and every slice are weighted
geometric means of case ratios, with the comparison's own case weights, so each
family, target class and level counts exactly as it does in the N2/D2 score.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import math
import random
import statistics

from benchpress_compare.weights import FAMILIES, LEVELS, TARGETS

from .common import BLOCK_OK, ORDER_NAMES, SLICE_DIMENSIONS

METRICS = ("cpu", "wall", "pm", "run")
INTERVAL_METRICS = ("cpu", "wall")
CONTENDED_WALL_OVER_CPU = 1.15
DRIFT_FLAG = 0.10
BOOTSTRAP_DRAWS = 2000
BOOTSTRAP_SEED = 20261127
DIMENSION_ORDER = {
    "level": LEVELS,
    "target_class": TARGETS,
    "band": ("S", "M", "L"),
    "family": FAMILIES,
}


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
    """Return a mismatch reason, or None when the timed work is the compared work.

    The work is identified by what the comparison scores: N2 and D2. Repeats
    of one arm must agree on both, and match the committed comparison where
    there is one. A different output hash with the same N2/D2 is the same
    scored work laid out differently; it is counted (``varying_output``), not
    rejected.
    """
    for arm in ("baseline", "evolve"):
        measured = [c for c in row["compiles"] if c["arm"] == arm and "N2" in c]
        if not measured:
            return f"{arm}: no measured output"
        signatures = {(c["N2"], c["D2"]) for c in measured}
        if len(signatures) > 1:
            return f"{arm}: N2/D2 differ between repeats"
        expected = committed.get(f"{row['case_id']}/{row['seed']}/{arm}")
        if expected and (measured[0]["N2"], measured[0]["D2"]) != (expected["N2"], expected["D2"]):
            return (
                f"{arm}: N2/D2 {measured[0]['N2']}/{measured[0]['D2']} differ from the "
                f"committed comparison {expected['N2']}/{expected['D2']}"
            )
    return None


def varying_output(row: dict) -> list[str]:
    """Arms whose repeats gave different output circuits with the same N2/D2."""
    arms = []
    for arm in ("baseline", "evolve"):
        measured = [c for c in row["compiles"] if c["arm"] == arm and "N2" in c]
        if len({c.get("output_hash") for c in measured}) > 1:
            arms.append(arm)
    return arms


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
                row["varying_output"] = varying_output(row)
                if any(row["metrics"][f"log_{metric}"] is None for metric in INTERVAL_METRICS):
                    row["status"], row["error"] = "INVALID_TIMING", "zero measured time"
        evaluated.append(row)
    return evaluated


def case_weights(plan: dict) -> dict[str, float]:
    """Case weights as floats. Plans of schema 1 carry one weight per input."""
    weights = {}
    for case in plan["cases"]:
        record = case.get("weight") or plan.get("weights", {}).get(case["input_id"])
        weights[case["case_id"]] = (
            record["numerator"] / record["denominator"] if record else 0.0
        )
    return weights


def valid_blocks(blocks: list[dict]) -> dict[str, list[dict]]:
    """Evaluated OK blocks by case."""
    valid = defaultdict(list)
    for row in blocks:
        if row["status"] == BLOCK_OK:
            valid[row["case_id"]].append(row)
    return valid


def _ratio(log_value):
    return None if log_value is None else math.exp(log_value)


def _percentile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    index = (len(ordered) - 1) * q
    low, high = math.floor(index), math.ceil(index)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def _mean(values):
    return sum(values) / len(values)


def ordered_values(values, dimension: str) -> list:
    """Distinct values of a slice dimension in the report's canonical order."""
    ranks = {value: index for index, value in enumerate(DIMENSION_ORDER.get(dimension, ()))}
    return sorted(set(values), key=lambda value: (ranks.get(value, len(ranks)), str(value)))


class Bootstrap:
    """Blocks resampled within each case; the cases are the fixed design.

    One set of draws serves every weighted mean (headline, slices, circuits),
    so their intervals are consistent with each other.
    """

    def __init__(self, valid: dict[str, list[dict]], *, seed=BOOTSTRAP_SEED, draws=BOOTSTRAP_DRAWS):
        self.position = {case_id: index for index, case_id in enumerate(valid)}
        columns = {
            metric: [[row["metrics"][f"log_{metric}"] for row in rows] for rows in valid.values()]
            for metric in INTERVAL_METRICS
        }
        sizes = [len(rows) for rows in valid.values()]
        ranges = [range(size) for size in sizes]
        rng = random.Random(seed)
        self.samples = {metric: [] for metric in INTERVAL_METRICS}
        for _ in range(draws if sizes else 0):
            sample = {metric: [] for metric in INTERVAL_METRICS}
            for index, size in enumerate(sizes):
                picked = rng.choices(ranges[index], k=size) if size > 1 else (0,)
                for metric in INTERVAL_METRICS:
                    values = columns[metric][index]
                    sample[metric].append(sum([values[i] for i in picked]) / size)
            for metric in INTERVAL_METRICS:
                self.samples[metric].append(sample[metric])

    def draws(self, members: dict[str, float], metric: str = "cpu") -> list[float]:
        """Weighted mean log ratio of ``members`` (case -> weight) in every draw."""
        pairs = [
            (self.position[case_id], weight)
            for case_id, weight in members.items()
            if case_id in self.position
        ]
        total = sum(weight for _, weight in pairs)
        if not pairs or total <= 0:
            return []
        pairs = [(index, weight / total) for index, weight in pairs]
        return [sum([row[index] * weight for index, weight in pairs]) for row in self.samples[metric]]

    def interval(self, members: dict[str, float], metric: str = "cpu") -> list:
        values = self.draws(members, metric)
        if not values:
            return [None, None]
        return [_ratio(_percentile(values, 0.025)), _ratio(_percentile(values, 0.975))]


def _weighted(values: dict, weights: dict) -> float | None:
    total = sum(weights[key] for key in values)
    if not values or total <= 0:
        return None
    return sum(weights[key] * value for key, value in values.items()) / total


def _order_effect(valid, weights) -> dict:
    """B E E B against E B B E, compared inside each case and then averaged."""
    differences, weighted, mass = [], 0.0, 0.0
    for case_id, rows in valid.items():
        by_order = defaultdict(list)
        for row in rows:
            by_order[row["order"]].append(row["metrics"]["log_cpu"])
        if all(by_order.get(name) for name in ORDER_NAMES):
            difference = _mean(by_order[ORDER_NAMES[0]]) - _mean(by_order[ORDER_NAMES[1]])
            differences.append(difference)
            weighted += weights.get(case_id, 0.0) * difference
            mass += weights.get(case_id, 0.0)
    if not differences:
        return {"cases": 0, "ratio": None, "ci95": [None, None], "weighted_ratio": None}
    mean = _mean(differences)
    error = statistics.stdev(differences) / math.sqrt(len(differences)) if len(differences) > 1 else 0
    return {
        "cases": len(differences),
        "ratio": math.exp(mean),
        "ci95": [math.exp(mean - 1.96 * error), math.exp(mean + 1.96 * error)],
        "weighted_ratio": math.exp(weighted / mass) if mass > 0 else None,
    }


def summarize(plan: dict, rows: list[dict]) -> dict:
    blocks = evaluate_blocks(plan, rows)
    weights = case_weights(plan)
    valid = valid_blocks(blocks)
    planned = Counter(block["case_id"] for block in plan["blocks"])
    # Keep the plan's case order for the bootstrap, so its draws are reproducible.
    valid = {case["case_id"]: valid[case["case_id"]] for case in plan["cases"]
             if valid.get(case["case_id"])}
    bootstrap = Bootstrap(valid)

    # -- cases -------------------------------------------------------------------
    logs = {metric: {} for metric in METRICS}
    cases = []
    for case in plan["cases"]:
        case_id = case["case_id"]
        rows_c = valid.get(case_id, [])
        entry = {
            "case_id": case_id,
            "input_id": case["input_id"],
            "target_class": case.get("target_class"),
            "level": case.get("level"),
            "family": case["family"],
            "band": case["band"],
            "recipe": case["recipe"],
            "weight": weights[case_id],
            "supplemental": bool(case.get("supplemental")),
            "duplicate_of": case.get("duplicate_of"),
            "blocks_planned": planned.get(case_id, 0),
            "blocks_valid": len(rows_c),
            "excluded": not case.get("measured", True),
        }
        if rows_c:
            for metric in METRICS:
                values = [row["metrics"][f"log_{metric}"] for row in rows_c]
                if all(value is not None for value in values):
                    logs[metric][case_id] = _mean(values)
                    entry[f"ratio_{metric}"] = math.exp(logs[metric][case_id])
            entry["seconds_per_compile"] = {
                arm: _mean(
                    [
                        row["metrics"][f"{letter}_cpu"] / row["metrics"]["compiles_per_arm"][arm]
                        for row in rows_c
                    ]
                )
                for arm, letter in (("baseline", "B"), ("evolve", "E"))
            }
            ratios = [math.exp(row["metrics"]["log_cpu"]) for row in rows_c]
            entry["block_ratio_min"], entry["block_ratio_max"] = min(ratios), max(ratios)
            entry["block_log_sd"] = (
                statistics.stdev(row["metrics"]["log_cpu"] for row in rows_c)
                if len(rows_c) > 1
                else None
            )
            entry["orders"] = dict(sorted(Counter(row["order"] for row in rows_c).items()))
            entry["ci95"] = bootstrap.interval({case_id: 1.0})
        cases.append(entry)
    weighted_cases = [entry for entry in cases if entry["weight"] > 0]

    # -- circuits: the geometric mean over a circuit's cases ----------------------
    members = defaultdict(list)
    for entry in cases:
        members[entry["input_id"]].append(entry)
    circuits = []
    for input_id, group in members.items():
        measured = [entry for entry in group if "ratio_cpu" in entry]
        first = group[0]
        circuit = {
            "input_id": input_id,
            "family": first["family"],
            "band": first["band"],
            "recipe": first["recipe"],
            "weight": sum(entry["weight"] for entry in group),
            "supplemental": first["supplemental"],
            "duplicate_of": first["duplicate_of"],
            "cases": len(group),
            "cases_measured": len(measured),
            "blocks_planned": sum(entry["blocks_planned"] for entry in group),
            "blocks_valid": sum(entry["blocks_valid"] for entry in group),
            "excluded": all(entry["excluded"] for entry in group),
        }
        if measured:
            for metric in METRICS:
                values = [
                    logs[metric][entry["case_id"]]
                    for entry in measured
                    if entry["case_id"] in logs[metric]
                ]
                if len(values) == len(measured):
                    circuit[f"ratio_{metric}"] = math.exp(_mean(values))
            circuit["seconds_per_compile"] = {
                arm: _mean([entry["seconds_per_compile"][arm] for entry in measured])
                for arm in ("baseline", "evolve")
            }
            circuit["case_ratio_min"] = min(entry["ratio_cpu"] for entry in measured)
            circuit["case_ratio_max"] = max(entry["ratio_cpu"] for entry in measured)
            circuit["block_ratio_min"] = min(entry["block_ratio_min"] for entry in measured)
            circuit["block_ratio_max"] = max(entry["block_ratio_max"] for entry in measured)
            circuit["ci95"] = bootstrap.interval({entry["case_id"]: 1.0 for entry in measured})
        circuits.append(circuit)
    weighted_circuits = [circuit for circuit in circuits if circuit["weight"] > 0]

    # -- coverage and state --------------------------------------------------------
    without_value = [entry for entry in weighted_cases if "ratio_cpu" not in entry]
    failed_at_run = [entry for entry in without_value if not entry["excluded"]]
    allow_missing = bool(plan.get("allow_missing"))

    def name(entry):
        where = f" on {entry['target_class']} L{entry['level']}" if entry["target_class"] else ""
        return entry["input_id"] + where

    if failed_at_run and not allow_missing:
        state = "unavailable"
        explanation = (
            f"{len(failed_at_run)} case(s) of "
            f"{len({entry['input_id'] for entry in failed_at_run})} circuit(s) have no valid "
            f"block (first: {name(failed_at_run[0])}); the headline needs every case. "
            "The partial ratio over the measured cases is shown separately."
        )
    elif without_value or plan.get("missing_inputs"):
        state = "reduced"
        explanation = (
            f"Reduced design: {len(without_value)} case(s) without a value "
            f"and {len(plan.get('missing_inputs', []))} circuit(s) missing from the source run; "
            "weights are renormalized over the measured cases."
        )
    else:
        state = "ok"
        explanation = (
            "Every case measured; weighted geometric mean with the comparison's weights "
            "(each family, target class and level counts equally)."
        )

    # -- headline -------------------------------------------------------------------
    weighted_ids = {entry["case_id"] for entry in weighted_cases}
    scored = {
        metric: {key: value for key, value in logs[metric].items() if key in weighted_ids}
        for metric in METRICS
    }
    headline = {metric: _ratio(_weighted(scored[metric], weights)) for metric in METRICS}
    headline["unweighted_cpu"] = (
        math.exp(_mean(list(scored["cpu"].values()))) if scored["cpu"] else None
    )
    timed = [entry for entry in weighted_cases if "seconds_per_compile" in entry]
    base_total = sum(entry["seconds_per_compile"]["baseline"] for entry in timed)
    evolve_total = sum(entry["seconds_per_compile"]["evolve"] for entry in timed)
    headline["total_time_cpu"] = evolve_total / base_total if base_total > 0 else None
    everything = {case_id: weights[case_id] for case_id in scored["cpu"]}
    intervals = {metric: bootstrap.interval(everything, metric) for metric in INTERVAL_METRICS}

    # -- slices ----------------------------------------------------------------------
    def slice_row(dimension, value):
        group = [entry for entry in weighted_cases if entry[dimension] == value]
        measured = {
            entry["case_id"]: weights[entry["case_id"]]
            for entry in group
            if entry["case_id"] in scored["cpu"]
        }
        orders = Counter()
        for entry in group:
            orders.update(entry.get("orders", {}))
        return {
            "value": value,
            "ratio_cpu": _ratio(_weighted({k: scored["cpu"][k] for k in measured}, weights)),
            "ratio_wall": _ratio(
                _weighted({k: scored["wall"][k] for k in measured if k in scored["wall"]}, weights)
            ),
            "ci95_cpu": bootstrap.interval(measured, "cpu"),
            "ci95_wall": bootstrap.interval(measured, "wall"),
            "cases": len(group),
            "cases_measured": len(measured),
            "circuits": len({entry["input_id"] for entry in group}),
            "circuits_measured": len(
                {entry["input_id"] for entry in group if entry["case_id"] in measured}
            ),
            "weight": sum(entry["weight"] for entry in group),
            "blocks_valid": sum(entry["blocks_valid"] for entry in group),
            "orders": {name: orders.get(name, 0) for name in ORDER_NAMES},
        }

    slices = {}
    for dimension in SLICE_DIMENSIONS:
        values = [entry[dimension] for entry in weighted_cases if entry[dimension] is not None]
        slices[dimension] = [slice_row(dimension, value) for value in ordered_values(values, dimension)]

    def legacy(dimension):
        return {
            str(row["value"]): {
                "ratio_cpu": row["ratio_cpu"],
                "circuits": row["circuits_measured"],
                "weight": row["weight"],
            }
            for row in slices[dimension]
        }

    # -- diagnostics over blocks -------------------------------------------------------
    ok_rows = [row for rows_c in valid.values() for row in rows_c]

    def block_group(label):
        grouped = defaultdict(list)
        for row in ok_rows:
            grouped[label(row)].append(row)
        return {
            name: {
                "blocks": len(rows_g),
                "hosts": len({(row.get("host") or {}).get("hostname") for row in rows_g}),
                "unweighted_block_ratio_cpu": math.exp(
                    _mean([row["metrics"]["log_cpu"] for row in rows_g])
                ),
                # Against the mean of the block's own case: free of the circuit mix.
                "within_case_ratio_cpu": math.exp(
                    _mean([row["metrics"]["log_cpu"] - logs["cpu"][row["case_id"]] for row in rows_g])
                ),
            }
            for name, rows_g in sorted(grouped.items())
        }

    valid_units = defaultdict(set)
    for row in ok_rows:
        valid_units[row["case_id"], row["seed"]].add(row["order"])
    balance = {
        "orders_planned": dict(sorted(Counter(b.get("order") for b in plan["blocks"]
                                              if b.get("order")).items())),
        "orders_valid": {name: sum(1 for row in ok_rows if row["order"] == name)
                         for name in ORDER_NAMES},
        "units_planned": len({(b["case_id"], b.get("seed")) for b in plan["blocks"]}),
        "units_with_both_orders": sum(
            1 for orders in valid_units.values() if orders == set(ORDER_NAMES)
        ),
        "cases_with_even_orders": sum(
            1 for entry in cases if len(set(entry.get("orders", {}).values())) == 1
            and set(entry.get("orders", {})) == set(ORDER_NAMES)
        ),
        "cases": len(cases),
        "blocks_per_case": {
            str(size): count for size, count in sorted(Counter(planned.values()).items())
        },
        "order_effect": _order_effect(valid, weights),
        "weights": {
            dimension: {str(row["value"]): row["weight"] for row in slices[dimension]}
            for dimension in SLICE_DIMENSIONS
        },
    }
    drifts = [abs(r["metrics"]["drift"]) for r in ok_rows if r["metrics"]["drift"] is not None]
    lookup = {entry["case_id"]: entry for entry in cases}
    failures = [
        {
            "target_class": lookup.get(row.get("case_id"), {}).get("target_class"),
            "level": lookup.get(row.get("case_id"), {}).get("level"),
            **{
                key: row.get(key)
                for key in ("input_id", "seed", "replicate", "order", "status", "failed_arm",
                            "error")
            },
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
        "slices": slices,
        "circuits": circuits,
        "cases": cases,
        "families": legacy("family"),
        "bands": legacy("band"),
        "balance": balance,
        "cpu_models": block_group(lambda r: (r.get("host") or {}).get("cpu_model", "unknown")),
        "orders": block_group(lambda r: r["order"]),
        "pinning": block_group(lambda r: (r.get("pinning") or {}).get("policy", "unknown")),
        "flags": {
            "drift_over_10_percent": sum(1 for d in drifts if d > DRIFT_FLAG),
            "median_abs_drift": statistics.median(drifts) if drifts else None,
            "contended_compiles": sum(r["metrics"]["contended_compiles"] for r in ok_rows),
            "timed_compiles": sum(len(r["compiles"]) for r in ok_rows),
            "varying_output_blocks": sum(1 for r in ok_rows if r.get("varying_output")),
        },
        # Valid blocks whose repeats gave a different output circuit with the same N2/D2.
        "varying_output": [
            {
                "input_id": entry["input_id"],
                "target_class": entry["target_class"],
                "level": entry["level"],
                "blocks": count,
                "blocks_valid": entry["blocks_valid"],
            }
            for entry in cases
            if (count := sum(1 for r in valid.get(entry["case_id"], []) if r.get("varying_output")))
        ],
        "failures": failures,
        "evolve_failures": [
            f for f in failures if f["status"] == "COMPILER_FAILED" and f["failed_arm"] == "evolve"
        ],
        "hosts": hosts,
        "counts": {
            "circuits": len(weighted_circuits),
            "circuits_measured": sum(
                1 for circuit in weighted_circuits
                if circuit["cases_measured"] == circuit["cases"]
            ),
            "circuits_timed": len(circuits),
            "cases": len(weighted_cases),
            "cases_measured": len(scored["cpu"]),
            "supplemental_cases": len(cases) - len(weighted_cases),
            "blocks_planned": len(plan["blocks"]),
            "blocks_reported": len(blocks),
            "blocks_valid": len(ok_rows),
            "blocks_failed": len(plan["blocks"]) - len(ok_rows),
        },
        "blocks": blocks,
    }
