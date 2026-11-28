"""Units -> ABBA blocks -> small LSF jobs; the frozen timing plan."""

from __future__ import annotations

from collections import Counter, defaultdict
import math
from pathlib import Path

from benchpress_compare.identity import (
    atomic_write_json,
    canonical_hash,
    file_hash,
    read_json,
)
from benchpress_compare.weights import (
    WeightError,
    assign_case_weights,
    audit_case_weights,
    fraction_record,
    read_fraction,
)

from .common import (
    ARMS,
    ORDER_NAMES,
    SERVER_SCRIPT,
    SLICE_DIMENSIONS,
    TimingError,
    code_hash,
    load_timing_profiles,
)
from .source import (
    build_record,
    committed_metrics,
    committed_records,
    open_source,
    reference_times,
    select_cases,
    source_revision,
    structural_duplicates,
)

PLAN_NAME = "timing-plan.json"
DIGEST_NAME = "timing-plan.sha256"
# Overrides accepted from the command line; everything else comes from the profile.
OVERRIDABLE = (
    "seeds",
    "replicates",
    "job_target_seconds",
    "max_block_seconds",
    "job_wall_cap_seconds",
    "worker_memory_gb",
    "compile_timeout_factor",
)


def resolve_parameters(profile_name: str, overrides: dict | None = None) -> dict:
    profiles = load_timing_profiles()
    if profile_name not in profiles["profiles"]:
        raise TimingError(
            f"Unknown timing profile {profile_name!r}; choose from {sorted(profiles['profiles'])}"
        )
    profile = profiles["profiles"][profile_name]
    params = {**profiles["defaults"], **profile.get("parameters", {})}
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key not in OVERRIDABLE:
            raise TimingError(f"Unknown timing parameter: {key}")
        if not isinstance(value, (int, float)) or value <= 0:
            raise TimingError(f"{key} must be positive")
        params["timeout_factor" if key == "compile_timeout_factor" else key] = value
    for key in ("replicates", "replicates_fast", "replicates_slow"):
        if params.get(key) and int(params[key]) % 2:
            raise TimingError(
                f"{key} must be even: every unit runs B E E B and E B B E equally often"
            )
    targets, levels = list(profile["targets"]), list(profile["levels"])
    tables = profiles.get("reference_seconds", {})
    return {
        "name": profile_name,
        "description": profile.get("description", ""),
        "inputs_from_profile": profile.get("inputs_from_profile"),
        "input_ids": profile.get("input_ids"),
        "targets": targets,
        "levels": levels,
        # Worker memory budget for the few circuits that need more than the default.
        "memory_gb": dict(profile.get("memory_gb", {})),
        "parameters": params,
        "reference_seconds": {
            f"{target}/{level}": tables.get(f"{target}/{level}", {})
            for target in targets
            for level in levels
        },
    }


def block_shape(t_baseline: float, t_evolve: float, params: dict) -> dict:
    """Cycles, warm-up, replicates, time estimate and timeout for one unit."""
    t_ref = max(t_baseline, t_evolve)
    cycle = 2 * t_baseline + 2 * t_evolve
    cycles = max(
        1, min(params["max_cycles"], math.ceil(params["min_block_timed_seconds"] / max(cycle, 1e-3)))
    )
    warm = t_ref <= params["warm_block_max_seconds"]
    timed = cycles * cycle + (t_baseline + t_evolve if warm else 0)
    estimate = (
        timed * (1 + params["untimed_overhead_fraction"])
        + params["per_compile_overhead_seconds"] * 4 * cycles
        + params["per_block_overhead_seconds"]
    )
    if params.get("replicates"):
        replicates = int(params["replicates"])
    else:
        replicates = (
            params["replicates_fast"]
            if t_ref < params["fast_threshold_seconds"]
            else params["replicates_slow"]
        )
    return {
        "cycles": cycles,
        "warm": warm,
        "replicates": replicates,
        "estimated_seconds": round(estimate, 3),
        # No per-compile timeout unless the profile or command line sets one.
        "compile_timeout_seconds": round(
            max(params["timeout_factor"] * t_ref, params["timeout_min_seconds"]), 3
        )
        if params.get("timeout_factor")
        else None,
    }


def build_blocks(cases, references, params, memory=None) -> tuple[list[dict], list[dict]]:
    blocks, excluded = [], []
    for case in cases:
        ref = references[case["case_id"]]
        shape = block_shape(ref["baseline"], ref["evolve"], params)
        limit = params.get("max_block_seconds")
        if limit and shape["estimated_seconds"] > limit:
            excluded.append(
                {
                    "input_id": case["input_id"],
                    "case_id": case["case_id"],
                    "target_class": case.get("target_class"),
                    "level": case["level"],
                    "estimated_block_seconds": shape["estimated_seconds"],
                    "reason": "exceeds_max_block_seconds",
                }
            )
            continue
        seeds = case["seeds"][: int(params["seeds"])]
        if len(seeds) < int(params["seeds"]):
            raise TimingError(f"Source case {case['input_id']} has only {len(seeds)} seeds")
        start = int(case["case_id"][:8], 16) % 2
        for seed_index, seed in enumerate(seeds):
            for replicate in range(shape["replicates"]):
                order = ORDER_NAMES[(start + seed_index + replicate) % 2]
                key = {"case_id": case["case_id"], "seed": seed, "replicate": replicate}
                blocks.append(
                    {
                        "block_id": canonical_hash(key)[:20],
                        "case_id": case["case_id"],
                        "input_id": case["input_id"],
                        "seed": seed,
                        "seed_index": seed_index,
                        "replicate": replicate,
                        "order": order,
                        "level": case["level"],
                        "target_class": case.get("target_class"),
                        "memory_gb": max(
                            params["worker_memory_gb"], (memory or {}).get(case["input_id"], 0)
                        ),
                        **shape,
                    }
                )
    return blocks, excluded


def balance_audit(cases, blocks) -> dict:
    """Check and describe the order balance of a frozen schedule.

    Every unit (case x seed) must run B E E B and E B B E equally often, in
    different jobs. Position effects then cancel inside every case, and so
    inside every slice and in the headline, whatever the weights.
    """
    by_unit, by_case = defaultdict(Counter), defaultdict(Counter)
    for block in blocks:
        by_unit[block["case_id"], block["seed"]][block["order"]] += 1
        by_case[block["case_id"]][block["order"]] += 1
    uneven = [unit for unit, counts in by_unit.items() if len(set(counts.values())) != 1
              or set(counts) != set(ORDER_NAMES)]
    if uneven:
        raise TimingError(
            f"Unbalanced schedule: {len(uneven)} unit(s) do not run both orders equally often"
        )
    lookup = {case["case_id"]: case for case in cases}
    slices = {}
    for dimension in SLICE_DIMENSIONS:
        counts = defaultdict(Counter)
        for case_id, orders in by_case.items():
            if dimension in lookup[case_id]:
                counts[str(lookup[case_id][dimension])].update(orders)
        slices[dimension] = {name: dict(sorted(counts[name].items())) for name in sorted(counts)}
    sizes = Counter(sum(counts.values()) for counts in by_case.values())
    return {
        "orders": {name: sum(counts[name] for counts in by_case.values()) for name in ORDER_NAMES},
        "units": len(by_unit),
        "units_with_both_orders": len(by_unit) - len(uneven),
        "blocks_per_case": {str(size): count for size, count in sorted(sizes.items())},
        "slices": slices,
    }


def pack_jobs(blocks: list[dict], params: dict) -> list[dict]:
    """First-fit-decreasing packing; one unit never appears twice in a job.

    Blocks with different worker memory budgets never share a job, so only
    the few jobs that hold a large circuit reserve a large amount of memory.
    """
    target = params["job_target_seconds"]
    ordered = sorted(blocks, key=lambda b: (-b["estimated_seconds"], b["block_id"]))
    bins: list[dict] = []
    for block in ordered:
        unit = (block["case_id"], block["seed"])
        memory = block.get("memory_gb", params["worker_memory_gb"])
        placed = False
        if block["estimated_seconds"] <= target:
            for job in bins:
                if (
                    not job["alone"]
                    and job["memory"] == memory
                    and job["load"] + block["estimated_seconds"] <= target
                    and unit not in job["units"]
                ):
                    job["blocks"].append(block)
                    job["load"] += block["estimated_seconds"]
                    job["units"].add(unit)
                    placed = True
                    break
        if not placed:
            bins.append(
                {
                    "blocks": [block],
                    "load": block["estimated_seconds"],
                    "units": {unit},
                    "memory": memory,
                    "alone": block["estimated_seconds"] > target,
                }
            )
    jobs = []
    for index, job in enumerate(bins):
        # A deterministic but circuit-mixing order inside the job.
        rows = sorted(job["blocks"], key=lambda b: canonical_hash([index, b["block_id"]]))
        estimate = job["load"] + params["job_startup_seconds"]
        jobs.append(
            {
                "job_index": index,
                "block_ids": [row["block_id"] for row in rows],
                "estimated_seconds": round(estimate, 3),
                # None: no job time limit of our own; the site's maximum applies.
                "wall_seconds": int(
                    min(params["job_wall_cap_seconds"], math.ceil(2 * estimate + 120))
                )
                if params.get("job_wall_cap_seconds")
                else None,
                # Per arm server, and for the whole job (two servers and the supervisor).
                "worker_memory_gb": job["memory"],
                "memory_gb": 2 * job["memory"] + params["supervisor_memory_gb"],
            }
        )
    return jobs


def build_plan(
    *,
    from_run,
    profile_name: str,
    overrides: dict | None = None,
    aa: bool = False,
    allow_missing: bool = False,
) -> dict:
    source_root, source_plan = open_source(from_run)
    profile = resolve_parameters(profile_name, overrides)
    params = profile["parameters"]
    cases, missing = select_cases(source_plan, profile, allow_missing=allow_missing)
    # Weights: the comparison's own allocation over the selected inputs, so each
    # family, target class and level carries the same mass as in the N2/D2 score.
    duplicates = structural_duplicates(cases)
    dimensions = {"targets": tuple(profile["targets"]), "levels": tuple(profile["levels"])}
    try:
        cases = assign_case_weights(
            [dict(case, supplemental=case["input_id"] in duplicates) for case in cases],
            require_all_families=False,
            **dimensions,
        )
        weights_audit = audit_case_weights(cases, require_all_families=False, **dimensions)
    except WeightError as exc:
        raise TimingError(f"The selected cases cannot carry balanced weights: {exc}") from exc
    records = committed_records(source_root, source_plan, {case["case_id"] for case in cases})
    references = reference_times(
        cases,
        records,
        profile["reference_seconds"],
        params["default_reference_seconds"],
        prefer=params.get("reference_source", "source-run"),
    )
    blocks, excluded = build_blocks(cases, references, params, profile["memory_gb"])
    if not blocks:
        raise TimingError("Every unit exceeds --max-block-seconds; nothing to measure")
    balance = balance_audit(cases, blocks)
    jobs = pack_jobs(blocks, params)
    builds = {arm: build_record(source_plan["builds"][arm]) for arm in ARMS}
    revisions = {arm: source_revision(source_plan["builds"][arm]) for arm in ARMS}
    if aa:
        builds["evolve"] = dict(builds["baseline"])
        revisions["evolve"] = revisions["baseline"]
    measured_cases = {block["case_id"] for block in blocks}
    weighted = [case for case in cases if not case["supplemental"]]
    configurations = len(profile["targets"]) * len(profile["levels"])
    input_weights = {
        case["input_id"]: fraction_record(read_fraction(case["weight"]) * configurations)
        for case in weighted
    }
    metrics = committed_metrics(records)
    if aa:
        # Both servers run the baseline build, so both compare with baseline.
        metrics = {
            key.rsplit("/", 1)[0] + "/" + arm: value
            for key, value in metrics.items()
            if key.endswith("/baseline")
            for arm in ARMS
        }
    runtime_profile = cases[0]["runtime_profile"]
    plan = {
        "schema_version": 2,
        "kind": "benchpress-timing-plan",
        "mode": "aa" if aa else "comparison",
        "source": {
            "results_root": str(source_root),
            "plan_hash": source_plan["plan_hash"],
            "profile": source_plan.get("profile"),
            "design": source_plan.get("design"),
            "revisions": revisions,
        },
        "profile": profile,
        "builds": builds,
        "runtime_profile": runtime_profile,
        "server_script": str(SERVER_SCRIPT),
        "server_script_hash": file_hash(SERVER_SCRIPT),
        "code_hash": code_hash(),
        "cases": [
            {
                key: case[key]
                for key in (
                    "case_id",
                    "input_id",
                    "family",
                    "band",
                    "recipe",
                    "level",
                    "target_class",
                    "target_id",
                    "fixture_path",
                    "fixture_hash",
                    "target_path",
                    "target_hash",
                    "active_width",
                    "weight",
                    "supplemental",
                )
                if key in case
            }
            | {
                "duplicate_of": duplicates.get(case["input_id"]),
                "reference": references[case["case_id"]],
                "measured": case["case_id"] in measured_cases,
            }
            for case in cases
        ],
        "weights": input_weights,
        "weights_audit": weights_audit,
        "balance": balance,
        "complete_eight_family": len({case["family"] for case in weighted}) == 8,
        "missing_inputs": missing,
        "excluded": excluded,
        "allow_missing": bool(allow_missing),
        "reduced": bool(missing or excluded),
        "committed_metrics": metrics,
        "blocks": blocks,
        "jobs": jobs,
        "expected_counts": {
            "circuits": len({case["input_id"] for case in cases}),
            "weighted_circuits": len(input_weights),
            "cases": len(cases),
            "weighted_cases": len(weighted),
            "blocks": len(blocks),
            "jobs": len(jobs),
            "estimated_cpu_seconds": round(sum(job["estimated_seconds"] for job in jobs), 1),
            "longest_job_seconds": max(job["estimated_seconds"] for job in jobs),
        },
    }
    if any(case.get("runtime_profile") != runtime_profile for case in cases):
        raise TimingError("Selected cases do not share one runtime profile")
    plan["timing_plan_hash"] = canonical_hash(plan)
    return plan


def write_plan(root: Path, plan: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / DIGEST_NAME).write_text(plan["timing_plan_hash"] + "\n")
    atomic_write_json(root / PLAN_NAME, plan)


def verify_timing_plan(root, *, check_code: bool = True) -> dict:
    root = Path(root)
    path = root / PLAN_NAME
    if not path.is_file():
        raise TimingError(f"No timing plan in {root}")
    plan = read_json(path)
    claimed = plan.get("timing_plan_hash")
    actual = canonical_hash({k: v for k, v in plan.items() if k != "timing_plan_hash"})
    if claimed != actual or (root / DIGEST_NAME).read_text().strip() != claimed:
        raise TimingError("Timing plan identity mismatch")
    if check_code and plan["code_hash"] != code_hash():
        raise TimingError(
            "Timing implementation changed after the plan was frozen; use a new --timing-root"
        )
    return plan


__all__ = [
    "build_plan",
    "write_plan",
    "verify_timing_plan",
    "resolve_parameters",
    "block_shape",
    "build_blocks",
    "balance_audit",
    "pack_jobs",
]
