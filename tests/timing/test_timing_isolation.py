"""The timing mode must not change the comparison harness or its identity."""

import inspect
from pathlib import Path
import tomllib

import benchpress_compare
import benchpress_timing
from benchpress_compare.worker import _attest_runtime, _environment, _fixture
from benchpress_compare.worker.adapter import preset

ROOT = Path(__file__).resolve().parents[2]


def test_timing_package_is_outside_the_hashed_and_packaged_harness():
    harness = Path(benchpress_compare.__file__).resolve().parent
    timing = Path(benchpress_timing.__file__).resolve().parent
    assert harness not in timing.parents and timing != harness
    with (ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)
    assert project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/benchpress_compare"
    ]
    assert "timing_profiles.json" not in str(
        project["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    )


def test_harness_never_imports_the_timing_package():
    for path in Path(benchpress_compare.__file__).resolve().parent.rglob("*.py"):
        assert "benchpress_timing" not in path.read_text(), path


def test_reused_private_helpers_keep_their_signatures():
    assert list(inspect.signature(_environment).parameters) == ["spec"]
    assert list(inspect.signature(_attest_runtime).parameters) == ["spec", "qiskit"]
    assert list(inspect.signature(_fixture).parameters) == ["path"]
    assert list(inspect.signature(preset).parameters) == ["target", "level", "seed"]
