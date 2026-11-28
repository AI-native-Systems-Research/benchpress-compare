"""Compare two timing runs: which evolve build transpiles faster, and where.

Each run measures ``evolve / baseline`` transpile time. When both runs share
the baseline build, dividing their ratios cancels the baseline::

    A against B = (evolve_A / baseline) / (evolve_B / baseline)
                = transpile time of A's evolve build / that of B's

Below 1 means A is faster. Everything is computed over the cases both runs
measured, with the same weights, so A and B are compared on one population.
The interval resamples blocks within each case, independently in each run.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
import time

from benchpress_compare.identity import atomic_write_json, read_json

from .charts import DIMENSIONS, Panel, Row, mark, paired_chart, percent, write_charts
from .common import SLICE_DIMENSIONS, TimingError
from .stats import Bootstrap, _percentile, ordered_values, valid_blocks

BOOTSTRAP_SEEDS = {"a": 2026112701, "b": 2026112702}
RANKED = 10


def load_run(root) -> dict:
    """Plan, evaluated blocks and summary of one timing root (read-only)."""
    from .controller import collect_rows
    from .report import build_summary
    from .schedule import verify_timing_plan

    root = Path(root).expanduser().resolve()
    plan = verify_timing_plan(root, check_code=False)
    request = read_json(root / "request.json")
    rows = collect_rows(root, plan, int(request.get("infrastructure_retries", 1)))
    return {"root": root, "plan": plan, "summary": build_summary(plan, rows)}


def _label(run: dict) -> str:
    revision = (run["plan"]["source"].get("revisions") or {}).get("evolve") or {}
    if revision.get("git_revision"):
        return revision["git_revision"][:9]
    return run["root"].name


def _mean(values):
    return sum(values) / len(values)


def _weighted(logs: dict, weights: dict, members) -> float | None:
    members = [case_id for case_id in members if case_id in logs]
    total = sum(weights[case_id] for case_id in members)
    if not members or total <= 0:
        return None
    return sum(weights[case_id] * logs[case_id] for case_id in members) / total


def _exp(value):
    return None if value is None else math.exp(value)


def _interval(values) -> list:
    if not values:
        return [None, None]
    return [math.exp(_percentile(values, 0.025)), math.exp(_percentile(values, 0.975))]


def compare_runs(a: dict, b: dict, *, label_a: str | None = None, label_b: str | None = None) -> dict:
    runs = {"a": a, "b": b}
    labels = {"a": label_a or _label(a), "b": label_b or _label(b)}
    cases = {key: {case["case_id"]: case for case in run["summary"]["cases"]}
             for key, run in runs.items()}
    valid = {key: valid_blocks(run["summary"]["blocks"]) for key, run in runs.items()}
    # The population: weighted cases with a value in both runs, in A's plan order.
    common = [
        case_id
        for case_id, case in cases["a"].items()
        if case["weight"] > 0
        and cases["b"].get(case_id, {}).get("weight", 0) > 0
        and valid["a"].get(case_id)
        and valid["b"].get(case_id)
    ]
    if not common:
        raise TimingError("The two timing runs share no measured case")
    weights = {case_id: cases["a"][case_id]["weight"] for case_id in common}
    logs = {
        key: {
            metric: {
                case_id: _mean([row["metrics"][f"log_{metric}"] for row in valid[key][case_id]])
                for case_id in common
            }
            for metric in ("cpu", "wall")
        }
        for key in runs
    }
    bootstraps = {
        key: Bootstrap({case_id: valid[key][case_id] for case_id in common},
                       seed=BOOTSTRAP_SEEDS[key])
        for key in runs
    }

    def contrast(members, metric="cpu") -> dict:
        members = list(members)
        share = {case_id: weights[case_id] for case_id in members}
        value = {key: _weighted(logs[key][metric], weights, members) for key in runs}
        draws = {key: bootstraps[key].draws(share, metric) for key in runs}
        return {
            "a": _exp(value["a"]),
            "a_ci95": _interval(draws["a"]),
            "b": _exp(value["b"]),
            "b_ci95": _interval(draws["b"]),
            "a_over_b": _exp(value["a"] - value["b"]) if None not in value.values() else None,
            "a_over_b_ci95": _interval([x - y for x, y in zip(draws["a"], draws["b"])]),
            "cases": len(members),
            "weight": sum(share.values()),
        }

    slices = {}
    for dimension in SLICE_DIMENSIONS:
        values = [cases["a"][case_id][dimension] for case_id in common
                  if cases["a"][case_id][dimension] is not None]
        slices[dimension] = [
            {"value": value,
             **contrast(c for c in common if cases["a"][c][dimension] == value),
             "wall": contrast((c for c in common if cases["a"][c][dimension] == value), "wall")[
                 "a_over_b"]}
            for value in ordered_values(values, dimension)
        ]

    # Circuits: the geometric mean over each circuit's common cases.
    by_input = {}
    for case_id in common:
        by_input.setdefault(cases["a"][case_id]["input_id"], []).append(case_id)
    circuits = []
    for input_id, members in by_input.items():
        first = cases["a"][members[0]]
        equal = {case_id: 1.0 for case_id in members}
        value = {key: _mean([logs[key]["cpu"][case_id] for case_id in members]) for key in runs}
        draws = {key: bootstraps[key].draws(equal) for key in runs}
        circuits.append(
            {
                "input_id": input_id,
                "family": first["family"],
                "band": first["band"],
                "weight": sum(weights[case_id] for case_id in members),
                "cases": len(members),
                "a": math.exp(value["a"]),
                "b": math.exp(value["b"]),
                "a_over_b": math.exp(value["a"] - value["b"]),
                "a_over_b_ci95": _interval([x - y for x, y in zip(draws["a"], draws["b"])]),
            }
        )

    # Same-CPU check: only blocks that ran on one CPU model, in both runs.
    def model(row):
        return (row.get("host") or {}).get("cpu_model", "unknown")

    models = sorted({model(row) for key in runs for case_id in common for row in valid[key][case_id]})
    cpu_models = []
    for name in models:
        part = {
            key: {
                case_id: _mean(values)
                for case_id in common
                if (values := [row["metrics"]["log_cpu"] for row in valid[key][case_id]
                               if model(row) == name])
            }
            for key in runs
        }
        members = [case_id for case_id in common if case_id in part["a"] and case_id in part["b"]]
        value = {key: _weighted(part[key], weights, members) for key in runs}
        cpu_models.append(
            {
                "cpu_model": name,
                "blocks_a": sum(1 for c in common for row in valid["a"][c] if model(row) == name),
                "blocks_b": sum(1 for c in common for row in valid["b"][c] if model(row) == name),
                "cases": len(members),
                "weight": sum(weights[case_id] for case_id in members) / sum(weights.values()),
                "a": _exp(value["a"]),
                "b": _exp(value["b"]),
                "a_over_b": _exp(value["a"] - value["b"]) if members else None,
            }
        )

    def facts(key):
        run = runs[key]
        plan, summary = run["plan"], run["summary"]
        return {
            "label": labels[key],
            "timing_root": str(run["root"]),
            "source_run": plan["source"]["results_root"],
            "revisions": plan["source"].get("revisions"),
            "builds": summary["builds"],
            "profile": summary["profile"],
            "state": summary["state"],
            "runtime_ratio": summary["headline"]["cpu"],
            "ci95": summary["ci95"]["cpu"],
            "counts": summary["counts"],
            "hosts": len(summary["hosts"]),
            "order_effect": summary["balance"]["order_effect"],
            "timing_plan_hash": plan["timing_plan_hash"],
        }

    plan_a, plan_b = a["plan"], b["plan"]
    weighted = {key: {c for c, case in cases[key].items() if case["weight"] > 0} for key in runs}
    design = {
        "same_cases": weighted["a"] == weighted["b"],
        "same_weights": weighted["a"] == weighted["b"]
        and all(abs(cases["a"][c]["weight"] - cases["b"][c]["weight"]) < 1e-15 for c in weighted["a"]),
        "same_baseline_build": plan_a["builds"]["baseline"]["build_id"]
        == plan_b["builds"]["baseline"]["build_id"],
        "same_evolve_build": plan_a["builds"]["evolve"]["build_id"]
        == plan_b["builds"]["evolve"]["build_id"],
        "same_schedule": plan_a["blocks"] == plan_b["blocks"],
        "same_profile": a["summary"]["profile"] == b["summary"]["profile"],
        "common_cases": len(common),
        "weighted_cases_a": len(weighted["a"]),
        "weighted_cases_b": len(weighted["b"]),
    }
    return {
        "schema_version": 1,
        "kind": "benchpress-timing-comparison",
        "generated_at": time.time(),
        "a": facts("a"),
        "b": facts("b"),
        "design": design,
        "headline": {"cpu": contrast(common), "wall": contrast(common, "wall")},
        "slices": slices,
        "cpu_models": cpu_models,
        "circuits": circuits,
    }


# -- views -----------------------------------------------------------------------


def slice_compare(comparison: dict) -> str | None:
    """Three panels per slice: A and B against baseline, and A against B."""
    label_a, label_b = comparison["a"]["label"], comparison["b"]["label"]

    def marks(row):
        row = row or comparison["headline"]["cpu"]
        return {
            "a": mark(row["a"], row["a_ci95"]),
            "b": mark(row["b"], row["b_ci95"]),
            "delta": mark(row["a_over_b"], row["a_over_b_ci95"]),
        }

    sections = [("Overall", [Row("All inputs", marks(None), emphasis=True)])]
    for dimension, heading, label in DIMENSIONS:
        rows = comparison["slices"].get(dimension, [])
        if len(rows) > 1:
            sections.append((heading, [Row(label(row["value"]), marks(row)) for row in rows]))
    return paired_chart(
        title=f"Runtime by slice: {label_a} against {label_b}",
        subtitle="Change in transpile CPU time in percent; negative is better (faster). "
        "Left and middle: each build against the shared baseline. Right: A against B.",
        description="Bars of the percent change in transpile CPU time for two evolve builds "
        "against the same baseline, and of the first build against the second, for the whole "
        "benchmark and each optimization level, target class, width band and family.",
        sections=sections,
        panels=[
            Panel("a", f"A · {label_a} vs baseline"),
            Panel("b", f"B · {label_b} vs baseline"),
            Panel("delta", "A against B", scale="delta"),
        ],
        footnote=f"{comparison['design']['common_cases']} cases measured in both runs"
        f" · A: {comparison['a']['counts']['blocks_valid']:,} blocks on {comparison['a']['hosts']}"
        f" hosts · B: {comparison['b']['counts']['blocks_valid']:,} blocks on"
        f" {comparison['b']['hosts']} hosts · whiskers: 95% bootstrap interval",
        width=1200,
    )


def _fmt(value, digits=3):
    return "–" if value is None else f"{value:.{digits}f}"


def _pct(value):
    return "–" if value is None else f"{percent(value):+.1f}%"


def _ci(pair):
    if not pair or pair[0] is None:
        return "–"
    return f"{pair[0]:.3f} – {pair[1]:.3f}"


def _yes(value):
    return "yes" if value else "**no**"


def _source(facts: dict) -> str:
    revision = (facts.get("revisions") or {}).get("evolve") or {}
    if revision.get("git_revision"):
        dirty = " (dirty tree)" if revision.get("git_dirty") else ""
        return f"`{revision['git_revision'][:12]}`{dirty}"
    return f"build `{facts['builds']['evolve'][:12]}`"


def markdown(comparison: dict, charts: dict | None = None) -> str:
    a, b, design = comparison["a"], comparison["b"], comparison["design"]
    cpu, wall = comparison["headline"]["cpu"], comparison["headline"]["wall"]
    verdict = "no measurable difference"
    low, high = cpu["a_over_b_ci95"]
    if low is not None and (low > 1 or high < 1):
        verdict = (
            f"A transpiles **{abs(percent(cpu['a_over_b'])):.1f}% "
            f"{'slower' if cpu['a_over_b'] > 1 else 'faster'}** than B"
        )
    lines = [
        f"# Timing comparison: {a['label']} against {b['label']}",
        "",
        f"A is evolve {_source(a)}; B is evolve {_source(b)}. Each run measures evolve / "
        "baseline transpile time with interleaved ABBA blocks. "
        + (
            "Both use the same baseline build, so dividing the two ratios cancels the baseline: "
            "**A against B** is the transpile time of A's evolve build relative to B's."
            if design["same_baseline_build"]
            else "**The baseline builds differ**, so A against B is a ratio of two ratios, "
            "not a direct build-to-build time ratio."
        ),
        "Below 1 means A is faster.",
        "",
        f"Result: {verdict} (95% CI {_ci(cpu['a_over_b_ci95'])}).",
        "",
        "| Result | A vs baseline | B vs baseline | A against B | Change | 95% CI |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
        f"| **Runtime ratio (CPU, weighted)** | {_fmt(cpu['a'])} | {_fmt(cpu['b'])} "
        f"| **{_fmt(cpu['a_over_b'])}** | {_pct(cpu['a_over_b'])} | {_ci(cpu['a_over_b_ci95'])} |",
        f"| Runtime ratio (wall, weighted) | {_fmt(wall['a'])} | {_fmt(wall['b'])} "
        f"| {_fmt(wall['a_over_b'])} | {_pct(wall['a_over_b'])} | {_ci(wall['a_over_b_ci95'])} |",
        "",
    ]
    for name, path in (charts or {}).items():
        lines += [f"![Runtime by slice, A against B]({path})", ""] if name == "slice_compare" else []
    lines += [
        "## By slice",
        "",
        "CPU time. A and B are each build against baseline; the interval is for A against B.",
        "",
        "| Slice | A | 95% CI | B | 95% CI | A against B | Change | 95% CI | Cases |",
        "| --- | ---: | --- | ---: | --- | ---: | ---: | --- | ---: |",
        f"| **All inputs** | {_fmt(cpu['a'])} | {_ci(cpu['a_ci95'])} | {_fmt(cpu['b'])} "
        f"| {_ci(cpu['b_ci95'])} | **{_fmt(cpu['a_over_b'])}** | {_pct(cpu['a_over_b'])} "
        f"| {_ci(cpu['a_over_b_ci95'])} | {cpu['cases']} |",
    ]
    for dimension, heading, label in DIMENSIONS:
        rows = comparison["slices"].get(dimension, [])
        if len(rows) < 2:
            continue
        lines.append(f"| *{heading}* | | | | | | | | |")
        for row in rows:
            lines.append(
                f"| {label(row['value'])} | {_fmt(row['a'])} | {_ci(row['a_ci95'])} "
                f"| {_fmt(row['b'])} | {_ci(row['b_ci95'])} | {_fmt(row['a_over_b'])} "
                f"| {_pct(row['a_over_b'])} | {_ci(row['a_over_b_ci95'])} | {row['cases']} |"
            )
    lines += [
        "",
        "## Same-CPU check",
        "",
        "The comparison again, using only blocks that ran on one CPU model in both runs. "
        "Agreement across models means the result does not come from the two runs landing "
        "on different hosts.",
        "",
        "| CPU model | Blocks A | Blocks B | Cases in both | Weight covered | A | B | A against B |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in comparison["cpu_models"]:
        lines.append(
            f"| {row['cpu_model']} | {row['blocks_a']} | {row['blocks_b']} | {row['cases']} "
            f"| {row['weight'] * 100:.1f}% | {_fmt(row['a'])} | {_fmt(row['b'])} "
            f"| {_fmt(row['a_over_b'])} |"
        )
    ranked = sorted(comparison["circuits"], key=lambda row: row["a_over_b"])
    for title, rows in (
        (f"Circuits where A is faster than B (top {RANKED})", ranked[:RANKED]),
        (f"Circuits where A is slower than B (top {RANKED})", ranked[::-1][:RANKED]),
    ):
        lines += ["", f"## {title}", "",
                  "| Family | Circuit | Band | Weight | A | B | A against B | Change | 95% CI |",
                  "| --- | --- | :---: | ---: | ---: | ---: | ---: | ---: | --- |"]
        for row in rows:
            lines.append(
                f"| {row['family']} | `{row['input_id']}` | {row['band']} "
                f"| {row['weight'] * 100:.2f}% | {_fmt(row['a'])} | {_fmt(row['b'])} "
                f"| {_fmt(row['a_over_b'])} | {_pct(row['a_over_b'])} "
                f"| {_ci(row['a_over_b_ci95'])} |"
            )
    slower = sum(1 for row in ranked if row["a_over_b_ci95"][0] and row["a_over_b_ci95"][0] > 1)
    faster = sum(1 for row in ranked if row["a_over_b_ci95"][1] and row["a_over_b_ci95"][1] < 1)
    lines += [
        "",
        f"Of {len(ranked)} circuits, A is clearly slower on {slower} and clearly faster on "
        f"{faster} (interval excludes 1); `circuits.csv` lists all of them.",
        "",
        "## Design check",
        "",
        "| Check | Value |",
        "| --- | --- |",
        f"| Same weighted cases | {_yes(design['same_cases'])} ({design['common_cases']} measured "
        f"in both; A {design['weighted_cases_a']}, B {design['weighted_cases_b']}) |",
        f"| Same weights | {_yes(design['same_weights'])} |",
        f"| Same baseline build | {_yes(design['same_baseline_build'])} |",
        f"| Same frozen schedule (blocks, orders, cycles) | {_yes(design['same_schedule'])} |",
        f"| Evolve builds differ | {_yes(not design['same_evolve_build'])} |",
        "",
        "## Runs",
        "",
        "| | A | B |",
        "| --- | --- | --- |",
        f"| Evolve source | {_source(a)} | {_source(b)} |",
        f"| Timing root | `{a['timing_root']}` | `{b['timing_root']}` |",
        f"| State | {a['state']} | {b['state']} |",
        f"| Runtime ratio (own report) | {_fmt(a['runtime_ratio'])} ({_ci(a['ci95'])}) "
        f"| {_fmt(b['runtime_ratio'])} ({_ci(b['ci95'])}) |",
        f"| Valid blocks | {a['counts']['blocks_valid']} / {a['counts']['blocks_planned']} "
        f"| {b['counts']['blocks_valid']} / {b['counts']['blocks_planned']} |",
        f"| Hosts | {a['hosts']} | {b['hosts']} |",
        f"| Order effect (B E E B ÷ E B B E) | {_fmt(a['order_effect']['ratio'])} "
        f"| {_fmt(b['order_effect']['ratio'])} |",
        "",
    ]
    return "\n".join(lines)


def write_comparison(folder, comparison: dict) -> dict:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths = {
        "json": folder / "compare.json",
        "markdown": folder / "compare.md",
        "circuits": folder / "circuits.csv",
    }
    atomic_write_json(paths["json"], comparison)
    chart = slice_compare(comparison)
    embedded, note = write_charts(folder / "charts", {"slice_compare": chart} if chart else {})
    for name, path in embedded.items():
        paths[f"chart_{name}"] = path
    text = markdown(comparison, {name: f"charts/{path.name}" for name, path in embedded.items()})
    if note:
        text += f"\nCharts are SVG only: {note}.\n"
    temporary = paths["markdown"].with_suffix(".md.tmp")
    temporary.write_text(text)
    temporary.replace(paths["markdown"])
    temporary = paths["circuits"].with_suffix(".csv.tmp")
    with temporary.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["input_id", "family", "band", "weight", "cases", "a_ratio", "b_ratio",
                         "a_over_b", "ci95_low", "ci95_high"])
        for row in comparison["circuits"]:
            writer.writerow([row["input_id"], row["family"], row["band"], row["weight"],
                             row["cases"], row["a"], row["b"], row["a_over_b"],
                             *row["a_over_b_ci95"]])
    temporary.replace(paths["circuits"])
    return paths


__all__ = ["load_run", "compare_runs", "slice_compare", "markdown", "write_comparison"]
