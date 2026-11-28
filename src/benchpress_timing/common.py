"""Shared constants and helpers of the timing mode (no Qiskit imports)."""

from __future__ import annotations

import json
from pathlib import Path
import time

from benchpress_compare.errors import CompareError, ExitCode
from benchpress_compare.identity import atomic_write_json, canonical_hash, file_hash

PACKAGE = Path(__file__).resolve().parent
SERVER_SCRIPT = PACKAGE / "arm_server.py"
PROFILES_PATH = PACKAGE.parents[1] / "data" / "timing_profiles.json"

ARMS = ("baseline", "evolve")
LETTER = {"baseline": "B", "evolve": "E"}
ORDERS = {
    "BEEB": ("baseline", "evolve", "evolve", "baseline"),
    "EBBE": ("evolve", "baseline", "baseline", "evolve"),
}
ORDER_NAMES = ("BEEB", "EBBE")
# Slices every report breaks the ratio down by, as the comparison report does.
SLICE_DIMENSIONS = ("level", "target_class", "band", "family")

# Block outcomes. Only OK blocks enter the ratio.
BLOCK_OK = "OK"
TERMINAL_RUN_STATES = {
    "COMPLETE",
    "COMPLETE_WITH_FAILURES",
    "NEEDS_RECONCILIATION",
    "CANCELLED",
    "FAILED",
}


class TimingError(CompareError):
    exit_code = ExitCode.CONFIGURATION


def load_timing_profiles() -> dict:
    try:
        return json.loads(PROFILES_PATH.read_text())
    except (OSError, ValueError) as exc:
        raise TimingError(f"Cannot read timing profiles {PROFILES_PATH}: {exc}") from exc


def code_hash() -> str:
    """Identity of the timing implementation (its sources and profiles)."""
    sources = {
        path.relative_to(PACKAGE).as_posix(): file_hash(path)
        for path in sorted(PACKAGE.rglob("*.py"))
        if "__pycache__" not in path.parts
    }
    return canonical_hash(
        {"schema_version": 1, "sources": sources, "profiles": file_hash(PROFILES_PATH)}
    )


def write_status(root: Path, status: str, **details) -> None:
    atomic_write_json(
        Path(root) / "state/status.json",
        {"schema_version": 1, "status": status, "updated_at": time.time(), **details},
    )


def read_status(root: Path) -> dict:
    path = Path(root) / "state/status.json"
    if not path.exists():
        return {"schema_version": 1, "status": "NEW"}
    return json.loads(path.read_text())
