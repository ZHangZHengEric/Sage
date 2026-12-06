"""Request-scoped framework timing independent of the tracing adapter."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import Any


_framework_phases: ContextVar[dict[str, tuple[int, float]] | None] = ContextVar(
    "framework_phases", default=None
)


@contextmanager
def collect_framework_phases(*, enabled: bool):
    totals: dict[str, tuple[int, float]] = {}
    token = _framework_phases.set(totals if enabled else None)
    try:
        yield totals
    finally:
        _framework_phases.reset(token)


def record_framework_phase(name: str, seconds: float) -> None:
    totals = _framework_phases.get()
    if totals is not None:
        count, elapsed = totals.get(name, (0, 0.0))
        totals[name] = count + 1, elapsed + seconds


def framework_phase_attributes(totals: dict[str, tuple[int, float]]) -> dict[str, Any]:
    return {
        "framework_phases": {
            name: {"count": count, "duration_ms": round(seconds * 1000, 3)}
            for name, (count, seconds) in totals.items()
        }
    } if totals else {}


@contextmanager
def measure_framework_phase(name: str):
    """Measure a phase in the Run summary without emitting a per-call log."""
    if _framework_phases.get() is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        record_framework_phase(name, perf_counter() - started)
