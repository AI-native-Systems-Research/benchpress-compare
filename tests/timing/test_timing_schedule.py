from collections import Counter

from benchpress_timing.schedule import block_shape, build_blocks, pack_jobs, resolve_parameters

PARAMS = resolve_parameters("evolve-hh-l2")["parameters"]


def _case(index, family="F1"):
    case_id = f"{index:064x}"
    return {"case_id": case_id, "input_id": f"X/c{index}", "seeds": [11, 22, 33], "level": 2,
            "family": family}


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
    assert reference["Q/medium/bwt_n21"] > 100
