import json

from benchpress_compare.identity import atomic_write_json
from benchpress_timing.controller import Collector, job_progress


def _plan(block_ids):
    blocks = [{"block_id": b, "case_id": "c", "input_id": "i", "seed": 1, "replicate": n,
               "order": "BEEB"} for n, b in enumerate(block_ids)]
    return {"blocks": blocks, "jobs": [{"job_index": 0, "block_ids": list(block_ids)}]}


def _attempt(root, number, block_ids, finished, status, reason=None, receipt=None):
    folder = root / "jobs/0000" / f"attempt-{number}"
    folder.mkdir(parents=True)
    atomic_write_json(folder / "spec.json", {"schema_version": 1,
                                              "blocks": [{"block_id": b} for b in block_ids]})
    record = {"schema_version": 1, "status": status, "token": f"t{number}",
              "attempt_dir": str(folder)}
    if reason:
        record["reason"] = reason
    atomic_write_json(folder / "job.json", record)
    with (folder / "blocks.jsonl").open("w") as stream:
        for block_id in finished:
            stream.write(json.dumps({"block_id": block_id, "status": "OK", "compiles": []}) + "\n")
        stream.write('{"block_id": "torn')  # a killed job can leave a partial line
    if receipt:
        atomic_write_json(folder / "receipt.json", {"schema_version": 1, **receipt})
    return folder


def test_a_wall_limit_fails_only_the_running_block_and_resubmits_the_rest(tmp_path):
    plan = _plan(["a", "b", "c"])
    _attempt(tmp_path, 1, ["a", "b", "c"], ["a"], "EXIT", reason="wall_limit")
    progress = job_progress(tmp_path, plan, plan["jobs"][0], retries=1)
    assert progress["action"] == "submit" and progress["next_attempt"] == 2
    assert progress["remaining"] == ["c"]
    assert progress["failed"]["b"]["status"] == "RESOURCE_LIMIT"
    _attempt(tmp_path, 2, ["c"], ["c"], "DONE", receipt={"status": "DONE"})
    progress = job_progress(tmp_path, plan, plan["jobs"][0], retries=1)
    assert progress["action"] == "done" and set(progress["finished"]) == {"a", "c"}
    assert set(progress["failed"]) == {"b"}


def test_retries_are_bounded_and_harness_failures_are_terminal(tmp_path):
    plan = _plan(["a", "b"])
    _attempt(tmp_path, 1, ["a", "b"], [], "EXIT")
    _attempt(tmp_path, 2, ["a", "b"], ["a"], "EXIT")
    progress = job_progress(tmp_path, plan, plan["jobs"][0], retries=1)
    assert progress["action"] == "done"
    assert progress["failed"]["b"]["status"] == "INFRA_FAILED"

    other = tmp_path / "other"
    _attempt(other, 1, ["a", "b"], [], "EXIT",
             receipt={"status": "HARNESS_FAILED", "error": "attestation"})
    progress = job_progress(other, plan, plan["jobs"][0], retries=3)
    assert progress["action"] == "done"
    assert {row["status"] for row in progress["failed"].values()} == {"HARNESS_FAILED"}


def test_live_attempts_are_adopted_not_resubmitted(tmp_path):
    plan = _plan(["a"])
    _attempt(tmp_path, 1, ["a"], [], "RUNNING")
    assert job_progress(tmp_path, plan, plan["jobs"][0])["action"] == "active"


class FakeExecutor:
    """Runs nothing; marks every job DONE with all of its blocks finished."""

    def __init__(self):
        self.submitted = []

    def submit(self, command, attempt_dir, profile, *, name, token):
        spec = json.loads((attempt_dir / "spec.json").read_text())
        with (attempt_dir / "blocks.jsonl").open("w") as stream:
            for block in spec["blocks"]:
                stream.write(json.dumps({**{k: block[k] for k in (
                    "block_id", "case_id", "input_id", "seed", "replicate", "order")},
                    "status": "CANCELLED", "compiles": []}) + "\n")
        self.submitted.append(name)
        record = {"schema_version": 1, "status": "RUNNING", "token": token, "name": name,
                  "attempt_dir": str(attempt_dir)}
        atomic_write_json(attempt_dir / "job.json", record)
        return record

    def poll_many(self, jobs):
        return {token: {**job, "status": "DONE"} for token, job in jobs.items()}


def test_collector_dispatches_every_job_once(tmp_path, monkeypatch):
    plan = _plan(["a", "b"])
    plan["jobs"] = [{"job_index": 0, "block_ids": ["a"], "wall_seconds": 60, "memory_gb": 2},
                    {"job_index": 1, "block_ids": ["b"], "wall_seconds": 60, "memory_gb": 2}]
    plan.update(timing_plan_hash="h", builds={}, runtime_profile={}, server_script="s",
                profile={"parameters": {"worker_memory_gb": 1}}, cases=[])
    executor = FakeExecutor()
    collector = Collector(tmp_path, plan, {"executor": "local"}, executor=executor)
    collector.site = None
    finished = []
    monkeypatch.setattr(Collector, "finish", lambda self: finished.append(True) or "COMPLETE")
    assert collector.run() == "COMPLETE"
    assert len(executor.submitted) == 2 and finished
    # A restarted controller finds both jobs done and submits nothing.
    again = Collector(tmp_path, plan, {"executor": "local"}, executor=FakeExecutor())
    assert again.run() == "COMPLETE" and not again.executor.submitted


def test_jobs_are_submitted_in_parallel_and_progress_is_cached(tmp_path, monkeypatch):
    block_ids = [f"b{n}" for n in range(12)]
    plan = _plan(block_ids)
    plan["jobs"] = [{"job_index": n, "block_ids": [b], "wall_seconds": 60, "memory_gb": 13,
                     "worker_memory_gb": 6} for n, b in enumerate(block_ids)]
    plan.update(timing_plan_hash="h", builds={}, runtime_profile={}, server_script="s",
                profile={"parameters": {"worker_memory_gb": 1}}, cases=[])
    executor = FakeExecutor()
    collector = Collector(tmp_path, plan, {"executor": "local"}, executor=executor)
    collector.site = None
    collector.submit_workers = 4
    collector.timing["max_jobs"] = 5
    reads = []
    original = Collector.classify
    monkeypatch.setattr(Collector, "classify",
                        lambda self, job: reads.append(job["job_index"]) or original(self, job))
    monkeypatch.setattr(Collector, "finish", lambda self: "COMPLETE")
    assert collector.run() == "COMPLETE"
    assert sorted(executor.submitted) == sorted(set(executor.submitted))
    assert len(executor.submitted) == 12
    # The larger per-job worker budget reaches the job spec.
    spec = json.loads((tmp_path / "jobs/0003/attempt-1/spec.json").read_text())
    assert spec["worker_memory_gb"] == 6
    # Each job is read at the start and when it ends, not on every status update.
    assert max(reads.count(index) for index in range(12)) <= 3
    assert sum(collector._finished.values()) == 12
