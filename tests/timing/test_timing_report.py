"""Reports, the slice chart and the two-run comparison, on synthetic timings."""

import json
import math

from benchpress_timing.charts import Mark, Panel, Row, paired_chart, slice_runtime
from benchpress_timing.common import ORDERS
from benchpress_timing.compare import compare_runs, write_comparison
from benchpress_timing.report import build_summary, result_record, write_reports

TARGETS, LEVELS = ("square", "heavy-hex", "fake_torino"), (2, 3)
FAMILY_RATIO = {"F1": 1.2, "F2": 1.5, "F3": 0.8}


def _compile(arm, cycle, position, seconds):
    ns = int(seconds * 1e9)
    return {"arm": arm, "cycle": cycle, "position": position, "pm_cpu_ns": ns // 10,
            "run_cpu_ns": ns - ns // 10, "pm_wall_ns": ns // 10, "run_wall_ns": ns - ns // 10,
            "N2": 10, "D2": 5, "output_hash": f"h-{arm}"}


def _plan(evolve_build="evolve-a"):
    cases, blocks = [], []
    for family in FAMILY_RATIO:
        for target in TARGETS:
            for level in LEVELS:
                case_id = f"{family}-{target}-{level}"
                cases.append({"case_id": case_id, "input_id": f"X/{family}", "family": family,
                              "band": "M", "recipe": "r", "target_class": target, "level": level,
                              "measured": True, "supplemental": False, "duplicate_of": None,
                              "weight": {"numerator": 1, "denominator": 48}})
                for seed in (1, 2, 3):
                    for replicate, order in enumerate(("BEEB", "EBBE")):
                        blocks.append({"block_id": f"{case_id}-{seed}-{replicate}",
                                       "case_id": case_id, "input_id": f"X/{family}",
                                       "seed": seed, "replicate": replicate, "order": order})
    return {
        "schema_version": 2, "mode": "comparison", "timing_plan_hash": "p" * 64,
        "source": {"results_root": "/runs/src", "revisions": {
            "baseline": {"git_revision": "b" * 40, "git_dirty": False, "source_location": "/b"},
            "evolve": {"git_revision": evolve_build[-1] * 40, "git_dirty": False,
                       "source_location": "/e"}}},
        "profile": {"name": "full", "targets": list(TARGETS), "levels": list(LEVELS),
                    "parameters": {}},
        "builds": {"baseline": {"build_id": "base-build"}, "evolve": {"build_id": evolve_build}},
        "cases": cases, "blocks": blocks, "weights": {}, "committed_metrics": {},
        "excluded": [], "missing_inputs": [], "allow_missing": False,
    }


def _rows(plan, scale=1.0):
    """Evolve is ``FAMILY_RATIO x scale`` slower; L3 costs 10% more than L2."""
    families = {case["case_id"]: case for case in plan["cases"]}
    rows = []
    for index, block in enumerate(plan["blocks"]):
        case = families[block["case_id"]]
        ratio = FAMILY_RATIO[case["family"]] * scale * (1.1 if case["level"] == 3 else 1.0)
        ratio *= 1 + 0.004 * ((index % 5) - 2)  # a little block-to-block noise
        compiles = [
            _compile(arm, 0, position, 0.5 * (ratio if arm == "evolve" else 1))
            for position, arm in enumerate(ORDERS[block["order"]])
        ]
        rows.append({**block, "cycles": 1, "status": "OK", "compiles": compiles,
                     "host": {"hostname": f"h{index % 4}", "cpu_model": f"cpu{index % 2}"},
                     "pinning": {"policy": "unpinned"}})
    return rows


def test_reports_include_slices_balance_and_the_slice_chart(tmp_path):
    plan = _plan()
    summary = build_summary(plan, _rows(plan))
    paths = write_reports(tmp_path, summary)
    assert summary["state"] == "ok"
    expected = math.exp(sum(math.log(r) for r in FAMILY_RATIO.values()) / 3) * math.sqrt(1.1)
    assert math.isclose(summary["headline"]["cpu"], expected, rel_tol=5e-3)
    levels = {row["value"]: row["ratio_cpu"] for row in summary["slices"]["level"]}
    assert math.isclose(levels[3] / levels[2], 1.1, rel_tol=5e-3)

    text = paths["markdown"].read_text()
    for needle in ("## By slice", "## Balance", "Level 3", "fake_torino", "F2 · Register",
                   "charts/slice_change", "bbbbbbbbbbbb", "54 / 54"):
        assert needle in text, needle
    result = json.loads(paths["result"].read_text())
    assert result == json.loads(json.dumps(result_record(summary)))
    assert set(result["slices"]) == {"level", "target_class", "family"}  # one band only
    assert len(paths["cases"].read_text().splitlines()) == 1 + len(plan["cases"])
    header = paths["blocks"].read_text().splitlines()[0]
    assert "target_class,level" in header

    svg_path = tmp_path / "reports/charts/slice_change.svg"
    markup = svg_path.read_text()
    assert markup == slice_runtime(summary)  # deterministic, and nothing computed in the chart
    for needle in ("Runtime change by slice", "OPTIMIZATION LEVEL", "TARGET CLASS",
                   "CIRCUIT FAMILY", "Transpile time · process CPU time", "95% interval",
                   "F3 · Boolean"):
        assert needle in markup, needle
    assert "WIDTH BAND" not in markup  # a single band repeats the overall row
    assert "Wall" not in markup and "wall" not in markup  # the chart shows CPU time only
    # Slower families are drawn red, the faster one blue, each with its percent label.
    assert markup.count("#e34948") > markup.count("#2a78d6") > 0
    f3 = next(row for row in summary["slices"]["family"] if row["value"] == "F3")
    assert f"{100 * (f3['ratio_cpu'] - 1):+.1f}%" in markup


def test_paired_chart_handles_missing_values_and_no_data():
    panels = [Panel("x", "X"), Panel("y", "Y")]
    sections = [("Overall", [Row("All", {"x": Mark(-12.5, -14.0, -11.0), "y": Mark(None)})])]
    markup = paired_chart(title="t", subtitle="s", description="d", sections=sections,
                          panels=panels)
    assert "-12.5%" in markup and "unavailable" in markup
    empty = [("Overall", [Row("All", {"x": Mark(None), "y": Mark(None)})])]
    assert paired_chart(title="t", subtitle="s", description="d", sections=empty,
                        panels=panels) is None


def test_two_runs_compare_slice_by_slice(tmp_path):
    plan_a, plan_b = _plan("evolve-a"), _plan("evolve-c")
    run_a = {"root": tmp_path / "a", "plan": plan_a,
             "summary": build_summary(plan_a, _rows(plan_a, scale=1.05))}
    run_b = {"root": tmp_path / "b", "plan": plan_b,
             "summary": build_summary(plan_b, _rows(plan_b, scale=1.0))}
    comparison = compare_runs(run_a, run_b)
    headline = comparison["headline"]["cpu"]
    assert math.isclose(headline["a_over_b"], 1.05, rel_tol=2e-3)
    low, high = headline["a_over_b_ci95"]
    assert 1.0 < low < 1.05 < high < 1.10
    assert comparison["design"] == {
        "same_cases": True, "same_weights": True, "same_baseline_build": True,
        "same_evolve_build": False, "same_schedule": True, "same_profile": True,
        "common_cases": 18, "weighted_cases_a": 18, "weighted_cases_b": 18,
    }
    assert comparison["a"]["label"] == "aaaaaaaaa" and comparison["b"]["label"] == "ccccccccc"
    for rows in comparison["slices"].values():
        for row in rows:
            assert math.isclose(row["a_over_b"], 1.05, rel_tol=1e-2)
    assert {row["cpu_model"] for row in comparison["cpu_models"]} == {"cpu0", "cpu1"}
    assert all(math.isclose(row["a_over_b"], 1.05, rel_tol=1e-2)
               for row in comparison["cpu_models"])

    paths = write_comparison(tmp_path / "out", comparison)
    text = paths["markdown"].read_text()
    assert "A transpiles **5.0% slower** than B" in text
    assert "## Same-CPU check" in text and "charts/slice_compare" in text
    markup = (tmp_path / "out/charts/slice_compare.svg").read_text()
    for needle in ("A · aaaaaaaaa vs baseline", "B · ccccccccc vs baseline", "A against B",
                   "+5.0%"):
        assert needle in markup, needle
    assert len(paths["circuits"].read_text().splitlines()) == 1 + len(FAMILY_RATIO)


def test_comparison_uses_only_cases_measured_in_both_runs(tmp_path):
    plan_a, plan_b = _plan("evolve-a"), _plan("evolve-c")
    rows_b = [row for row in _rows(plan_b) if row["case_id"] != "F1-square-2"]
    run_a = {"root": tmp_path / "a", "plan": plan_a,
             "summary": build_summary(plan_a, _rows(plan_a))}
    run_b = {"root": tmp_path / "b", "plan": plan_b, "summary": build_summary(plan_b, rows_b)}
    comparison = compare_runs(run_a, run_b, label_a="new", label_b="old")
    assert comparison["design"]["common_cases"] == 17
    assert comparison["b"]["state"] == "unavailable"
    assert math.isclose(comparison["headline"]["cpu"]["a_over_b"], 1.0, abs_tol=5e-3)
    assert comparison["a"]["label"] == "new"
