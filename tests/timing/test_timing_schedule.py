from collections import Counter

import pytest

from benchpress_compare.weights import assign_case_weights, read_fraction
from benchpress_timing.common import TimingError
from benchpress_timing.schedule import (
    balance_audit,
    block_shape,
    build_blocks,
    pack_jobs,
    resolve_parameters,
)
from benchpress_timing.source import reference_times, select_cases, structural_duplicates

PARAMS = resolve_parameters("evolve-hh-l2")["parameters"]
FULL = resolve_parameters("full")


def _case(index, family="F1", target="heavy-hex", level=2, input_id=None):
    case_id = f"{index:064x}"
    return {"case_id": case_id, "input_id": input_id or f"X/c{index}", "seeds": [11, 22, 33],
            "level": level, "target_class": target, "family": family, "band": "S",
            "recipe": f"r{input_id or index}"}


def _full_cases(inputs):
    """Every input on each target class and level of the full timing profile."""
    cases = []
    for number, (input_id, family) in enumerate(inputs):
        for target in FULL["targets"]:
            for level in FULL["levels"]:
                cases.append(_case(len(cases) + 1000 * number, family, target, level, input_id))
    return cases


def test_block_shape_scales_cycles_and_replicates_with_compile_time():
    fast = block_shape(0.06, 0.08, PARAMS)
    assert fast["cycles"] == 29 and fast["warm"] and fast["replicates"] == 4
    slow = block_shape(130, 145, PARAMS)
    assert slow["cycles"] == 1 and not slow["warm"] and slow["replicates"] == 2
    assert slow["compile_timeout_seconds"] is None  # no time limit by default
    opted = resolve_parameters("evolve-hh-l2", {"compile_timeout_factor": 10})["parameters"]
    assert block_shape(130, 145, opted)["compile_timeout_seconds"] == 1450
    capped = block_shape(0.0001, 0.0001, PARAMS)
    assert capped["cycles"] == PARAMS["max_cycles"]


def test_every_unit_gets_balanced_orders_and_replicates():
    cases = [_case(i) for i in range(5)]
    references = {c["case_id"]: {"baseline": 0.1, "evolve": 0.2} for c in cases}
    blocks, excluded = build_blocks(cases, references, PARAMS)
    assert not excluded
    assert len(blocks) == 5 * 3 * 4
    per_unit = Counter((b["case_id"], b["seed"], b["order"]) for b in blocks)
    assert set(per_unit.values()) == {2}  # two B E E B and two E B B E per unit
    assert len({b["block_id"] for b in blocks}) == len(blocks)


def test_units_over_the_block_limit_are_excluded_and_reported():
    params = resolve_parameters("evolve-hh-l2", {"max_block_seconds": 720})["parameters"]
    cases = [_case(1), _case(2)]
    references = {
        cases[0]["case_id"]: {"baseline": 0.1, "evolve": 0.1},
        cases[1]["case_id"]: {"baseline": 400, "evolve": 400},
    }
    blocks, excluded = build_blocks(cases, references, params)
    assert {b["case_id"] for b in blocks} == {cases[0]["case_id"]}
    assert len(build_blocks(cases, references, PARAMS)[1]) == 0  # no limit by default
    assert excluded[0]["reason"] == "exceeds_max_block_seconds"


def test_packing_respects_the_target_and_never_repeats_a_unit_in_a_job():
    cases = [_case(i) for i in range(12)]
    references = {c["case_id"]: {"baseline": 0.2 * (i + 1), "evolve": 0.3 * (i + 1)}
                  for i, c in enumerate(cases)}
    references[cases[0]["case_id"]] = {"baseline": 60, "evolve": 70}
    blocks, _ = build_blocks(cases, references, PARAMS)
    jobs = pack_jobs(blocks, PARAMS)
    by_id = {b["block_id"]: b for b in blocks}
    assert sorted(i for j in jobs for i in j["block_ids"]) == sorted(by_id)
    for job in jobs:
        rows = [by_id[i] for i in job["block_ids"]]
        units = [(r["case_id"], r["seed"]) for r in rows]
        assert len(units) == len(set(units))
        load = sum(r["estimated_seconds"] for r in rows)
        assert len(rows) == 1 or load <= PARAMS["job_target_seconds"]
        assert job["wall_seconds"] is None  # jobs run until they finish
    assert pack_jobs(blocks, PARAMS) == jobs  # deterministic


def test_profiles_resolve_and_overrides_are_validated():
    smoke = resolve_parameters("smoke")
    assert smoke["parameters"]["seeds"] == 1 and len(smoke["input_ids"]) == 3
    assert resolve_parameters("evolve-hh-l2", {"replicates": 6})["parameters"]["replicates"] == 6
    reference = resolve_parameters("evolve-hh-l2")["reference_seconds"]
    assert set(reference) == {"heavy-hex/2"}
    assert reference["heavy-hex/2"]["Q/medium/bwt_n21"] > 100
    with pytest.raises(TimingError, match="even"):
        resolve_parameters("evolve-hh-l2", {"replicates": 3})


def test_the_full_profile_covers_every_target_and_level_of_the_comparison():
    assert FULL["targets"] == ["square", "heavy-hex", "fake_torino"] and FULL["levels"] == [2, 3]
    assert FULL["inputs_from_profile"] == "full" and FULL["parameters"]["replicates"] == 2
    # One reference table per configuration, each with every Full-profile circuit.
    assert {key: len(table) for key, table in FULL["reference_seconds"].items()} == {
        f"{target}/{level}": 147 for target in FULL["targets"] for level in FULL["levels"]
    }
    # The schedule comes from the checked-in table, so it is the same for every candidate.
    assert FULL["parameters"]["reference_source"] == "profile-table"
    assert FULL["memory_gb"]["Q/large/bwt_n37"] > FULL["parameters"]["worker_memory_gb"]


def test_cases_are_selected_on_every_configuration_or_not_at_all():
    plan = {"cases": _full_cases([("X/a", "F1"), ("X/b", "F2")])}
    profile = {**FULL, "input_ids": ["X/a", "X/b"]}
    cases, missing = select_cases(plan, profile, allow_missing=False)
    assert len(cases) == 12 and not missing
    assert [(c["target_class"], c["level"]) for c in cases[:6]] == [
        (target, level) for target in FULL["targets"] for level in FULL["levels"]
    ]
    partial = {"cases": [c for c in plan["cases"]
                         if not (c["input_id"] == "X/b" and c["target_class"] == "square")]}
    with pytest.raises(TimingError, match="X/b"):
        select_cases(partial, profile, allow_missing=False)
    cases, missing = select_cases(partial, profile, allow_missing=True)
    assert missing == ["X/b"] and {c["input_id"] for c in cases} == {"X/a"}


def test_the_full_schedule_is_balanced_in_orders_and_in_weights():
    inputs = [(f"X/{family}-{n}", family) for family in ("F1", "F2", "F3") for n in range(2)]
    cases = _full_cases(inputs)
    for case in cases:
        if case["input_id"] == "X/F1-1":
            case["structural_canonical"] = "X/F1-0"
    duplicates = structural_duplicates(cases)
    assert duplicates == {"X/F1-1": "X/F1-0"}
    cases = assign_case_weights(
        [dict(case, supplemental=case["input_id"] in duplicates) for case in cases],
        require_all_families=False, targets=FULL["targets"], levels=FULL["levels"],
    )
    references = {c["case_id"]: {"baseline": 0.2, "evolve": 0.3} for c in cases}
    blocks, _ = build_blocks(cases, references, FULL["parameters"], FULL["memory_gb"])
    audit = balance_audit(cases, blocks)
    # Every case: three seeds, one block per order each.
    assert audit["blocks_per_case"] == {"6": len(cases)}
    assert audit["orders"]["BEEB"] == audit["orders"]["EBBE"] == len(blocks) // 2
    assert audit["units_with_both_orders"] == audit["units"] == len(cases) * 3
    for rows in audit["slices"].values():
        assert all(row["BEEB"] == row["EBBE"] for row in rows.values())
    # Every target class and level carries the same weight; duplicates carry none.
    by_target, by_level = Counter(), Counter()
    for case in cases:
        by_target[case["target_class"]] += read_fraction(case["weight"])
        by_level[case["level"]] += read_fraction(case["weight"])
        assert (read_fraction(case["weight"]) == 0) == (case["input_id"] == "X/F1-1")
    assert len(set(by_target.values())) == 1 and len(set(by_level.values())) == 1
    # A schedule where one unit has a single order is rejected.
    with pytest.raises(TimingError, match="Unbalanced"):
        balance_audit(cases, blocks[1:])


def test_reference_times_follow_the_profile_preference():
    cases = [_case(1, input_id="X/a"), _case(2, input_id="X/b", level=3)]
    records = {
        (cases[0]["case_id"], 11, arm): {"status": "SUCCEEDED",
                                         "diagnostics": {"passes": [{"seconds": seconds}]}}
        for arm, seconds in (("baseline", 5.0), ("evolve", 7.0))
    }
    tables = {"heavy-hex/2": {"X/a": 1.5}, "heavy-hex/3": {}}
    source = reference_times(cases, records, tables, 30)
    assert source[cases[0]["case_id"]]["evolve"] == 7.0
    assert source[cases[1]["case_id"]]["baseline_source"] == "default"
    table = reference_times(cases, records, tables, 30, prefer="profile-table")
    assert table[cases[0]["case_id"]] == {"baseline": 1.5, "baseline_source": "profile-table",
                                          "evolve": 1.5, "evolve_source": "profile-table"}


def test_blocks_with_a_larger_memory_budget_get_their_own_jobs():
    cases = [_case(1, input_id="X/big"), _case(2, input_id="X/small")]
    references = {c["case_id"]: {"baseline": 0.2, "evolve": 0.3} for c in cases}
    blocks, _ = build_blocks(cases, references, PARAMS, {"X/big": 24})
    jobs = pack_jobs(blocks, PARAMS)
    by_id = {b["block_id"]: b for b in blocks}
    for job in jobs:
        budgets = {by_id[i]["memory_gb"] for i in job["block_ids"]}
        assert budgets == {job["worker_memory_gb"]}
        assert job["memory_gb"] == 2 * job["worker_memory_gb"] + PARAMS["supervisor_memory_gb"]
    assert {job["worker_memory_gb"] for job in jobs} == {PARAMS["worker_memory_gb"], 24}
