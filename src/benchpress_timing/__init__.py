"""Runtime-ratio timing mode for BenchpressCompare.

A sibling of ``benchpress_compare``: it reuses that package read-only and is
deliberately kept outside it, so the comparison coordinator hash, the harness
wheel and every existing run are unaffected. See
``design/runtime_ratio_timing_mode.md``.
"""

__version__ = "0.1.0"
