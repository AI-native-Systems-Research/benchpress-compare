"""Read-only access to a prepared comparison run (``--from-run``).

Nothing here writes to, or takes a lease on, the source results root.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import statistics

from benchpress_compare.identity import file_hash, read_json
from benchpress_compare.orchestrator import verify_plan
from benchpress_compare.profiles import load_profile
from benchpress_compare.store import verify_bundle

from .common import ARMS, TimingError

REFERENCE_SOURCES = ("source-run", "profile-table")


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


def source_revision(build: dict) -> dict | None:
    """The git revision the build's source snapshot was taken from, when recorded."""
    path = Path(build.get("snapshot_path") or "") / "snapshot.json"
    if not build.get("snapshot_path") or not path.is_file():
        return None
    try:
        snapshot = read_json(path)
    except (OSError, ValueError):
        return None
    return {
        "git_revision": snapshot.get("git_revision"),
        "git_dirty": snapshot.get("git_dirty"),
        "source_location": snapshot.get("source_location"),
        "tree_hash": snapshot.get("tree_hash"),
    }


def profile_inputs(profile: dict, plan: dict) -> list[str]:
    """Input ids of the timing profile, in profile (or source-plan) order."""
    if profile.get("input_ids"):
        return list(profile["input_ids"])
    wanted = load_profile(profile["inputs_from_profile"])["input_ids"]
    if wanted is None:  # the full profile: every input of the source plan
        return list(dict.fromkeys(case["input_id"] for case in plan["cases"]))
    return list(wanted)


def select_cases(plan: dict, profile: dict, *, allow_missing: bool):
    """The plan's cases for the profile's inputs on each of its targets and levels.

    An input is measured only when the source plan has every configuration
    (target class x level) of the profile for it: a partly covered input could
    not carry the same weight on every target and level.
    """
    wanted = profile_inputs(profile, plan)
    configurations = [(target, level) for target in profile["targets"] for level in profile["levels"]]
    index = {}
    for case in plan["cases"]:
        key = (case["input_id"], case["target_class"], case["level"])
        if key[1:] not in configurations:
            continue
        if key in index:
            raise TimingError(f"Source plan has two cases for {key[0]} on {key[1]} L{key[2]}")
        index[key] = case
    cases, missing = [], []
    for input_id in wanted:
        rows = [index.get((input_id, target, level)) for target, level in configurations]
        if all(row is not None for row in rows):
            cases.extend(rows)
        else:
            missing.append(input_id)
    if missing and not allow_missing:
        names = ", ".join(f"{target} L{level}" for target, level in configurations)
        raise TimingError(
            f"Source run lacks cases ({names}) for {len(missing)} profile circuits "
            f"(first: {missing[0]}); use --allow-missing for an explicitly reduced design"
        )
    if not cases:
        raise TimingError("No source cases match the timing profile")
    return cases, missing


def structural_duplicates(cases) -> dict[str, str]:
    """``variant input -> scored representative`` for declared structural variants.

    Variants of one structure share a single weight, as in the comparison's
    admission: the first of ``[canonical, *sorted(variants)]`` that is selected
    is scored. The others are still timed, with zero weight.
    """
    present = {case["input_id"] for case in cases}
    groups = defaultdict(set)
    for case in cases:
        if case.get("structural_canonical"):
            groups[case["structural_canonical"]].add(case["input_id"])
    duplicates = {}
    for canonical, variants in groups.items():
        priority = ([canonical] if canonical in present else []) + sorted(variants)
        for input_id in priority[1:]:
            duplicates[input_id] = priority[0]
    return duplicates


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


def reference_times(
    cases, records, tables: dict, default_seconds: float, prefer: str = "source-run"
) -> dict:
    """Seconds per compile per arm for every case.

    ``tables`` maps ``"<target class>/<level>"`` to the profile's checked-in
    seconds per input. With ``prefer="source-run"`` the source run's own
    committed observations come first; with ``"profile-table"`` the table
    does, so the schedule is the same for every candidate measured with the
    profile. A conservative default covers what neither source knows.
    """
    if prefer not in REFERENCE_SOURCES:
        raise TimingError(f"reference_source must be one of {REFERENCE_SOURCES}")
    seconds = defaultdict(list)
    for (case_id, _seed, arm), record in records.items():
        if record.get("status") == "SUCCEEDED" and (value := pass_seconds(record)) is not None:
            seconds[case_id, arm].append(value)
    result = {}
    for case in cases:
        table = tables.get(f"{case['target_class']}/{case['level']}", {})
        entry = {}
        for arm in ARMS:
            values = seconds.get((case["case_id"], arm))
            options = {
                "source-run": statistics.median(values) if values else None,
                "profile-table": table.get(case["input_id"]),
            }
            order = (prefer, *(name for name in REFERENCE_SOURCES if name != prefer))
            for name in order:
                if options[name] is not None:
                    entry[arm], entry[arm + "_source"] = float(options[name]), name
                    break
            else:
                entry[arm], entry[arm + "_source"] = float(default_seconds), "default"
        result[case["case_id"]] = entry
    return result


def committed_metrics(records: dict) -> dict:
    """``"case_id/seed/arm" -> {N2, D2}`` for succeeded committed observations."""
    return {
        f"{case_id}/{seed}/{arm}": {"N2": record["N2"], "D2": record["D2"]}
        for (case_id, seed, arm), record in records.items()
        if record.get("status") == "SUCCEEDED"
    }
