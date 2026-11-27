"""Arm server and ABBA supervisor against the pinned integration Qiskit."""

import json
import sys

import pytest

from benchpress_compare.identity import atomic_write_json, canonical_hash, read_json
from benchpress_compare.pilot import runtime_profile
from benchpress_timing.common import SERVER_SCRIPT
from benchpress_timing.supervisor import run_job


@pytest.fixture
def frozen(tmp_path):
    pytest.importorskip("qiskit")
    from qiskit import QuantumCircuit

    from benchpress_compare.corpus.ir import export_circuit
    from benchpress_compare.targets import synthetic_target

    circuit = QuantumCircuit(8)
    for qubit in range(7):
        circuit.cx(qubit, (qubit * 3 + 1) % 8)
    logical = export_circuit(circuit)
    fixture = {"schema_version": 1, "logical": logical, "fixture_hash": canonical_hash(logical)}
    target = synthetic_target("heavy-hex", 8)
    atomic_write_json(tmp_path / "fixture.json", fixture)
    atomic_write_json(tmp_path / "target.json", target)
    return {
        "case_id": "c" * 64,
        "input_id": "test/cx8",
        "fixture_path": str(tmp_path / "fixture.json"),
        "fixture_hash": fixture["fixture_hash"],
        "target_path": str(tmp_path / "target.json"),
        "target_hash": target["target_hash"],
    }


def _spec(tmp_path, case, blocks):
    build = {"build_id": "", "env_python": sys.executable, "manifest_path": ""}
    attempt = tmp_path / "attempt-1"
    attempt.mkdir()
    spec = {
        "schema_version": 1,
        "timing_plan_hash": "test",
        "job_index": 0,
        "attempt": 1,
        "builds": {"baseline": build, "evolve": build},
        "runtime_profile": runtime_profile(memory_gb=4),
        "server_script": str(SERVER_SCRIPT),
        "worker_memory_gb": 4,
        "cases": [case],
        "blocks": blocks,
    }
    atomic_write_json(attempt / "spec.json", spec)
    return attempt


def _block(case, order, cycles, *, timeout=120, block_id="b1"):
    return {"block_id": block_id, "case_id": case["case_id"], "input_id": case["input_id"],
            "seed": 7, "replicate": 0, "order": order, "level": 2, "cycles": cycles,
            "warm": True, "compile_timeout_seconds": timeout}


def test_abba_job_times_alternating_compiles_with_identical_work(tmp_path, frozen):
    attempt = _spec(tmp_path, frozen, [_block(frozen, "EBBE", 2)])
    assert run_job(attempt / "spec.json") == 0
    receipt = read_json(attempt / "receipt.json")
    assert receipt["status"] == "DONE" and receipt["blocks_completed"] == 1
    assert receipt["servers"]["baseline"]["attestation"]["build_attestation"] == "not_requested"
    row = json.loads((attempt / "blocks.jsonl").read_text().splitlines()[0])
    assert row["status"] == "OK"
    assert [c["arm"][0] for c in row["compiles"]] == list("ebbeebbe")
    assert all(c["run_cpu_ns"] > 0 and c["pm_cpu_ns"] > 0 for c in row["compiles"])
    measured = [c for c in row["compiles"] if "N2" in c]
    assert len(measured) == 4  # first and last appearance of each arm
    assert len({(c["N2"], c["D2"], c["output_hash"]) for c in measured}) == 1


def test_a_bad_fixture_hash_fails_the_block_not_the_job(tmp_path, frozen):
    bad = {**frozen, "fixture_hash": "0" * 64}
    attempt = _spec(tmp_path, bad, [_block(bad, "BEEB", 1)])
    assert run_job(attempt / "spec.json") == 0
    row = json.loads((attempt / "blocks.jsonl").read_text().splitlines()[0])
    assert row["status"] == "HARNESS_FAILED" and "Fixture hash" in row["error"]
