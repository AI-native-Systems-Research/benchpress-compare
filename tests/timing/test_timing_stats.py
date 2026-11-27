import math

from benchpress_timing.common import ORDERS
from benchpress_timing.stats import summarize

GiB = 1024**3


def _compile(arm, cycle, position, seconds, n2=10):
    ns = int(seconds * 1e9)
    return {"arm": arm, "cycle": cycle, "position": position, "pm_cpu_ns": ns // 10,
            "run_cpu_ns": ns - ns // 10, "pm_wall_ns": ns // 10, "run_wall_ns": ns - ns // 10,
            "N2": n2, "D2": 5, "output_hash": f"h-{arm}-{n2}"}


def _block(case_id, seed, order, cycles, base, ratio, *, drift=0.0, start=0.0, replicate=0):
    """Host speed changes linearly with the compile index (drift per compile)."""
    compiles, index = [], start
    for cycle in range(cycles):
        for position, arm in enumerate(ORDERS[order]):
            speed = 1 + drift * index
            seconds = base * (ratio if arm == "evolve" else 1) * speed
            compiles.append(_compile(arm, cycle, position, seconds))
            index += 1
    return {"block_id": f"{case_id}-{seed}-{order}-{replicate}", "case_id": case_id,
            "input_id": f"in-{case_id}", "seed": seed, "replicate": replicate, "order": order,
            "cycles": cycles, "status": "OK", "compiles": compiles,
            "host": {"hostname": "h1", "cpu_model": "cpu"}, "pinning": {"policy": "unpinned"}}


def _plan(case_ids, *, allow_missing=False, committed=None):
    families = ["F1", "F2", "F3", "F4"]
    return {
        "cases": [{"case_id": c, "input_id": f"in-{c}", "family": families[i % 4], "band": "S",
                   "recipe": "r", "measured": True} for i, c in enumerate(case_ids)],
        "weights": {f"in-{c}": {"numerator": 1, "denominator": 8} for c in case_ids},
        "blocks": [{"block_id": "x", "case_id": c} for c in case_ids],
        "committed_metrics": committed or {},
        "allow_missing": allow_missing,
        "missing_inputs": [],
    }


def test_abba_cancels_linear_drift_where_a_naive_ab_comparison_does_not():
    drift, base, ratio = 0.01, 1.0, 1.25
    rows = [_block("a", 1, "BEEB", 10, base, ratio, drift=drift)]
    summary = summarize(_plan(["a"]), rows)
    # Linear drift cancels exactly within each ABBA cycle.
    assert math.isclose(summary["headline"]["cpu"], ratio, rel_tol=1e-6)
    # The same host drift biases a naive "all B, then all E" comparison.
    compiles = 40
    b = sum(base * (1 + drift * i) for i in range(compiles // 2))
    e = sum(base * ratio * (1 + drift * i) for i in range(compiles // 2, compiles))
    assert e / b > ratio * 1.1


def test_weighted_headline_interval_and_breakdowns():
    rows = []
    for case, ratio in (("a", 1.1), ("b", 0.9), ("c", 1.0), ("d", 1.2)):
        for replicate, order in enumerate(("BEEB", "EBBE", "BEEB", "EBBE")):
            noise = 1 + 0.01 * (replicate - 1.5)
            rows.append(_block(case, 1, order, 3, 0.2, ratio * noise, replicate=replicate))
    summary = summarize(_plan(["a", "b", "c", "d"]), rows)
    expected = math.exp(sum(math.log(r) for r in (1.1, 0.9, 1.0, 1.2)) / 4)
    assert math.isclose(summary["headline"]["cpu"], expected, rel_tol=2e-3)
    low, high = summary["ci95"]["cpu"]
    assert low < summary["headline"]["cpu"] < high
    assert summary["state"] == "ok"
    assert set(summary["orders"]) == {"BEEB", "EBBE"}
    assert summary["families"]["F2"]["circuits"] == 1
    assert math.isclose(summary["headline"]["pm"], summary["headline"]["run"], rel_tol=1e-2)


def test_work_mismatch_and_failures_make_the_headline_unavailable():
    committed = {"a/1/evolve": {"N2": 99, "D2": 5}}
    rows = [_block("a", 1, "BEEB", 2, 0.1, 1.0), _block("b", 1, "BEEB", 2, 0.1, 1.0)]
    summary = summarize(_plan(["a", "b"], committed=committed), rows)
    assert summary["blocks"][0]["status"] == "WORK_MISMATCH"
    assert summary["state"] == "unavailable"
    assert summary["counts"]["circuits_measured"] == 1


def test_allow_missing_reports_a_reduced_renormalized_ratio():
    rows = [_block("a", 1, "BEEB", 2, 0.1, 1.5),
            {"block_id": "z", "case_id": "b", "input_id": "in-b", "seed": 1, "replicate": 0,
             "order": "BEEB", "status": "COMPILER_FAILED", "failed_arm": "evolve",
             "error": "boom", "compiles": []}]
    summary = summarize(_plan(["a", "b"], allow_missing=True), rows)
    assert summary["state"] == "reduced"
    assert math.isclose(summary["headline"]["cpu"], 1.5, rel_tol=1e-6)
    assert summary["evolve_failures"][0]["input_id"] == "in-b"


def test_repeats_with_different_outputs_are_rejected():
    row = _block("a", 1, "BEEB", 2, 0.1, 1.0)
    row["compiles"][0]["N2"] = 11
    row["compiles"][0]["output_hash"] = "other"
    summary = summarize(_plan(["a"]), [row])
    assert summary["blocks"][0]["status"] == "WORK_MISMATCH"
