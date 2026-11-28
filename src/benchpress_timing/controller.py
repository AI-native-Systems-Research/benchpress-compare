"""Dispatch timing jobs (LSF or local), collect their blocks, write the report.

The timing root layout::

    timing-plan.json, timing-plan.sha256   frozen plan
    request.json                           launch options (executor, site file)
    state/status.json, state/controller.lease, state/cancel-request.json
    jobs/<index>/attempt-<n>/              spec.json, job.json, blocks.jsonl, receipt.json, logs
    jobs/controllers/<token>/              LSF controller job
    reports/                               timing.md, timing_summary.json, ...

Every attempt directory is immutable once its scheduler state is terminal. Job
progress is always re-derived from disk, so a restarted controller adopts live
attempts instead of resubmitting them.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import math
from pathlib import Path
import sys
import time
import tomllib
import uuid

from benchpress_compare.config import SiteConfig
from benchpress_compare.errors import ReconciliationError
from benchpress_compare.executors.local import LocalExecutor
from benchpress_compare.executors.lsf import LSFExecutor
from benchpress_compare.identity import atomic_write_json, canonical_hash, read_json
from benchpress_compare.pilot import runtime_profile
from benchpress_compare.store import Lease

from .common import TERMINAL_RUN_STATES, TimingError, read_status, write_status
from .schedule import verify_timing_plan

TIMING_DEFAULTS = {
    "max_jobs": 150,
    "host_select": None,
    # None: the controller runs as long as its jobs do (the site's job maximum).
    "controller_wall_seconds": None,
}
TERMINAL_JOB = {"DONE", "EXIT", "RESOURCE_LIMIT", "INFRA_FAILED", "CANCELLED"}
LIMIT_REASONS = {"wall_limit", "memory_limit", "run_limit", "TERM_RUNLIMIT", "TERM_MEMLIMIT"}


# -- configuration -------------------------------------------------------------
def read_timing_site(path) -> tuple[SiteConfig, dict]:
    """The ``[lsf]`` table through the existing reader, plus an optional ``[timing]``."""
    site = SiteConfig.read(path)
    with Path(path).open("rb") as stream:
        raw = tomllib.load(stream)
    timing = {**TIMING_DEFAULTS, **raw.get("timing", {})}
    unknown = set(timing) - set(TIMING_DEFAULTS)
    if unknown:
        raise TimingError(f"Unknown [timing] settings: {sorted(unknown)}")
    if timing["host_select"]:
        site = replace(site, host_select=timing["host_select"])
    return site, timing


def _executor(request):
    if request["executor"] == "lsf":
        site, timing = read_timing_site(request["lsf_config"])
        return LSFExecutor(site), timing, site
    return LocalExecutor(), {**TIMING_DEFAULTS, "max_jobs": request.get("workers") or 2}, None


# -- job state on disk ---------------------------------------------------------
def _attempts(root: Path, index: int) -> list[Path]:
    folder = root / "jobs" / f"{index:04d}"
    if not folder.exists():
        return []
    return sorted(
        (path for path in folder.iterdir() if path.name.startswith("attempt-")),
        key=lambda path: int(path.name.split("-")[1]),
    )


def read_blocks(attempt: Path) -> list[dict]:
    path = attempt / "blocks.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            break  # a torn last line from a killed job
    return rows


def job_progress(root: Path, plan: dict, job: dict, retries: int = 1) -> dict:
    """Re-derive one job's state from its attempt directories.

    Returns finished block rows, synthetic failure rows, the blocks still to
    run, and the next action: ``done``, ``active`` or ``submit``.
    """
    finished, failed, attempts = {}, {}, []
    blocks = {block["block_id"]: block for block in plan["blocks"]}

    def fail(block_id, status, reason):
        block = blocks[block_id]
        failed.setdefault(
            block_id,
            {key: block[key] for key in ("block_id", "case_id", "input_id", "seed", "replicate", "order")}
            | {"status": status, "error": reason, "compiles": []},
        )

    for attempt in _attempts(root, job["job_index"]):
        record = read_json(attempt / "job.json") if (attempt / "job.json").exists() else None
        receipt = read_json(attempt / "receipt.json") if (attempt / "receipt.json").exists() else None
        spec = read_json(attempt / "spec.json") if (attempt / "spec.json").exists() else None
        for row in read_blocks(attempt):
            finished.setdefault(row["block_id"], row)
        attempts.append({"dir": attempt, "job": record, "receipt": receipt})
        if record is None or spec is None or record["status"] not in TERMINAL_JOB:
            continue
        unfinished = [
            block["block_id"] for block in spec["blocks"] if block["block_id"] not in finished
        ]
        if not unfinished:
            continue
        reason = record.get("reason") or record.get("termination") or ""
        if receipt and receipt.get("status") == "HARNESS_FAILED":
            for block_id in unfinished:
                fail(block_id, "HARNESS_FAILED", receipt.get("error", "harness failure"))
        elif record["status"] == "CANCELLED":
            for block_id in unfinished:
                fail(block_id, "CANCELLED", "cancelled")
        elif reason in LIMIT_REASONS or record["status"] == "RESOURCE_LIMIT":
            # The block in progress hit the job's limit; the others may run again.
            fail(unfinished[0], "RESOURCE_LIMIT", reason or "job resource limit")
    remaining = [
        block_id
        for block_id in job["block_ids"]
        if block_id not in finished and block_id not in failed
    ]
    last = attempts[-1] if attempts else None
    if not remaining:
        action = "done"
    elif last is None or last["job"] is None:
        # Never submitted, or created but not recorded: nothing reached the scheduler.
        action = "submit"
    elif last["job"]["status"] not in TERMINAL_JOB:
        action = "active"
    elif len(attempts) > retries:
        reason = last["job"].get("reason") or "job ended without finishing its blocks"
        for block_id in remaining:
            fail(block_id, "INFRA_FAILED", reason)
        remaining, action = [], "done"
    else:
        action = "submit"
    return {
        "finished": finished,
        "failed": failed,
        "remaining": remaining,
        "attempts": attempts,
        "action": action,
        "next_attempt": len(attempts) + 1,
    }


def _attempt_spec(plan, job, block_ids, attempt_number, attempt_dir):
    blocks = {block["block_id"]: block for block in plan["blocks"]}
    rows = [blocks[block_id] for block_id in block_ids]
    case_ids = {row["case_id"] for row in rows}
    return {
        "schema_version": 1,
        "timing_plan_hash": plan["timing_plan_hash"],
        "job_index": job["job_index"],
        "attempt": attempt_number,
        "builds": plan["builds"],
        "runtime_profile": plan["runtime_profile"],
        "server_script": plan["server_script"],
        "worker_memory_gb": job.get(
            "worker_memory_gb", plan["profile"]["parameters"]["worker_memory_gb"]
        ),
        "cases": [case for case in plan["cases"] if case["case_id"] in case_ids],
        "blocks": rows,
        "attempt_dir": str(attempt_dir),
    }


UNLIMITED_LOCAL_WALL_SECONDS = 172800


def _job_profile(job, site):
    """Job resources. Without a frozen job wall cap, the job runs until it
    finishes: on LSF up to the site's own maximum (``job_wall_seconds``)."""
    wall = job["wall_seconds"] or (
        site.job_wall_seconds if site is not None else UNLIMITED_LOCAL_WALL_SECONDS
    )
    return runtime_profile(native_threads=1, wall_seconds=wall, memory_gb=job["memory_gb"])


class Collector:
    def __init__(self, root: Path, plan: dict, request: dict, *, executor=None):
        self.root = root
        self.plan = plan
        self.request = request
        if executor is None:
            self.executor, self.timing, self.site = _executor(request)
        else:
            self.executor, self.timing, self.site = executor, dict(TIMING_DEFAULTS), None
        self.prefix = "bpt-" + canonical_hash(str(root))[:8]
        self.retries = int(request.get("infrastructure_retries", 1))
        self.submit_workers = self.site.submit_workers if self.site else 1
        self._finished = {}  # job index -> finished blocks, as of its last classification

    def _submit(self, job, block_ids, attempt_number):
        attempt_dir = self.root / "jobs" / f"{job['job_index']:04d}" / f"attempt-{attempt_number}"
        attempt_dir.mkdir(parents=True, exist_ok=False)
        spec = _attempt_spec(self.plan, job, block_ids, attempt_number, attempt_dir)
        atomic_write_json(attempt_dir / "spec.json", spec)
        command = [
            self.request.get("python") or sys.executable,
            "-m",
            "benchpress_timing.supervisor",
            str(attempt_dir / "spec.json"),
        ]
        token = uuid.uuid4().hex[:12]
        name = f"{self.prefix}-{job['job_index']:04d}-{attempt_number}-{token}"
        return self.executor.submit(
            command, attempt_dir, _job_profile(job, self.site), name=name, token=token
        )

    def classify(self, job):
        progress = job_progress(self.root, self.plan, job, self.retries)
        self._finished[job["job_index"]] = len(progress["finished"])
        return progress

    def _submit_batch(self, batch):
        """Submit several jobs at once; ``bsub`` is the slow step, not the bookkeeping."""
        if len(batch) == 1 or self.submit_workers <= 1:
            return [self._submit(*item) for item in batch]
        with ThreadPoolExecutor(max_workers=min(len(batch), self.submit_workers)) as pool:
            return list(pool.map(lambda item: self._submit(*item), batch))

    def run(self) -> str:
        active = {}  # token -> (job, record)
        pending = []
        for job in self.plan["jobs"]:
            progress = self.classify(job)
            if progress["action"] == "active":
                record = progress["attempts"][-1]["job"]
                active[record["token"]] = (job, record)
            elif progress["action"] == "submit":
                pending.append((job, progress["remaining"], progress["next_attempt"]))
        self._status("RUNNING", active, pending=len(pending), force=True)
        poll_seconds = self.site.poll_seconds if self.site else 0.5
        while active or pending:
            if (self.root / "state/cancel-request.json").exists():
                return self._cancel(active)
            while pending and len(active) < self.timing["max_jobs"]:
                # The plan lists the longest jobs first, so they start first.
                batch = pending[: self.timing["max_jobs"] - len(active)]
                del pending[: len(batch)]
                uncertain = None
                for (job, _remaining, _attempt), record in zip(batch, self._submit_batch(batch)):
                    if record["status"] in {"SUBMISSION_UNKNOWN", "NEEDS_RECONCILIATION"}:
                        uncertain = uncertain or job
                    elif record["status"] in TERMINAL_JOB:  # e.g. local spawn failure
                        progress = self.classify(job)
                        if progress["action"] == "submit":
                            pending.insert(
                                0, (job, progress["remaining"], progress["next_attempt"])
                            )
                    else:
                        active[record["token"]] = (job, record)
                if uncertain is not None:
                    self._status(
                        "NEEDS_RECONCILIATION",
                        active,
                        reason=f"job {uncertain['job_index']} submission",
                        force=True,
                    )
                    raise ReconciliationError("Timing job submission is uncertain")
            if not active:
                continue
            time.sleep(poll_seconds)
            polled = self.executor.poll_many({token: rec for token, (_, rec) in active.items()})
            for token, record in polled.items():
                job, _ = active[token]
                atomic_write_json(Path(record["attempt_dir"]) / "job.json", record)
                if record["status"] == "NEEDS_RECONCILIATION":
                    self._status(
                        "NEEDS_RECONCILIATION",
                        active,
                        reason=f"job {job['job_index']} state",
                        force=True,
                    )
                    raise ReconciliationError("Timing job state is uncertain")
                if record["status"] in TERMINAL_JOB:
                    del active[token]
                    progress = self.classify(job)
                    if progress["action"] == "submit":
                        # A retry goes first: it has already lost one job's worth of time.
                        pending.insert(0, (job, progress["remaining"], progress["next_attempt"]))
                else:
                    active[token] = (job, record)
            self._status("RUNNING", active, pending=len(pending))
        return self.finish()

    def _status(self, state, active=(), *, force=False, **details):
        """Write the status file. Only live jobs are read again; the rest are cached."""
        now = time.monotonic()
        if not force and now - getattr(self, "_status_at", 0) < 10:
            return
        self._status_at = now
        for job, _record in list(dict(active).values()):
            self.classify(job)
        write_status(
            self.root,
            state,
            blocks_finished=sum(self._finished.values()),
            blocks_planned=len(self.plan["blocks"]),
            jobs_planned=len(self.plan["jobs"]),
            active=len(active),
            **details,
        )

    def _cancel(self, active):
        for _token, (_job, record) in active.items():
            try:
                cancelled = self.executor.cancel(record)
                atomic_write_json(Path(record["attempt_dir"]) / "job.json", cancelled)
            except ReconciliationError:
                pass
        write_status(self.root, "CANCELLED")
        return "CANCELLED"

    def finish(self) -> str:
        from .report import build_summary, write_reports

        summary = build_summary(self.plan, collect_rows(self.root, self.plan, self.retries))
        write_reports(self.root, summary)
        state = "COMPLETE" if summary["counts"]["blocks_failed"] == 0 else "COMPLETE_WITH_FAILURES"
        self._status(state, force=True)
        return state


def collect_rows(root: Path, plan: dict, retries: int = 1) -> list[dict]:
    """Every block row on disk (finished or failed), annotated with its host."""
    rows = {}
    for job in plan["jobs"]:
        progress = job_progress(root, plan, job, retries)
        hosts = {}
        for attempt in progress["attempts"]:
            receipt = attempt["receipt"]
            if receipt:
                hosts[attempt["dir"].name] = (receipt["host"], receipt.get("pinning"))
        for attempt in progress["attempts"]:
            host = hosts.get(attempt["dir"].name)
            for row in read_blocks(attempt["dir"]):
                row = {**row, "job_index": job["job_index"], "attempt": attempt["dir"].name}
                if host:
                    row["host"], row["pinning"] = host
                rows.setdefault(row["block_id"], row)
        for block_id, row in progress["failed"].items():
            rows.setdefault(block_id, {**row, "job_index": job["job_index"]})
    return [rows[b["block_id"]] for b in plan["blocks"] if b["block_id"] in rows]


# -- entry points ----------------------------------------------------------------
def collect(root) -> str:
    root = Path(root).resolve()
    plan = verify_timing_plan(root)
    request = read_json(root / "request.json")
    with Lease(root / "state/controller.lease"):
        (root / "state").mkdir(parents=True, exist_ok=True)
        try:
            return Collector(root, plan, request).run()
        except ReconciliationError:
            raise
        except BaseException as exc:
            if read_status(root).get("status") not in TERMINAL_RUN_STATES:
                write_status(root, "INTERRUPTED", reason=f"{type(exc).__name__}: {exc}")
            raise


def submit_controller(root) -> dict:
    root = Path(root).resolve()
    request = read_json(root / "request.json")
    site, timing = read_timing_site(request["lsf_config"])
    executor = LSFExecutor(site)
    path = root / "jobs/controller.json"
    if path.exists():
        previous = read_json(path)
        current = previous if previous["status"] in {"DONE", "EXIT"} else executor.poll(previous)
        atomic_write_json(path, current)
        if current["status"] in {"QUEUED", "RUNNING", "SUBMITTING"}:
            return current
        if current["status"] in {"SUBMISSION_UNKNOWN", "NEEDS_RECONCILIATION"}:
            raise ReconciliationError("Previous timing controller state is uncertain")
    token = uuid.uuid4().hex[:12]
    directory = root / "jobs/controllers" / token
    profile = runtime_profile(
        native_threads=site.controller_cpus,
        wall_seconds=timing["controller_wall_seconds"] or site.job_wall_seconds,
        memory_gb=site.controller_memory_gb,
    )
    command = [
        site.controller_python or sys.executable,
        "-m",
        "benchpress_timing",
        "_controller",
        "--timing-root",
        str(root),
    ]
    name = f"bpt-controller-{canonical_hash(str(root))[:8]}-{token}"
    job = executor.submit(command, directory, profile, name=name, token=token)
    atomic_write_json(path, job)
    if job["status"] == "SUBMISSION_UNKNOWN":
        raise ReconciliationError("Timing controller submission reply is uncertain")
    write_status(root, "SUBMITTED", controller_job_id=job.get("job_id"))
    return job


def follow(root, job=None, *, poll_seconds=10) -> str:
    root = Path(root).resolve()
    executor = None
    if job is not None:
        request = read_json(root / "request.json")
        executor = LSFExecutor(read_timing_site(request["lsf_config"])[0])
    started = time.time()
    last = None
    while True:
        status = read_status(root)
        line = (
            f"{status['status']}: {status.get('blocks_finished', 0)}/"
            f"{status.get('blocks_planned', '?')} blocks"
        )
        if line != last:
            print(f"[{math.floor(time.time() - started):5d}s] {line}", flush=True)
            last = line
        if status["status"] in TERMINAL_RUN_STATES and status.get("updated_at", 0) >= started - 5:
            return status["status"]
        if status["status"] in TERMINAL_RUN_STATES and job is None:
            return status["status"]
        if executor is not None:
            job = executor.poll(job)
            if job["status"] in {"DONE", "EXIT"}:
                final = read_status(root)["status"]
                if final in TERMINAL_RUN_STATES:
                    return final
                raise ReconciliationError(
                    "Timing controller ended without a terminal state; run resume"
                )
        time.sleep(poll_seconds)


def cancel(root) -> dict:
    root = Path(root).resolve()
    atomic_write_json(
        root / "state/cancel-request.json", {"schema_version": 1, "requested_at": time.time()}
    )
    controller = root / "jobs/controller.json"
    result = {"cancel_requested": True}
    if controller.exists():
        request = read_json(root / "request.json")
        executor = LSFExecutor(read_timing_site(request["lsf_config"])[0])
        record = read_json(controller)
        if record["status"] not in {"DONE", "EXIT"}:
            # The controller cancels its jobs on its next cycle; give it a moment.
            deadline = time.time() + 60
            while time.time() < deadline and read_status(root)["status"] != "CANCELLED":
                time.sleep(2)
            if read_status(root)["status"] != "CANCELLED":
                result["controller"] = executor.cancel(executor.poll(record))["status"]
                result["note"] = "controller killed; worker jobs may need `bkill` by name prefix"
    result["status"] = read_status(root)["status"]
    return result


__all__ = ["collect", "submit_controller", "follow", "cancel", "collect_rows"]
