"""In-job ABBA driver: two warm arm servers, strictly alternating compiles.

Runs in the harness environment (never imports Qiskit):

    python -m benchpress_timing.supervisor <attempt-dir>/spec.json

Every finished block is appended (and fsynced) to ``blocks.jsonl`` before the
next one starts, so a job killed by the scheduler keeps its completed blocks.
``receipt.json`` is written last.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import select
import signal
import socket
import subprocess
import sys
import time

import psutil

from benchpress_compare.executors.local import worker_environment
from benchpress_compare.identity import atomic_write_json, read_json

from .common import ARMS, BLOCK_OK, ORDERS

HELLO_TIMEOUT = 600
LOAD_TIMEOUT = 300
WARMUP_TIMEOUT = 300
SAMPLE_SECONDS = 0.1


class ServerLimit(Exception):
    """A server exceeded its time or memory budget, or died."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class Interrupted(Exception):
    pass


STOP = {"requested": False}


def _request_stop(_signum, _frame):
    STOP["requested"] = True


def host_facts() -> dict:
    model = None
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return {
        "hostname": socket.gethostname(),
        "cpu_model": model or platform.processor() or "unknown",
        "cpu_count": os.cpu_count(),
        "affinity": sorted(os.sched_getaffinity(0)),
        "loadavg": list(os.getloadavg()),
        "lsb_jobid": os.environ.get("LSB_JOBID"),
        "lsb_hosts": os.environ.get("LSB_HOSTS"),
        "lsb_bind_cpu_list": os.environ.get("LSB_BIND_CPU_LIST"),
    }


def choose_cpu() -> tuple[int | None, str]:
    """Pin both servers to one core only when that core is ours.

    Pinning to an arbitrary core of a shared host could stack several jobs on
    the same core, so without a scheduler binding the servers stay unpinned.
    """
    bound = os.environ.get("LSB_BIND_CPU_LIST")
    if bound:
        first = bound.replace(" ", "").split(",")[0].split("-")[0]
        if first.isdigit():
            return int(first), "lsf-binding"
    affinity = sorted(os.sched_getaffinity(0))
    if len(affinity) == 1:
        return affinity[0], "single-cpu-affinity"
    return None, "unpinned"


class ArmServer:
    def __init__(self, arm, spec, attempt_dir, cpu):
        self.arm = arm
        build = spec["builds"][arm]
        self.memory_bytes = int(spec["worker_memory_gb"] * 1024**3)
        scratch = Path(attempt_dir) / f"scratch-{arm}"
        command = [
            build["env_python"],
            "-I",
            spec["server_script"],
            "--manifest",
            build["manifest_path"],
            "--build-id",
            build["build_id"],
            "--runtime-profile",
            json.dumps(spec["runtime_profile"], sort_keys=True),
            "--scratch",
            str(scratch),
        ]
        if cpu is not None:
            command += ["--cpu", str(cpu)]
        environment = worker_environment(spec["runtime_profile"], scratch)
        self.log = (Path(attempt_dir) / f"server-{arm}.log").open("ab")
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            env=environment,
            cwd=attempt_dir,
            start_new_session=True,
        )
        self.buffer = b""
        self.peak_rss = 0

    def _rss(self):
        try:
            process = psutil.Process(self.process.pid)
            return sum(
                item.memory_info().rss for item in [process, *process.children(recursive=True)]
            )
        except psutil.Error:
            return 0

    def request(self, payload: dict, timeout: float | None) -> dict:
        try:
            self.process.stdin.write((json.dumps(payload) + "\n").encode())
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ServerLimit("SERVER_DIED", f"{self.arm} server pipe closed: {exc}") from exc
        deadline = None if timeout is None else time.monotonic() + timeout
        descriptor = self.process.stdout.fileno()
        while True:
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                return json.loads(line)
            if STOP["requested"]:
                raise Interrupted()
            ready, _, _ = select.select([descriptor], [], [], SAMPLE_SECONDS)
            if ready:
                chunk = os.read(descriptor, 1 << 16)
                if not chunk:
                    raise ServerLimit(
                        "SERVER_DIED", f"{self.arm} server exited ({self.process.poll()})"
                    )
                self.buffer += chunk
                continue
            rss = self._rss()
            self.peak_rss = max(self.peak_rss, rss)
            if rss > self.memory_bytes:
                raise ServerLimit("RESOURCE_LIMIT", f"{self.arm} server memory {rss} bytes")
            if deadline is not None and time.monotonic() > deadline:
                raise ServerLimit("TIMEOUT", f"{self.arm} server exceeded {timeout:.0f} s")

    def close(self, *, kill=False):
        if self.process.poll() is None and not kill:
            try:
                self.process.stdin.write(b'{"op": "exit"}\n')
                self.process.stdin.flush()
                self.process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                kill = True
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait()
        self.log.close()


class Servers:
    """Both arm servers, restartable after a timeout or limit."""

    def __init__(self, spec, attempt_dir, cpu):
        self.spec, self.attempt_dir, self.cpu = spec, attempt_dir, cpu
        self.servers = {}
        self.hello = {}
        self.warmed = False
        self.loaded = None
        self.starts = 0

    def start(self):
        self.servers = {arm: ArmServer(arm, self.spec, self.attempt_dir, self.cpu) for arm in ARMS}
        self.starts += 1
        self.warmed = False
        self.loaded = None
        for arm in ARMS:
            reply = self.servers[arm].request({"op": "hello"}, HELLO_TIMEOUT)
            self.hello.setdefault(arm, reply)
            if not reply.get("ok"):
                raise RuntimeError(f"{arm} server failed to start: {reply.get('error')}")

    def stop(self, *, kill=False):
        for server in self.servers.values():
            server.close(kill=kill)
        self.servers = {}

    def __getitem__(self, arm):
        return self.servers[arm]


def _check(reply, what):
    if not reply.get("ok"):
        raise RuntimeError(f"{what}: {reply.get('error')}")
    return reply


def run_block(block: dict, case: dict, servers: Servers) -> dict:
    result = {
        "block_id": block["block_id"],
        "case_id": block["case_id"],
        "input_id": block["input_id"],
        "seed": block["seed"],
        "replicate": block["replicate"],
        "order": block["order"],
        "cycles": block["cycles"],
        "compiles": [],
        "started_at": time.time(),
    }
    load = {
        "op": "load",
        "fixture_path": case["fixture_path"],
        "fixture_hash": case["fixture_hash"],
        "target_path": case["target_path"],
        "target_hash": case["target_hash"],
    }
    if servers.loaded != block["case_id"]:
        for arm in ARMS:
            reply = servers[arm].request(load, LOAD_TIMEOUT)
            if not reply.get("ok"):
                return {**result, "status": "HARNESS_FAILED", "error": reply.get("error")}
        servers.loaded = block["case_id"]
    if not servers.warmed:
        for arm in ARMS:
            reply = servers[arm].request({"op": "warmup", "level": block["level"]}, WARMUP_TIMEOUT)
            if not reply.get("ok"):
                return {**result, "status": "HARNESS_FAILED", "error": reply.get("error")}
        servers.warmed = True
    letters = ORDERS[block["order"]]
    timeout = block["compile_timeout_seconds"]
    compile_request = {"op": "compile", "level": block["level"], "seed": block["seed"]}
    if block["warm"]:
        for arm in dict.fromkeys(letters):
            reply = servers[arm].request({**compile_request, "measure": False}, timeout)
            if not reply.get("ok"):
                return {
                    **result,
                    "status": "COMPILER_FAILED",
                    "failed_arm": arm,
                    "error": reply.get("error"),
                }
    for cycle in range(block["cycles"]):
        for position, arm in enumerate(letters):
            first = letters.index(arm) == position
            last = len(letters) - 1 - letters[::-1].index(arm) == position
            measure = (cycle == 0 and first) or (cycle == block["cycles"] - 1 and last)
            reply = servers[arm].request({**compile_request, "measure": measure}, timeout)
            if not reply.get("ok"):
                return {
                    **result,
                    "status": "COMPILER_FAILED",
                    "failed_arm": arm,
                    "error": reply.get("error"),
                }
            reply.pop("ok")
            result["compiles"].append({"cycle": cycle, "position": position, "arm": arm, **reply})
    return {**result, "status": BLOCK_OK, "finished_at": time.time()}


def _append(path: Path, row: dict) -> None:
    with path.open("a") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def run_job(spec_path) -> int:
    spec_path = Path(spec_path).resolve()
    attempt_dir = spec_path.parent
    spec = read_json(spec_path)
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR2):
        signal.signal(signum, _request_stop)
    cases = {case["case_id"]: case for case in spec["cases"]}
    journal = attempt_dir / "blocks.jsonl"
    done = set()
    if journal.exists():
        done = {json.loads(line)["block_id"] for line in journal.read_text().splitlines() if line}
    cpu, pinning = choose_cpu()
    receipt = {
        "schema_version": 1,
        "kind": "benchpress-timing-job-receipt",
        "timing_plan_hash": spec["timing_plan_hash"],
        "job_index": spec["job_index"],
        "attempt": spec["attempt"],
        "host": host_facts(),
        "pinning": {"cpu": cpu, "policy": pinning},
        "started_at": time.time(),
    }
    servers = Servers(spec, attempt_dir, cpu)
    status = "DONE"
    try:
        servers.start()
        for block in spec["blocks"]:
            if block["block_id"] in done:
                continue
            try:
                row = run_block(block, cases[block["case_id"]], servers)
            except ServerLimit as limit:
                row = {
                    "block_id": block["block_id"],
                    "case_id": block["case_id"],
                    "input_id": block["input_id"],
                    "seed": block["seed"],
                    "replicate": block["replicate"],
                    "order": block["order"],
                    "status": limit.status,
                    "error": limit.reason,
                    "compiles": [],
                }
                servers.stop(kill=True)
                servers.start()
            _append(journal, row)
            done.add(block["block_id"])
    except Interrupted:
        status = "INTERRUPTED"
    except Exception as error:  # attestation, protocol or restart failure
        status = "HARNESS_FAILED"
        receipt["error"] = f"{type(error).__name__}: {error}"
    finally:
        servers.stop(kill=status != "DONE")
    receipt.update(
        status=status,
        finished_at=time.time(),
        servers=servers.hello,
        server_starts=servers.starts,
        loadavg_end=list(os.getloadavg()),
        blocks_completed=len(done),
        blocks_planned=len(spec["blocks"]),
    )
    atomic_write_json(attempt_dir / "receipt.json", receipt)
    return 0 if status == "DONE" else 3


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    return run_job(arguments[0])


if __name__ == "__main__":
    raise SystemExit(main())
