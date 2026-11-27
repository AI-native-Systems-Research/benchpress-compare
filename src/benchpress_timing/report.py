"""Timing reports: timing.md, timing_summary.json, timing_result.json and CSVs."""

from __future__ import annotations

import csv
import math
import time
from pathlib import Path

from benchpress_compare.identity import atomic_write_json

from .stats import summarize


def build_summary(plan: dict, rows: list[dict]) -> dict:
    model = summarize(plan, rows)
    return {
        "schema_version": 1,
        "kind": "benchpress-timing-summary",
        "generated_at": time.time(),
        "mode": plan["mode"],
        "timing_plan_hash": plan["timing_plan_hash"],
        "source": plan["source"],
        "profile": {k: plan["profile"][k] for k in ("name", "target_class", "level")},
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
    }


def _fmt(value, digits=3):
    return "–" if value is None else f"{value:.{digits}f}"


def _pct(value):
    return "–" if value is None else f"{(value - 1) * 100:+.1f}%"


def _ci(pair):
    if not pair or pair[0] is None:
        return "–"
    return f"{pair[0]:.3f} – {pair[1]:.3f}"


def markdown(summary: dict) -> str:
    h = summary["headline"]
    lines = [
        "# Transpile runtime ratio (evolve / baseline)",
        "",
        f"Mode: **{summary['mode']}** · profile `{summary['profile']['name']}` "
        f"({summary['profile']['target_class']}, L{summary['profile']['level']}) · "
        f"state **{summary['state']}**",
        "",
        summary["explanation"],
        "",
        "Below 1 means evolve transpiles faster. Each block runs both arms on one host, "
        "alternating B E E B (or E B B E); only pass-manager construction and "
        "`PassManager.run` are timed.",
        "",
        "| Result | Ratio | Change | 95% CI |",
        "| --- | ---: | ---: | --- |",
        f"| **Runtime ratio (CPU, family-weighted)** | **{_fmt(h['cpu'])}** | {_pct(h['cpu'])} "
        f"| {_ci(summary['ci95']['cpu'])} |",
        f"| Runtime ratio (wall, family-weighted) | {_fmt(h['wall'])} | {_pct(h['wall'])} "
        f"| {_ci(summary['ci95']['wall'])} |",
        f"| Unweighted geometric mean (CPU) | {_fmt(h['unweighted_cpu'])} "
        f"| {_pct(h['unweighted_cpu'])} | |",
        f"| Total-time ratio (CPU, sum of per-compile means) | {_fmt(h['total_time_cpu'])} "
        f"| {_pct(h['total_time_cpu'])} | |",
        f"| Pass-manager construction only (CPU) | {_fmt(h['pm'])} | {_pct(h['pm'])} | |",
        f"| `PassManager.run` only (CPU) | {_fmt(h['run'])} | {_pct(h['run'])} | |",
        "",
    ]
    counts, flags = summary["counts"], summary["flags"]
    lines += [
        "## Coverage",
        "",
        "| Item | Value |",
        "| --- | ---: |",
        f"| Circuits measured | {counts['circuits_measured']} / {counts['circuits']} |",
        f"| Valid blocks | {counts['blocks_valid']} / {counts['blocks_planned']} |",
        f"| Timed compiles | {flags['timed_compiles']} |",
        f"| Hosts | {len(summary['hosts'])} |",
        f"| Blocks with baseline drift > 10% | {flags['drift_over_10_percent']} |",
        f"| Median absolute baseline drift | {_pct(1 + flags['median_abs_drift']) if flags['median_abs_drift'] is not None else '–'} |",
        f"| Contended compiles (wall/CPU > 1.15) | {flags['contended_compiles']} |",
        "",
    ]
    for title, key in (("By family", "families"), ("By band", "bands")):
        lines += [f"## {title}", "", "| Group | Ratio (CPU) | Change | Circuits | Weight |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for name, row in summary[key].items():
            lines.append(
                f"| {name} | {_fmt(row['ratio_cpu'])} | {_pct(row['ratio_cpu'])} | "
                f"{row['circuits']} | {row['weight'] * 100:.2f}% |"
            )
        lines.append("")
    lines += [
        "## Circuits",
        "",
        "| Family | Circuit | Band | Weight | Base s/compile | Evolve s/compile | Ratio (CPU) "
        "| 95% CI | Ratio (wall) | Blocks |",
        "| --- | --- | :---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ]
    for c in summary["circuits"]:
        seconds = c.get("seconds_per_compile", {})
        note = " (excluded)" if c["excluded"] else ""
        lines.append(
            f"| {c['family']} | `{c['input_id']}`{note} | {c['band']} | {c['weight'] * 100:.2f}% | "
            f"{_fmt(seconds.get('baseline'), 3)} | {_fmt(seconds.get('evolve'), 3)} | "
            f"{_fmt(c.get('ratio_cpu'))} | {_ci(c.get('ci95'))} | {_fmt(c.get('ratio_wall'))} | "
            f"{c['blocks_valid']}/{c['blocks_planned']} |"
        )
    lines.append("")
    for title, key in (
        ("By CPU model", "cpu_models"),
        ("By block order", "orders"),
        ("By core pinning", "pinning"),
    ):
        lines += [f"## {title}", "", "Unweighted geometric mean of block ratios.", "",
                  "| Group | Blocks | Hosts | Ratio (CPU) |", "| --- | ---: | ---: | ---: |"]
        for name, row in summary[key].items():
            lines.append(
                f"| {name} | {row['blocks']} | {row['hosts']} | "
                f"{_fmt(row['unweighted_block_ratio_cpu'])} |"
            )
        lines.append("")
    if summary["excluded"] or summary["missing_inputs"]:
        lines += ["## Excluded at freeze", "", "| Circuit | Reason |", "| --- | --- |"]
        for row in summary["excluded"]:
            lines.append(
                f"| `{row['input_id']}` | estimated block {row['estimated_block_seconds']:.0f} s "
                "> --max-block-seconds |"
            )
        for input_id in summary["missing_inputs"]:
            lines.append(f"| `{input_id}` | no matching case in the source run |")
        lines.append("")
    if summary["failures"]:
        lines += ["## Failed blocks", "", "| Circuit | Seed | Rep | Order | Status | Arm | Error |",
                  "| --- | ---: | ---: | --- | --- | --- | --- |"]
        for row in summary["failures"]:
            error = (row.get("error") or "").splitlines()[0][:120] if row.get("error") else ""
            lines.append(
                f"| `{row['input_id']}` | {row['seed']} | {row['replicate']} | {row['order']} | "
                f"{row['status']} | {row.get('failed_arm') or ''} | {error} |"
            )
        lines.append("")
    lines += [
        "## Run",
        "",
        "| Item | Value |",
        "| --- | --- |",
        f"| Source run | `{summary['source']['results_root']}` |",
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
        "blocks": folder / "blocks.csv",
        "compiles": folder / "compiles.csv",
    }
    atomic_write_json(paths["summary"], compact)
    atomic_write_json(paths["result"], result_record(summary))
    temporary = paths["markdown"].with_suffix(".md.tmp")
    temporary.write_text(markdown(summary))
    temporary.replace(paths["markdown"])
    families = {c["input_id"]: (c["family"], c["band"]) for c in summary["circuits"]}
    block_rows = []
    compile_rows = []
    for row in blocks:
        metrics = row.get("metrics") or {}
        host = row.get("host") or {}
        family, band = families.get(row["input_id"], ("", ""))
        block_rows.append(
            [
                row["block_id"], row["input_id"], family, band, row["seed"], row["replicate"],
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
                    row["block_id"], row["input_id"], row["seed"], row["order"], item["cycle"],
                    item["position"], item["arm"], item["pm_cpu_ns"] / 1e9,
                    item["run_cpu_ns"] / 1e9, item["pm_wall_ns"] / 1e9, item["run_wall_ns"] / 1e9,
                    item.get("ctx_involuntary"), item.get("rss_bytes"), item.get("N2"),
                    item.get("D2"),
                ]
            )
    _write_csv(
        paths["blocks"],
        ["block_id", "input_id", "family", "band", "seed", "replicate", "order", "cycles",
         "status", "host", "cpu_model", "pinning", "baseline_cpu_s", "evolve_cpu_s",
         "ratio_cpu", "ratio_wall", "baseline_drift", "contended_compiles", "error"],
        block_rows,
    )
    _write_csv(
        paths["compiles"],
        ["block_id", "input_id", "seed", "order", "cycle", "position", "arm", "pm_cpu_s",
         "run_cpu_s", "pm_wall_s", "run_wall_s", "ctx_involuntary", "rss_bytes", "N2", "D2"],
        compile_rows,
    )
    return paths
