"""Command line of the timing mode: ``python -m benchpress_timing <command>``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from benchpress_compare.errors import CompareError, ExitCode
from benchpress_compare.identity import atomic_write_json, read_json

from .common import TimingError, read_status

DESCRIPTION = """Measure the transpile runtime ratio evolve / baseline with interleaved
ABBA blocks on one host per job. Reuses the builds, fixtures and targets of a
prepared benchpress-compare results root (--from-run), which is only read.
The default profile times every circuit of the Full profile on all three
targets at both levels."""


def parser():
    root = argparse.ArgumentParser(prog="python -m benchpress_timing", description=DESCRIPTION)
    commands = root.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Freeze a timing plan and measure (or continue)")
    run.add_argument("--timing-root", required=True)
    run.add_argument("--from-run", help="Prepared benchpress-compare results root (read-only)")
    run.add_argument(
        "--profile",
        default="full",
        help="Timing profile: full (default), evolve-hh-l2, small-hh-l2, smoke, smoke-full",
    )
    run.add_argument("--executor", choices=("local", "lsf"), default="local")
    run.add_argument("--lsf-config")
    run.add_argument("--workers", type=int, default=2, help="Local executor: concurrent jobs")
    run.add_argument("--aa", action="store_true", help="A/A: run the baseline build in both slots")
    run.add_argument("--seeds", type=int)
    run.add_argument(
        "--replicates", type=int, help="Blocks per seed for every case (even: half per order)"
    )
    run.add_argument("--job-target-seconds", type=float)
    run.add_argument(
        "--job-wall-cap-seconds", type=float, help="Opt-in job time limit (default: none)"
    )
    run.add_argument(
        "--max-block-seconds", type=float, help="Opt-in: leave out units with longer blocks"
    )
    run.add_argument(
        "--compile-timeout-factor",
        type=float,
        help="Opt-in: fail a compile after this many times its reference time (default: none)",
    )
    run.add_argument("--worker-memory-gb", type=float)
    run.add_argument("--allow-missing", action="store_true")
    run.add_argument("--infrastructure-retries", type=int, default=1)
    run.add_argument("--plan-only", action="store_true", help="Freeze the plan and stop")
    run.add_argument("--wait", action="store_true", help="LSF: follow the controller")
    controller = commands.add_parser("_controller")
    controller.add_argument("--timing-root", required=True)
    for name, text in (
        ("resume", "Continue a run from its saved request"),
        ("status", "Print run status"),
        ("result", "Print timing_result.json"),
        ("report", "Rebuild the reports offline"),
        ("cancel", "Cancel the run"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--timing-root", required=True)
        if name == "resume":
            command.add_argument("--wait", action="store_true")
    compare = commands.add_parser(
        "compare", help="Compare two finished timing runs slice by slice"
    )
    compare.add_argument("--timing-root", required=True, help="Run A")
    compare.add_argument("--against", required=True, help="Run B, the reference")
    compare.add_argument("--output", help="Directory for compare.md, compare.json and the chart "
                         "(default: <timing-root>/reports/compare/<name of --against>)")
    compare.add_argument("--label-a", help="Short name of run A (default: its evolve revision)")
    compare.add_argument("--label-b", help="Short name of run B (default: its evolve revision)")
    reference = commands.add_parser(
        "reference",
        help="Print reference seconds per circuit, for every target class and level, "
        "from a finished comparison run",
    )
    reference.add_argument("--from-run", required=True)
    return root


def _print(value):
    print(json.dumps(value, indent=2, sort_keys=True, allow_nan=False))


def _freeze(args, root: Path) -> dict:
    from .schedule import build_plan, verify_timing_plan, write_plan

    overrides = {
        "seeds": args.seeds,
        "replicates": args.replicates,
        "job_target_seconds": args.job_target_seconds,
        "job_wall_cap_seconds": args.job_wall_cap_seconds,
        "max_block_seconds": args.max_block_seconds,
        "worker_memory_gb": args.worker_memory_gb,
        "compile_timeout_factor": args.compile_timeout_factor,
    }
    request = {
        "schema_version": 1,
        "executor": args.executor,
        "lsf_config": str(Path(args.lsf_config).resolve()) if args.lsf_config else None,
        "workers": args.workers,
        "infrastructure_retries": args.infrastructure_retries,
        "python": sys.executable,
        "from_run": str(Path(args.from_run).resolve()) if args.from_run else None,
        "profile": args.profile,
        "aa": args.aa,
        "allow_missing": args.allow_missing,
        "overrides": overrides,
    }
    if args.executor == "lsf" and not args.lsf_config:
        raise TimingError("--executor lsf requires --lsf-config")
    if (root / "timing-plan.json").exists():
        saved = read_json(root / "request.json")
        supplied = {k: v for k, v in request.items() if k != "python"}
        if {k: v for k, v in saved.items() if k != "python"} != supplied:
            raise TimingError("This timing root was frozen with other options; use a new one")
        return verify_timing_plan(root)
    if not args.from_run:
        raise TimingError("A new timing run requires --from-run")
    source = Path(args.from_run).resolve()
    if root == source or source in root.parents:
        raise TimingError("--timing-root must not be inside the source results root")
    if root.exists() and any(root.iterdir()):
        raise TimingError(f"New --timing-root must be empty: {root}")
    if args.executor == "lsf":
        from .controller import read_timing_site

        read_timing_site(request["lsf_config"])
    plan = build_plan(
        from_run=source,
        profile_name=args.profile,
        overrides=overrides,
        aa=args.aa,
        allow_missing=args.allow_missing,
    )
    root.mkdir(parents=True, exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    atomic_write_json(root / "request.json", request)
    write_plan(root, plan)
    from .common import write_status

    write_status(root, "FROZEN", blocks_planned=len(plan["blocks"]), jobs_planned=len(plan["jobs"]))
    return plan


def _launch(root: Path, *, wait: bool) -> int:
    from .controller import collect, follow, submit_controller

    request = read_json(root / "request.json")
    if request["executor"] == "lsf":
        job = submit_controller(root)
        _print({"controller_job_id": job.get("job_id"), "status": job["status"],
                "timing_root": str(root)})
        if wait:
            state = follow(root, job)
            return 0 if state == "COMPLETE" else int(ExitCode.COLLECTION)
        return 0
    state = collect(root)
    _print({"status": state, "timing_root": str(root),
            "report": str(root / "reports/timing.md")})
    return 0 if state == "COMPLETE" else int(ExitCode.COLLECTION)


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "reference":
            from .source import committed_records, open_source, reference_times

            source_root, plan = open_source(args.from_run)
            cases = plan["cases"]
            records = committed_records(source_root, plan, {c["case_id"] for c in cases})
            times = reference_times(cases, records, {}, 0)
            table = {}
            for case in cases:
                entry = times[case["case_id"]]
                if entry["baseline_source"] == "source-run":
                    table.setdefault(f"{case['target_class']}/{case['level']}", {})[
                        case["input_id"]
                    ] = round(max(entry["baseline"], entry["evolve"]), 3)
            _print(table)
            return 0
        if args.command == "compare":
            from .compare import compare_runs, load_run, write_comparison

            run_a, run_b = load_run(args.timing_root), load_run(args.against)
            output = (
                Path(args.output).expanduser().resolve()
                if args.output
                else run_a["root"] / "reports" / "compare" / run_b["root"].name
            )
            comparison = compare_runs(
                run_a, run_b, label_a=args.label_a, label_b=args.label_b
            )
            paths = write_comparison(output, comparison)
            headline = comparison["headline"]["cpu"]
            _print(
                {
                    "a_over_b": headline["a_over_b"],
                    "ci95": headline["a_over_b_ci95"],
                    "a": headline["a"],
                    "b": headline["b"],
                    **{key: str(value) for key, value in paths.items()},
                }
            )
            return 0
        root = Path(args.timing_root).expanduser().resolve()
        if args.command == "run":
            plan = _freeze(args, root)
            if args.plan_only:
                _print(
                    {
                        "status": "FROZEN",
                        "timing_root": str(root),
                        **plan["expected_counts"],
                        "balance": {
                            key: plan.get("balance", {}).get(key)
                            for key in ("orders", "units_with_both_orders", "blocks_per_case")
                        },
                    }
                )
                return 0
            return _launch(root, wait=args.wait)
        if args.command == "resume":
            from .schedule import verify_timing_plan

            verify_timing_plan(root)
            return _launch(root, wait=args.wait)
        if args.command == "_controller":
            from .controller import collect

            state = collect(root)
            return 0 if state == "COMPLETE" else int(ExitCode.COLLECTION)
        if args.command == "status":
            _print(read_status(root))
            return 0
        if args.command == "result":
            path = root / "reports/timing_result.json"
            if path.exists():
                _print(read_json(path))
            else:
                _print({"state": "pending", "run_status": read_status(root)["status"]})
            return 0
        if args.command == "report":
            from .controller import collect_rows
            from .report import build_summary, write_reports
            from .schedule import verify_timing_plan

            plan = verify_timing_plan(root, check_code=False)
            request = read_json(root / "request.json")
            rows = collect_rows(root, plan, int(request.get("infrastructure_retries", 1)))
            paths = write_reports(root, build_summary(plan, rows))
            _print({key: str(value) for key, value in paths.items()})
            return 0
        if args.command == "cancel":
            from .controller import cancel

            _print(cancel(root))
            return 0
    except CompareError as exc:
        print(f"benchpress-timing: {exc}", file=sys.stderr)
        return int(exc.exit_code)
    except (OSError, ValueError) as exc:
        print(f"benchpress-timing: {exc}", file=sys.stderr)
        return int(ExitCode.CONFIGURATION)
    except KeyboardInterrupt:
        print("Interrupted; finished blocks are preserved. Use resume.", file=sys.stderr)
        return int(ExitCode.INTERRUPTED)
    return 0
