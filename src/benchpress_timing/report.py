"""Timing reports: timing.md, timing_summary.json, timing_result.json, charts and CSVs."""

from __future__ import annotations

import csv
import math
import time
from pathlib import Path

from benchpress_compare.identity import atomic_write_json

from .charts import DIMENSIONS, build_charts, write_charts
from .stats import summarize


def profile_scope(profile: dict) -> dict:
    """Name, target classes and levels; plans of schema 1 have one of each."""
    return {
        "name": profile["name"],
        "targets": list(profile.get("targets") or [profile["target_class"]]),
        "levels": list(profile.get("levels") or [profile["level"]]),
    }


def build_summary(plan: dict, rows: list[dict]) -> dict:
    model = summarize(plan, rows)
    return {
        "schema_version": 2,
        "kind": "benchpress-timing-summary",
        "generated_at": time.time(),
        "mode": plan["mode"],
        "timing_plan_hash": plan["timing_plan_hash"],
        "source": plan["source"],
        "profile": profile_scope(plan["profile"]),
        "parameters": plan["profile"]["parameters"],
        "builds": {arm: plan["builds"][arm]["build_id"] for arm in plan["builds"]},
        "excluded": plan["excluded"],
        "missing_inputs": plan["missing_inputs"],
        **model,
    }


def result_record(summary: dict) -> dict:
    usable = summary["state"] in {"ok", "reduced"}
    headline = summary["headline"]
    return {
        "schema_version": 1,
        "mode": summary["mode"],
        "state": summary["state"],
        "runtime_ratio": headline["cpu"] if usable else None,
        "ci95": summary["ci95"]["cpu"] if usable else [None, None],
        "wall_ratio": headline["wall"] if usable else None,
        "wall_ci95": summary["ci95"]["wall"] if usable else [None, None],
        "total_time_ratio": headline["total_time_cpu"] if usable else None,
        "partial_runtime_ratio": None if usable else headline["cpu"],
        "explanation": summary["explanation"],
        "circuits_measured": summary["counts"]["circuits_measured"],
        "circuits": summary["counts"]["circuits"],
        "cases_measured": summary["counts"]["cases_measured"],
        "cases": summary["counts"]["cases"],
        "slices": {
            dimension: {
                str(row["value"]): {
                    "runtime_ratio": row["ratio_cpu"],
                    "ci95": row["ci95_cpu"],
                    "wall_ratio": row["ratio_wall"],
                }
                for row in rows
            }
            for dimension, rows in summary["slices"].items()
            if len(rows) > 1
        },
    }


def _fmt(value, digits=3):
    return "–" if value is None else f"{value:.{digits}f}"


def _pct(value):
    return "–" if value is None else f"{(value - 1) * 100:+.1f}%"


def _ci(pair):
    if not pair or pair[0] is None:
        return "–"
    return f"{pair[0]:.3f} – {pair[1]:.3f}"


def _share(value):
    return f"{value * 100:.2f}%"


def _weights(shares: dict) -> str:
    """``12.50% each`` when a dimension is balanced, otherwise every share."""
    if not shares:
        return "–"
    values = list(shares.values())
    if max(values) - min(values) < 1e-12:
        return f"{_share(values[0])} each ({len(values)})"
    return ", ".join(f"{name} {_share(value)}" for name, value in shares.items())


def _revision(summary: dict, arm: str) -> str:
    revision = (summary["source"].get("revisions") or {}).get(arm) or {}
    if not revision.get("git_revision"):
        return "–"
    dirty = " (dirty tree)" if revision.get("git_dirty") else ""
    return f"`{revision['git_revision'][:12]}`{dirty} from `{revision.get('source_location')}`"


def markdown(summary: dict, charts: dict | None = None) -> str:
    h = summary["headline"]
    scope = summary["profile"]
    levels = ", ".join(f"L{level}" for level in scope["levels"])
    lines = [
        "# Transpile runtime ratio (evolve / baseline)",
        "",
        f"Mode: **{summary['mode']}** · profile `{scope['name']}` "
        f"({', '.join(scope['targets'])} · {levels}) · state **{summary['state']}**",
        "",
        summary["explanation"],
        "",
        "Below 1 means evolve transpiles faster. Each block runs both arms on one host, "
        "alternating B E E B (or E B B E); only pass-manager construction and "
        "`PassManager.run` are timed.",
        "",
        "| Result | Ratio | Change | 95% CI |",
        "| --- | ---: | ---: | --- |",
        f"| **Runtime ratio (CPU, weighted)** | **{_fmt(h['cpu'])}** | {_pct(h['cpu'])} "
        f"| {_ci(summary['ci95']['cpu'])} |",
        f"| Runtime ratio (wall, weighted) | {_fmt(h['wall'])} | {_pct(h['wall'])} "
        f"| {_ci(summary['ci95']['wall'])} |",
        f"| Unweighted geometric mean over cases (CPU) | {_fmt(h['unweighted_cpu'])} "
        f"| {_pct(h['unweighted_cpu'])} | |",
        f"| Total-time ratio (CPU, sum of per-compile means) | {_fmt(h['total_time_cpu'])} "
        f"| {_pct(h['total_time_cpu'])} | |",
        f"| Pass-manager construction only (CPU) | {_fmt(h['pm'])} | {_pct(h['pm'])} | |",
        f"| `PassManager.run` only (CPU) | {_fmt(h['run'])} | {_pct(h['run'])} | |",
        "",
    ]
    for name, path in (charts or {}).items():
        lines += [f"![Runtime change by slice]({path})", ""] if name == "slice_change" else []
    counts, flags, balance = summary["counts"], summary["flags"], summary["balance"]

    # Slices.
    lines += [
        "## By slice",
        "",
        "Weighted geometric mean of the case ratios in each slice, with the comparison's "
        "weights. A case is one circuit on one target class at one level.",
        "",
        "| Slice | Ratio (CPU) | Change | 95% CI | Ratio (wall) | Cases | Circuits | Weight |",
        "| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: |",
        f"| **All inputs** | **{_fmt(h['cpu'])}** | {_pct(h['cpu'])} | {_ci(summary['ci95']['cpu'])} "
        f"| {_fmt(h['wall'])} | {counts['cases_measured']}/{counts['cases']} "
        f"| {counts['circuits_measured']}/{counts['circuits']} "
        f"| {_share(sum(c['weight'] for c in summary['cases']))} |",
    ]
    for dimension, heading, label in DIMENSIONS:
        rows = summary["slices"].get(dimension, [])
        if len(rows) < 2:
            continue
        lines.append(f"| *{heading}* | | | | | | | |")
        for row in rows:
            lines.append(
                f"| {label(row['value'])} | {_fmt(row['ratio_cpu'])} | {_pct(row['ratio_cpu'])} "
                f"| {_ci(row['ci95_cpu'])} | {_fmt(row['ratio_wall'])} "
                f"| {row['cases_measured']}/{row['cases']} "
                f"| {row['circuits_measured']}/{row['circuits']} | {_share(row['weight'])} |"
            )
    lines.append("")

    # Balance.
    effect = balance["order_effect"]
    planned, valid = balance["orders_planned"], balance["orders_valid"]
    per_case = ", ".join(
        f"{size} ({count} cases)" for size, count in balance["blocks_per_case"].items()
    )
    lines += [
        "## Balance",
        "",
        "The design is balanced when every case runs both block orders equally often and "
        "every family, target class and level carries its full weight.",
        "",
        "| Check | Value |",
        "| --- | --- |",
        f"| Blocks planned, B E E B / E B B E | {planned.get('BEEB', 0)} / {planned.get('EBBE', 0)} |",
        f"| Valid blocks, B E E B / E B B E | {valid.get('BEEB', 0)} / {valid.get('EBBE', 0)} |",
        f"| Units (case × seed) with both orders valid | {balance['units_with_both_orders']} "
        f"/ {balance['units_planned']} |",
        f"| Cases with an even order split | {balance['cases_with_even_orders']} "
        f"/ {balance['cases']} |",
        f"| Blocks per case | {per_case} |",
        f"| Order effect, B E E B ÷ E B B E within a case | {_fmt(effect['ratio'])} "
        f"(95% CI {_ci(effect['ci95'])}; {effect['cases']} cases) |",
    ]
    for dimension, heading, _label in DIMENSIONS:
        shares = balance["weights"].get(dimension, {})
        if len(shares) > 1 or dimension == "family":
            lines.append(f"| Weight by {heading.lower()} | {_weights(shares)} |")
    lines.append("")

    lines += [
        "## Coverage",
        "",
        "| Item | Value |",
        "| --- | ---: |",
        f"| Weighted circuits measured | {counts['circuits_measured']} / {counts['circuits']} |",
        f"| Weighted cases measured | {counts['cases_measured']} / {counts['cases']} |",
        f"| Circuits timed, including zero-weight duplicates | {counts['circuits_timed']} |",
        f"| Valid blocks | {counts['blocks_valid']} / {counts['blocks_planned']} |",
        f"| Timed compiles | {flags['timed_compiles']} |",
        f"| Hosts | {len(summary['hosts'])} |",
        f"| Blocks with baseline drift > 10% | {flags['drift_over_10_percent']} |",
        f"| Median absolute baseline drift | {_pct(1 + flags['median_abs_drift']) if flags['median_abs_drift'] is not None else '–'} |",
        f"| Contended compiles (wall/CPU > 1.15) | {flags['contended_compiles']} |",
        f"| Valid blocks whose output varied between repeats (same N2/D2) "
        f"| {flags.get('varying_output_blocks', 0)} |",
        "",
    ]
    lines += [
        "## Circuits",
        "",
        "Geometric mean over the circuit's cases (target class × level); `cases.csv` has "
        "one row per case.",
        "",
        "| Family | Circuit | Band | Weight | Base s/compile | Evolve s/compile | Ratio (CPU) "
        "| 95% CI | Ratio (wall) | Cases, min – max | Blocks |",
        "| --- | --- | :---: | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: |",
    ]
    for c in summary["circuits"]:
        seconds = c.get("seconds_per_compile", {})
        note = " (excluded)" if c["excluded"] else ""
        if c.get("duplicate_of"):
            note += f" (duplicate of `{c['duplicate_of']}`)"
        spread = (
            f"{c['case_ratio_min']:.3f} – {c['case_ratio_max']:.3f}"
            if c.get("case_ratio_min") is not None and c["cases"] > 1
            else "–"
        )
        lines.append(
            f"| {c['family']} | `{c['input_id']}`{note} | {c['band']} | {c['weight'] * 100:.2f}% | "
            f"{_fmt(seconds.get('baseline'), 3)} | {_fmt(seconds.get('evolve'), 3)} | "
            f"{_fmt(c.get('ratio_cpu'))} | {_ci(c.get('ci95'))} | {_fmt(c.get('ratio_wall'))} | "
            f"{spread} | {c['blocks_valid']}/{c['blocks_planned']} |"
        )
    lines.append("")
    for title, key in (
        ("By CPU model", "cpu_models"),
        ("By block order", "orders"),
        ("By core pinning", "pinning"),
    ):
        lines += [f"## {title}", "",
                  "Unweighted geometric mean of block ratios, and the same blocks against the "
                  "mean of their own case (free of which circuits ran where).", "",
                  "| Group | Blocks | Hosts | Ratio (CPU) | Within case |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for name, row in summary[key].items():
            lines.append(
                f"| {name} | {row['blocks']} | {row['hosts']} | "
                f"{_fmt(row['unweighted_block_ratio_cpu'])} | "
                f"{_pct(row['within_case_ratio_cpu'])} |"
            )
        lines.append("")
    if summary.get("varying_output"):
        lines += [
            "## Output varied between repeats",
            "",
            "In these cases two compiles of one arm with the same seed gave different output "
            "circuits with the same N2 and D2. The blocks count: the scored work is the same.",
            "",
            "| Circuit | Target | Level | Blocks |",
            "| --- | --- | ---: | ---: |",
        ]
        for row in summary["varying_output"]:
            lines.append(
                f"| `{row['input_id']}` | {row['target_class'] or ''} | {row['level'] or ''} "
                f"| {row['blocks']}/{row['blocks_valid']} |"
            )
        lines.append("")
    if summary["excluded"] or summary["missing_inputs"]:
        lines += ["## Excluded at freeze", "", "| Circuit | Reason |", "| --- | --- |"]
        for row in summary["excluded"]:
            where = f" on {row['target_class']} L{row['level']}" if row.get("target_class") else ""
            lines.append(
                f"| `{row['input_id']}`{where} | estimated block "
                f"{row['estimated_block_seconds']:.0f} s > --max-block-seconds |"
            )
        for input_id in summary["missing_inputs"]:
            lines.append(f"| `{input_id}` | not every target and level is in the source run |")
        lines.append("")
    if summary["failures"]:
        lines += ["## Failed blocks", "",
                  "| Circuit | Target | Level | Seed | Rep | Order | Status | Arm | Error |",
                  "| --- | --- | ---: | ---: | ---: | --- | --- | --- | --- |"]
        for row in summary["failures"]:
            error = (row.get("error") or "").splitlines()[0][:120] if row.get("error") else ""
            lines.append(
                f"| `{row['input_id']}` | {row.get('target_class') or ''} | "
                f"{row.get('level') or ''} | {row['seed']} | {row['replicate']} | {row['order']} | "
                f"{row['status']} | {row.get('failed_arm') or ''} | {error} |"
            )
        lines.append("")
    lines += [
        "## Run",
        "",
        "| Item | Value |",
        "| --- | --- |",
        f"| Source run | `{summary['source']['results_root']}` |",
        f"| Baseline source | {_revision(summary, 'baseline')} |",
        f"| Evolve source | {_revision(summary, 'evolve')} |",
        f"| Baseline build | `{summary['builds']['baseline'][:16]}` |",
        f"| Evolve build | `{summary['builds']['evolve'][:16]}` |",
        f"| Timing plan | `{summary['timing_plan_hash'][:16]}` |",
        "",
    ]
    return "\n".join(lines)


def _write_csv(path: Path, header, rows):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    temporary.replace(path)


def write_reports(root, summary: dict) -> dict:
    folder = Path(root) / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    blocks = summary["blocks"]
    compact = {k: v for k, v in summary.items() if k != "blocks"}
    compact["blocks"] = [
        {k: v for k, v in row.items() if k != "compiles"} for row in blocks
    ]
    paths = {
        "summary": folder / "timing_summary.json",
        "result": folder / "timing_result.json",
        "markdown": folder / "timing.md",
        "cases": folder / "cases.csv",
        "blocks": folder / "blocks.csv",
        "compiles": folder / "compiles.csv",
    }
    atomic_write_json(paths["summary"], compact)
    atomic_write_json(paths["result"], result_record(summary))
    embedded, raster_note = write_charts(folder / "charts", build_charts(summary))
    for name, path in embedded.items():
        paths[f"chart_{name}"] = path
    text = markdown(summary, {name: f"charts/{path.name}" for name, path in embedded.items()})
    if raster_note:
        text += f"\nCharts are SVG only: {raster_note}.\n"
    temporary = paths["markdown"].with_suffix(".md.tmp")
    temporary.write_text(text)
    temporary.replace(paths["markdown"])
    _write_csv(
        paths["cases"],
        ["input_id", "target_class", "level", "family", "band", "weight", "supplemental",
         "duplicate_of", "baseline_s_per_compile", "evolve_s_per_compile", "ratio_cpu",
         "ci95_low", "ci95_high", "ratio_wall", "ratio_pm", "ratio_run", "block_ratio_min",
         "block_ratio_max", "blocks_valid", "blocks_planned", "case_id"],
        [
            [
                c["input_id"], c["target_class"], c["level"], c["family"], c["band"], c["weight"],
                c["supplemental"], c["duplicate_of"] or "",
                c.get("seconds_per_compile", {}).get("baseline"),
                c.get("seconds_per_compile", {}).get("evolve"), c.get("ratio_cpu"),
                (c.get("ci95") or [None, None])[0], (c.get("ci95") or [None, None])[1],
                c.get("ratio_wall"), c.get("ratio_pm"), c.get("ratio_run"),
                c.get("block_ratio_min"), c.get("block_ratio_max"), c["blocks_valid"],
                c["blocks_planned"], c["case_id"],
            ]
            for c in summary["cases"]
        ],
    )
    cases = {c["case_id"]: c for c in summary["cases"]}
    block_rows = []
    compile_rows = []
    for row in blocks:
        metrics = row.get("metrics") or {}
        host = row.get("host") or {}
        case = cases.get(row.get("case_id"), {})
        block_rows.append(
            [
                row["block_id"], row["input_id"], case.get("target_class"), case.get("level"),
                case.get("family", ""), case.get("band", ""), row["seed"], row["replicate"],
                row["order"], row.get("cycles"), row["status"], host.get("hostname"),
                host.get("cpu_model"), (row.get("pinning") or {}).get("policy"),
                metrics.get("B_cpu"), metrics.get("E_cpu"),
                None if metrics.get("log_cpu") is None else math.exp(metrics["log_cpu"]),
                None if metrics.get("log_wall") is None else math.exp(metrics["log_wall"]),
                metrics.get("drift"), metrics.get("contended_compiles"),
                (row.get("error") or "").splitlines()[0] if row.get("error") else "",
            ]
        )
        for item in row.get("compiles", []):
            compile_rows.append(
                [
                    row["block_id"], row["input_id"], case.get("target_class"), case.get("level"),
                    row["seed"], row["order"], item["cycle"],
                    item["position"], item["arm"], item["pm_cpu_ns"] / 1e9,
                    item["run_cpu_ns"] / 1e9, item["pm_wall_ns"] / 1e9, item["run_wall_ns"] / 1e9,
                    item.get("ctx_involuntary"), item.get("rss_bytes"), item.get("N2"),
                    item.get("D2"),
                ]
            )
    _write_csv(
        paths["blocks"],
        ["block_id", "input_id", "target_class", "level", "family", "band", "seed", "replicate",
         "order", "cycles", "status", "host", "cpu_model", "pinning", "baseline_cpu_s",
         "evolve_cpu_s", "ratio_cpu", "ratio_wall", "baseline_drift", "contended_compiles",
         "error"],
        block_rows,
    )
    _write_csv(
        paths["compiles"],
        ["block_id", "input_id", "target_class", "level", "seed", "order", "cycle", "position",
         "arm", "pm_cpu_s", "run_cpu_s", "pm_wall_s", "run_wall_s", "ctx_involuntary",
         "rss_bytes", "N2", "D2"],
        compile_rows,
    )
    return paths
