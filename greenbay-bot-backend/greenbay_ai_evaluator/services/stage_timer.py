"""Wall-clock timings per stage of an evaluation, for the outcome snapshot.

Two ways to use one timer, both a couple of ``time.perf_counter()`` calls (a
fraction of a microsecond each), so timing an evaluation costs nothing a
customer could notice:

    timer = StageTimer()

    with timer.stage("gemini"):        # the context manager: times its block
        price = gemini_price_research(...)

    ...a long block that already exists...
    timer.lap("vision")                # everything since the previous lap/stage

``lap`` exists so a long existing block can be timed by ADDING one line after
it instead of re-indenting it under a ``with``. Stages that repeat add up.
Nothing here can raise into the caller.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Iterator


class StageTimer:
    def __init__(self) -> None:
        self._start = time.perf_counter()
        self._last = self._start
        self.ms: dict[str, float] = {}

    def _add(self, name: str, seconds: float) -> None:
        self.ms[name] = round(self.ms.get(name, 0.0) + seconds * 1000.0, 1)

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Time the ``with`` block as *name*."""
        t0 = time.perf_counter()
        try:
            yield
        finally:
            now = time.perf_counter()
            self._add(name, now - t0)
            self._last = now

    def lap(self, name: str) -> None:
        """Book the time since the previous lap (or stage end) to *name*."""
        now = time.perf_counter()
        self._add(name, now - self._last)
        self._last = now

    def merge(self, other: dict | None, prefix: str = "") -> None:
        """Fold in timings measured elsewhere (for example per price provider)."""
        for name, value in (other or {}).items():
            try:
                self.ms[f"{prefix}{name}"] = round(float(value), 1)
            except (TypeError, ValueError):
                continue

    def total_ms(self) -> float:
        return round((time.perf_counter() - self._start) * 1000.0, 1)

    def snapshot(self) -> dict[str, float]:
        """Stage timings so far plus the running total, in milliseconds."""
        return {**self.ms, "total": self.total_ms()}
