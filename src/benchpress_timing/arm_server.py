"""Persistent per-arm compile server for the timing mode.

Run BY FILE PATH with an arm's own venv Python (``python -I arm_server.py ...``).
It imports only Qiskit and the harness modules already installed in that venv,
so the compile path and pass-manager configuration are exactly the ones the
comparison used. It speaks JSON lines: one request on stdin, one response on
the protocol stream (the original stdout). Everything else written to stdout
by libraries is redirected to stderr so it cannot corrupt the protocol.

Only ``preset(...)`` and ``PassManager.run(...)`` are timed. Building fresh
circuit and target objects, garbage collection, export and metrics are not.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import resource
import sys
import time
import traceback


def _rusage():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return {
        "ctx_voluntary": usage.ru_nvcsw,
        "ctx_involuntary": usage.ru_nivcsw,
        "minor_faults": usage.ru_minflt,
        "major_faults": usage.ru_majflt,
    }


def _delta(after, before):
    return {key: after[key] - before[key] for key in after}


def _rss():
    try:
        with open("/proc/self/statm") as stream:
            return int(stream.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


class Server:
    def __init__(self, args):
        self.args = args
        self.profile = json.loads(args.runtime_profile)
        self.spec = {
            "runtime_profile": self.profile,
            "output_dir": args.scratch,
            "manifest_path": args.manifest,
            "build_id": args.build_id,
        }
        self.logical = None
        self.snapshot = None
        self.fixture_hash = None
        self.target_hash = None
        self.ready_error = None
        self.hello = {}
        try:
            from benchpress_compare.worker import _environment

            settings = _environment(self.spec)
            started = time.perf_counter()
            import qiskit
            from benchpress_compare.worker import _attest_runtime
            from benchpress_compare.worker import adapter

            self.hello = {
                "qiskit_version": qiskit.__version__,
                "qiskit_origin": os.path.realpath(qiskit.__file__),
                "python": sys.version,
                "executable": sys.executable,
                "platform": platform.platform(),
                "environment": settings,
                "import_seconds": time.perf_counter() - started,
                "adapter_origin": os.path.realpath(adapter.__file__),
                "attestation": _attest_runtime(self.spec, qiskit),
                "pythonhashseed": os.environ.get("PYTHONHASHSEED"),
            }
        except Exception as error:  # reported through hello
            self.ready_error = f"{type(error).__name__}: {error}"
            self.hello = {"traceback": traceback.format_exc()}

    # -- requests ---------------------------------------------------------
    def op_hello(self, _request):
        response = {
            "ok": self.ready_error is None,
            "pid": os.getpid(),
            "affinity": sorted(os.sched_getaffinity(0)),
            **self.hello,
        }
        if self.ready_error:
            response["error"] = self.ready_error
        return response

    def op_load(self, request):
        from benchpress_compare.identity import read_json
        from benchpress_compare.worker import _fixture

        fixture, _circuit = _fixture(request["fixture_path"])
        if fixture["fixture_hash"] != request["fixture_hash"]:
            raise ValueError("Fixture hash differs from the timing plan")
        snapshot = read_json(request["target_path"])
        if snapshot.get("target_hash") != request["target_hash"]:
            raise ValueError("Target hash differs from the timing plan")
        self.logical = fixture["logical"]
        self.snapshot = snapshot
        self.fixture_hash = fixture["fixture_hash"]
        self.target_hash = snapshot["target_hash"]
        return {"ok": True}

    def op_warmup(self, request):
        """Pay one-time costs (lazy imports, plugins, native init) before timing."""
        from qiskit import QuantumCircuit
        from benchpress_compare.corpus.ir import export_circuit
        from benchpress_compare.metrics import measure
        from benchpress_compare.targets import import_target
        from benchpress_compare.worker.adapter import preset

        if self.snapshot is None:
            raise ValueError("warmup requires a loaded target")
        target = import_target(self.snapshot)
        width = max(2, min(5, target.num_qubits))
        circuit = QuantumCircuit(width)
        circuit.h(0)
        for qubit in range(width - 1):
            circuit.cx(qubit, qubit + 1)
        circuit.cx(width - 1, 0)
        started = time.perf_counter()
        manager, _ = preset(target, int(request.get("level", 2)), 0)
        output = manager.run(circuit)
        measure(export_circuit(output), self.snapshot["native_2q_names"])
        return {"ok": True, "seconds": time.perf_counter() - started}

    def op_compile(self, request):
        from benchpress_compare.corpus.ir import export_circuit, import_circuit
        from benchpress_compare.targets import import_target
        from benchpress_compare.worker.adapter import preset

        if self.logical is None:
            raise ValueError("compile requires a loaded fixture")
        # Fresh objects every time: no cache survives from the previous compile.
        circuit = import_circuit(self.logical)
        target = import_target(self.snapshot)
        gc.collect()
        usage_before = _rusage()
        cpu0, wall0 = time.process_time_ns(), time.perf_counter_ns()
        manager, _configured = preset(target, int(request["level"]), int(request["seed"]))
        cpu1, wall1 = time.process_time_ns(), time.perf_counter_ns()
        output = manager.run(circuit)
        cpu2, wall2 = time.process_time_ns(), time.perf_counter_ns()
        usage = _delta(_rusage(), usage_before)
        response = {
            "ok": True,
            "pm_cpu_ns": cpu1 - cpu0,
            "pm_wall_ns": wall1 - wall0,
            "run_cpu_ns": cpu2 - cpu1,
            "run_wall_ns": wall2 - wall1,
            "rss_bytes": _rss(),
            **usage,
        }
        if request.get("measure"):
            from benchpress_compare.identity import canonical_hash
            from benchpress_compare.metrics import measure

            serialized = export_circuit(output)
            metrics = measure(serialized, self.snapshot["native_2q_names"])
            response.update(
                N2=metrics["N2"], D2=metrics["D2"], output_hash=canonical_hash(serialized)
            )
        del output, manager, circuit, target
        return response

    def handle(self, request):
        operation = request.get("op")
        if operation == "hello":
            return self.op_hello(request)
        if self.ready_error is not None:
            return {"ok": False, "error": "server not ready: " + self.ready_error}
        handler = getattr(self, f"op_{operation}", None)
        if handler is None:
            return {"ok": False, "error": f"unknown op {operation!r}"}
        try:
            return handler(request)
        except Exception as error:
            return {
                "ok": False,
                "error": f"{type(error).__name__}: {error}",
                "traceback": traceback.format_exc(),
            }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--runtime-profile", required=True, help="frozen runtime profile JSON")
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--cpu", type=int)
    args = parser.parse_args(argv)
    if args.cpu is not None:
        os.sched_setaffinity(0, {args.cpu})
    # Keep the real stdout for the protocol; route everything else to stderr,
    # including native writes to file descriptor 1.
    protocol = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    server = Server(args)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        request = json.loads(line)
        if request.get("op") == "exit":
            break
        protocol.write(json.dumps(server.handle(request), sort_keys=True) + "\n")
        protocol.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
