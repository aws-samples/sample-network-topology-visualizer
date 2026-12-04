"""Time safety net: checks the deadline given by the state function at every work-unit boundary
(ADR 0011 D12, ADR 0006 O14 2', plan §4, §6.4).

Each unit in the fixed work order (layer-1 pair batches -> the two ENI owner lookups -> layer-2
batches -> sources -> flow logs -> short usage batches -> quotas -> long cell slices) asks
`Deadline.step(phase, number, needed time)` before it starts. If time is short, EVERYTHING stops
there (latch: once short, later small units are not run either; picking and choosing would break
"what was cut = the tail of the order") -> the document is built from what finished -> the state
function publishes it.

Note: the only places in the engine that read a clock are `collect.utc_now` (observation time)
and THIS file (the two exceptions to invariant 2; static check E12 in `test_deadline.py`).
Elapsed time, deadline and remaining time are not put in the document (only in logs and
`--stats-out`). With no deadline given (local CLI, tests, structure build) there is no
`Deadline` and determinism is unchanged: same input + same cut point -> byte-identical output
(the cut-point exception to invariant 2, ADR 0006 O14 2', approved 2026-11-30).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from .model import Reason

# API of a reason the engine makes up itself; not an AWS API (the screen tells it apart from
# "AWS response timed out", canvas-principles §17.25-1).
DEADLINE_API = "nettopo:deadline"
# Reason for a cut cell or cut unit (observation 1.19.0, ADR 0006 O14 6: `api = nettopo:deadline`
# => `code = timeout`). No message: the same cut point must give the same bytes (2') and clock
# values such as seconds left must not leak in.
DEADLINE_REASON = Reason("timeout", DEADLINE_API, None)
# Human-readable line (after "nettopo:deadline: " in a source `why`, and the flow log `why`; before
# the 2026-12-01 correction it was the flow log `detail`). Always the same text, no clock values.
DEADLINE_TEXT = "이번 주기의 마감 전에 끝낼 시간이 없어 확인하지 못했다(시간 안전망)"

# Time needed per unit (plan §3.5 "unit time needed (deadline check)"; to be replaced with the M1
# p99). This belongs to the deadline check, not the plan coefficients (`utilization.Budget`), so it
# lives here: layers 1 and 2, sources and flow logs need not know the usage module (plan §4 put it
# in `Budget`; the values are unchanged).


@dataclass(frozen=True, slots=True)
class Needs:
    # one call (+ folding that batch): layer-2 batch, one probe, one flow log, usage metric batch
    call_s: float = 5.0
    # one service quota key (<= 2 calls)
    quota_s: float = 2.0
    # one layer-1 pair batch (8 pairs; recorded layer 1 24.5 s / 2 batches x margin)
    pair_chunk_s: float = 30.0
    # one ENI owner lookup after layer 1 (LB private IP, route `eni-` target)
    lookup_s: float = 10.0
    # minimum share for document assembly, serialization and history after a cut;
    # actual = max(this, nodes x build_per_node_s)
    engine_reserve_s: float = 10.0
    build_per_node_s: float = 0.5e-3

    def reserve_s(self, nodes: int) -> float:
        """Engine reserve (plan §3.5): time to build the document after a cut. Grows with the node
        count from the structure (documents for hundreds of accounts are tens of MB; a
        deterministic input)."""
        return max(self.engine_reserve_s, nodes * self.build_per_node_s)


NEEDS = Needs()

# Clock: one monotonic clock (changing the wall clock does not shake the deadline). Note: tests
# replace this name with a fake clock (advancing a fixed amount per unit, so the same input gives
# the same cut point, plan §12). Product code never passes `Deadline(clock=...)`.
CLOCK: Callable[[], float] = time.monotonic
CPU_CLOCK: Callable[[], float] = time.process_time


class DeadlineReached(BaseException):
    """Raised inside a blocked call by the backstop (the state function's timer, plan §7.2).

    Note: this is a `BaseException`. If the engine's many `except Exception` blocks (the places that
    turn a partial failure into "unread" for that cell) caught it, it would be recorded as that
    call's failure (`api_error`) rather than as the cut point. Only the phase loops catch it
    (layer 2, sources, flow logs, usage; they run one after another on the main thread).
    Layer 1 does not catch it: pair batches run in a thread pool, so it would only surface after
    the pool waits for its workers on close, and the Lambda timeout could come first. Layer 1's
    real mechanism is the batch-boundary check plus the state-function-only client config
    (`awsguard.state_function_config`). If it escapes the engine, the state function does not
    publish and ends with `CycleNotPublished` (error metric, kept in the DLQ).
    """


class Deadline:
    """One deadline. `seconds` = the engine's share given by the state function (time left minus
    the handler reserve); `reserve_s` = engine reserve for building the document after a cut.

    Latch: once `step` says "short", it is always "short" afterwards (after a big unit falls short,
    a small unit is not run even if it would fit in the time left; E22). The cut point
    (`cut_at` = (phase, unit number within that phase)) is recorded only the first time (for logs).
    """

    def __init__(
        self,
        seconds: float,
        *,
        reserve_s: float | None = None,
        needs: Needs | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        # Note: read the module names at CALL time (not frozen as default arguments); tests swap
        # `CLOCK` and `NEEDS` to advance "a fixed amount per unit"
        self._clock = clock or CLOCK
        self.needs = needs or NEEDS
        if reserve_s is None:
            reserve_s = self.needs.engine_reserve_s
        self.seconds = float(seconds)
        self.reserve_s = float(reserve_s)
        self._end = self._clock() + self.seconds - self.reserve_s
        self._latched = False
        self.cut_at: tuple[str, int] | None = None
        # Number of units asked (for logs: the whole run's unit count if not cut, else up to the
        # cut point)
        self.steps = 0

    def left(self) -> float:
        """Seconds left before cutting (engine reserve excluded; negative = already past)."""
        return self._end - self._clock()

    def widen_reserve(self, reserve_s: float) -> None:
        """Widen the engine reserve (by node count after reading the structure document,
        `Needs.reserve_s`). Never narrows it. Does not read the clock."""
        if reserve_s > self.reserve_s:
            self._end -= reserve_s - self.reserve_s
            self.reserve_s = float(reserve_s)

    def allows(self, need_s: float) -> bool:
        """May the next unit (needing `need_s`) start? Latch: once no, always no afterwards."""
        if self._latched:
            return False
        if self.left() >= need_s:
            return True
        self._latched = True
        return False

    def cut(self, phase: str, unit: int) -> None:
        """Record the cut point (first time only) and set the latch. Also reached when the backstop
        fires inside a unit (that unit counts as "not done")."""
        self._latched = True
        if self.cut_at is None:
            self.cut_at = (phase, unit)

    def step(self, phase: str, unit: int, need_s: float) -> bool:
        """Gate for one unit: `True` if it may run, otherwise record the cut point and return
        `False` (every later unit is `False` too)."""
        self.steps += 1
        if self.allows(need_s):
            return True
        self.cut(phase, unit)
        return False

    @property
    def stopped(self) -> bool:
        return self._latched


def open_step(deadline: Deadline | None, phase: str, unit: int, need_s: float) -> bool:
    """Always `True` without a deadline (local, tests, structure build), so phase code need not
    special-case `None`."""
    return deadline is None or deadline.step(phase, unit, need_s)


class PhaseTimer:
    """Time taken per phase (wall and CPU; only in logs and `--stats-out`, outside the document).

    Note: does not read the deadline clock (`CLOCK`). The tests' fake clock advances "a fixed
    amount per unit", so more measuring points would move the cut point. Measured values never
    enter the output."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        cpu_clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock or time.perf_counter
        self._cpu = cpu_clock or CPU_CLOCK
        self.wall: dict[str, float] = {}
        self.cpu: dict[str, float] = {}

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        start, start_cpu = self._clock(), self._cpu()
        try:
            yield
        finally:
            self.wall[name] = self.wall.get(name, 0.0) + (self._clock() - start)
            self.cpu[name] = self.cpu.get(name, 0.0) + (self._cpu() - start_cpu)

    def rounded(self) -> dict[str, float]:
        """By name, 0.1 s (the shape of one log line)."""
        return {k: round(v, 1) for k, v in sorted(self.wall.items())}
