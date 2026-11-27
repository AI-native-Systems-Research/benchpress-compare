"""Read-only access to a prepared comparison run (``--from-run``).

Nothing here writes to, or takes a lease on, the source results root.
"""

from __future__ import annotations

from pathlib import Path
import statistics

from benchpress_compare.identity import file_hash
from benchpress_compare.orchestrator import verify_plan
from benchpress_compare.profiles import load_profile
from benchpress_compare.store import verify_bundle

from .common import ARMS, TimingError


def open_source(root) -> tuple[Path, dict]:
    root = Path(root).expanduser().resolve()
    if not (root / "plan.json").is_file():
        raise TimingError(f"--from-run needs a FROZEN results root with plan.json: {root}")
    plan = verify_plan(root, check_harness=False)
    for arm in ARMS:
        build = plan["builds"][arm]
        if not Path(build["env_python"]).is_file():
            raise TimingError(f"{arm} environment is missing: {build['env_python']}")
        if not Path(build.get("manifest_path", "")).is_file():
            raise TimingError(f"{arm} build manifest is missing: {build.get('manifest_path')}")
    return root, plan


def build_record(build: dict) -> dict:
    return {
        "build_id": build.get("build_id", build["build_key"]),
        "env_python": build["env_python"],
        "manifest_path": build["manifest_path"],
        "manifest_hash": file_hash(build["manifest_path"]),
        "wheel_hash": build.get("wheel_hash"),
    }


def profile_inputs(profile: dict) -> list[str]:
    if profile.get("input_ids"):
        return list(profile["input_ids"])
    return list(load_profile(profile["inputs_from_profile"])["input_ids"])


def select_cases(plan: dict, profile: dict, *, allow_missing: bool):
    """Return the plan's cases for the profile's inputs, target class and level."""
    wanted = profile_inputs(profile)
    by_input = {}
    for case in plan["cases"]:
        if case["target_class"] != profile["target_class"] or case["level"] != profile["level"]:
            continue
        if case["input_id"] in by_input:
            raise TimingError(f"Source plan has two cases for {case['input_id']}")
        by_input[case["input_id"]] = case
    missing = [input_id for input_id in wanted if input_id not in by_input]
    if missing and not allow_missing:
        raise TimingError(
            f"Source run lacks {profile['target_class']} L{profile['level']} cases for "
            f"{len(missing)} profile circuits (first: {missing[0]}); "
            "use --allow-missing for an explicitly reduced design"
        )
    cases = [by_input[input_id] for input_id in wanted if input_id in by_input]
    if not cases:
        raise TimingError("No source cases match the timing profile")
    return cases, missing


def committed_records(root: Path, plan: dict, case_ids: set[str]) -> dict:
    """Committed comparison records keyed by (case_id, seed, arm); manifests only."""
    records = {}
    for spec in plan["observations"]:
        if spec["case_id"] not in case_ids:
            continue
        path = root / "observations" / f"{spec['arm']}-{spec['observation_id']}"
        if not path.is_dir():
            continue
        manifest = verify_bundle(path, check_artifacts=False)
        if manifest is not None:
            records[spec["case_id"], spec["seed"], spec["arm"]] = manifest["record"]
    return records


def pass_seconds(record: dict) -> float | None:
    passes = (record.get("diagnostics") or {}).get("passes")
    if not passes:
        return None
    return sum(float(item.get("seconds") or 0) for item in passes)


def reference_times(cases, records, table: dict, default_seconds: float) -> dict:
    """Seconds per compile per arm, from the source run, the profile table, or a default."""
    result = {}
    for case in cases:
        entry = {}
        for arm in ARMS:
            values = [
                seconds
                for (case_id, _seed, record_arm), record in records.items()
                if case_id == case["case_id"]
                and record_arm == arm
                and record.get("status") == "SUCCEEDED"
                and (seconds := pass_seconds(record)) is not None
            ]
            if values:
                entry[arm] = statistics.median(values)
                entry[arm + "_source"] = "source-run"
            elif case["input_id"] in table:
                entry[arm] = float(table[case["input_id"]])
                entry[arm + "_source"] = "profile-table"
            else:
                entry[arm] = float(default_seconds)
                entry[arm + "_source"] = "default"
        result[case["case_id"]] = entry
    return result


def committed_metrics(records: dict) -> dict:
    """``"case_id/seed/arm" -> {N2, D2}`` for succeeded committed observations."""
    return {
        f"{case_id}/{seed}/{arm}": {"N2": record["N2"], "D2": record["D2"]}
        for (case_id, seed, arm), record in records.items()
        if record.get("status") == "SUCCEEDED"
    }
