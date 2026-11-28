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


def test_a_different_output_with_the_same_n2_and_d2_is_kept_and_flagged():
    rows = [_block("a", 1, "BEEB", 2, 0.1, 1.2), _block("a", 2, "EBBE", 2, 0.1, 1.2)]
    rows[0]["compiles"][0]["output_hash"] = "another layout"  # same N2 and D2
    summary = summarize(_plan(["a"]), rows)
    assert [block["status"] for block in summary["blocks"]] == ["OK", "OK"]
    assert summary["blocks"][0]["varying_output"] == ["baseline"]
    assert summary["blocks"][1]["varying_output"] == []
    assert summary["state"] == "ok" and summary["flags"]["varying_output_blocks"] == 1
    assert summary["varying_output"] == [
        {"input_id": "in-a", "target_class": None, "level": None, "blocks": 1, "blocks_valid": 2}
    ]


def _full_plan(inputs, *, supplemental=()):
    """Cases on two targets and two levels, with exact case weights of 1/8 per family."""
    cases, blocks = [], []
    for name, family in inputs:
        for target in ("square", "heavy-hex"):
            for level in (2, 3):
                case_id = f"{name}-{target}-{level}"
                weight = 0 if name in supplemental else 1
                cases.append({"case_id": case_id, "input_id": name, "family": family,
                              "band": "S", "recipe": "r", "target_class": target, "level": level,
                              "measured": True, "supplemental": name in supplemental,
                              "weight": {"numerator": weight, "denominator": 32}})
                blocks += [{"block_id": f"{case_id}-{n}", "case_id": case_id, "seed": 1,
                            "order": order} for n, order in enumerate(("BEEB", "EBBE"))]
    return {"cases": cases, "blocks": blocks, "weights": {}, "committed_metrics": {},
            "allow_missing": False, "missing_inputs": []}


def _full_rows(plan, ratio_of):
    rows = []
    for case in plan["cases"]:
        for replicate, order in enumerate(("BEEB", "EBBE")):
            row = _block(case["case_id"], 1, order, 2, 0.2, ratio_of(case), replicate=replicate)
            rows.append({**row, "input_id": case["input_id"]})
    return rows


def test_slices_use_case_weights_and_duplicates_do_not_count():
    plan = _full_plan([("a", "F1"), ("b", "F2"), ("dup", "F2")], supplemental={"dup"})
    ratios = {("square", 2): 1.2, ("square", 3): 1.5, ("heavy-hex", 2): 1.2, ("heavy-hex", 3): 1.5}

    def ratio_of(case):
        if case["input_id"] == "dup":
            return 9.0  # zero weight: must not move any result
        return ratios[case["target_class"], case["level"]] * (2 if case["family"] == "F2" else 1)

    summary = summarize(plan, _full_rows(plan, ratio_of))
    assert summary["state"] == "ok"
    levels = {row["value"]: row for row in summary["slices"]["level"]}
    assert math.isclose(levels[2]["ratio_cpu"], 1.2 * math.sqrt(2), rel_tol=1e-9)
    assert math.isclose(levels[3]["ratio_cpu"], 1.5 * math.sqrt(2), rel_tol=1e-9)
    assert levels[2]["cases"] == 4 and levels[2]["circuits"] == 2
    assert math.isclose(levels[2]["weight"], 4 / 32)
    families = {row["value"]: row["ratio_cpu"] for row in summary["slices"]["family"]}
    assert math.isclose(families["F2"] / families["F1"], 2, rel_tol=1e-9)
    targets = {row["value"]: row["ratio_cpu"] for row in summary["slices"]["target_class"]}
    assert math.isclose(targets["square"], targets["heavy-hex"], rel_tol=1e-9)
    assert math.isclose(summary["headline"]["cpu"], math.sqrt(1.2 * 1.5) * math.sqrt(2),
                        rel_tol=1e-9)
    # Circuits average their cases; the duplicate is timed and reported, with zero weight.
    circuits = {row["input_id"]: row for row in summary["circuits"]}
    assert math.isclose(circuits["a"]["ratio_cpu"], math.sqrt(1.2 * 1.5), rel_tol=1e-9)
    assert circuits["dup"]["weight"] == 0 and math.isclose(circuits["dup"]["ratio_cpu"], 9.0)
    assert summary["counts"]["circuits"] == 2 and summary["counts"]["circuits_timed"] == 3
    assert summary["counts"]["cases"] == 8 and summary["counts"]["cases_measured"] == 8


def test_balance_reports_orders_and_a_real_order_effect():
    plan = _full_plan([("a", "F1"), ("b", "F2")])
    rows = _full_rows(plan, lambda case: 1.5)
    balance = summarize(plan, rows)["balance"]
    assert balance["orders_planned"] == balance["orders_valid"] == {"BEEB": 8, "EBBE": 8}
    assert balance["cases_with_even_orders"] == balance["cases"] == 8
    assert balance["units_with_both_orders"] == balance["units_planned"] == 8
    assert math.isclose(balance["order_effect"]["ratio"], 1.0, abs_tol=1e-9)
    assert math.isclose(sum(balance["weights"]["target_class"].values()), 8 / 32)
    assert len(set(balance["weights"]["level"].values())) == 1
    # Evolve 10% slower whenever it runs first: the within-case comparison shows it.
    biased = [
        _block(case["case_id"], 1, order, 2, 0.2, 1.5 * (1.1 if order == "EBBE" else 1.0),
               replicate=n) | {"input_id": case["input_id"]}
        for case in plan["cases"] for n, order in enumerate(("BEEB", "EBBE"))
    ]
    effect = summarize(plan, biased)["balance"]["order_effect"]
    assert math.isclose(effect["ratio"], 1 / 1.1, rel_tol=1e-6) and effect["cases"] == 8
    # A lost block leaves one case uneven, and the report says so.
    lost = summarize(plan, rows[1:])["balance"]
    assert lost["cases_with_even_orders"] == 7 and lost["units_with_both_orders"] == 7


def test_a_failed_case_makes_the_headline_unavailable_but_a_duplicate_does_not():
    plan = _full_plan([("a", "F1"), ("dup", "F1")], supplemental={"dup"})
    rows = _full_rows(plan, lambda case: 1.3)
    without_duplicate = [row for row in rows if row["input_id"] != "dup"]
    assert summarize(plan, without_duplicate)["state"] == "ok"
    without_case = [row for row in rows if row["case_id"] != "a-square-3"]
    summary = summarize(plan, without_case)
    assert summary["state"] == "unavailable" and "a on square L3" in summary["explanation"]
    assert summary["counts"]["circuits_measured"] == 0 and summary["counts"]["cases_measured"] == 3
