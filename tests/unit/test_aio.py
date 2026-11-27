"""Unit tests for the async cancellation helpers (MOD-01 T-01-13/14/18, MOD-15 T-15-06)."""

from __future__ import annotations

import asyncio
import inspect
import time

import pytest

from vigil.cancel import CancelToken
from vigil.errors import BudgetExhausted, Cancelled, HeadMoved, InvariantViolation
from vigil.util.aio import bounded_gather, flatten_eg, race_cancel, shielded, sleep_cancellable


class _VirtualClock:
    """A FixedClock-shaped clock: a sleep costs no wall time."""

    def __init__(self) -> None:
        self.slept_s = 0.0

    async def sleep(self, delay_s: float) -> None:
        self.slept_s += delay_s
        await asyncio.sleep(0)


class _WallClock:
    """A SystemClock-shaped clock: a sleep really waits."""

    def __init__(self) -> None:
        self.slept_s = 0.0

    async def sleep(self, delay_s: float) -> None:
        self.slept_s += delay_s
        await asyncio.sleep(delay_s)


async def test_01_14_race_cancel_returns_the_value() -> None:
    token = CancelToken(name="r_run")

    async def work() -> str:
        await asyncio.sleep(0.01)
        return "reviewed"

    assert await race_cancel(work(), token, timeout_s=1.0) == "reviewed"
    assert token.fired is False


async def test_01_14_race_cancel_propagates_the_wrapped_error() -> None:
    token = CancelToken(name="r_run")

    async def work() -> None:
        raise BudgetExhausted("cost")

    with pytest.raises(BudgetExhausted):
        await race_cancel(work(), token, timeout_s=1.0)


async def test_01_14_race_cancel_raises_on_fire_and_cancels_the_work() -> None:
    token = CancelToken(name="r_run")
    observed: list[str] = []

    async def work() -> str:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            observed.append("cancelled")
            raise
        return "late result"

    asyncio.get_running_loop().call_later(0.02, token.fire, "kill during provider await", "dashboard")

    with pytest.raises(Cancelled) as excinfo:
        await race_cancel(work(), token, timeout_s=5.0)
    raised_ns = time.monotonic_ns()

    assert excinfo.value.reason == "kill during provider await"
    assert excinfo.value.channel == "dashboard"
    assert token.fired_mono_ns is not None
    assert raised_ns - token.fired_mono_ns < 50_000_000  # raises <= 50 ms after the fire
    assert observed == ["cancelled"]  # the wrapped coroutine was cancelled and unwound


async def test_01_14_race_cancel_leaves_no_dangling_tasks() -> None:
    token = CancelToken(name="r_run")
    before = len(asyncio.all_tasks())

    async def work() -> None:
        await asyncio.sleep(30)

    asyncio.get_running_loop().call_later(0.01, token.fire, "stop", "cli")
    with pytest.raises(Cancelled):
        await race_cancel(work(), token, timeout_s=5.0)

    await asyncio.sleep(0.01)
    assert len(asyncio.all_tasks()) == before  # the wrapped task is finished, not orphaned


async def test_01_14_race_cancel_timeout_cancels_the_work_and_raises() -> None:
    token = CancelToken(name="r_run")
    observed: list[str] = []

    async def work() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            observed.append("cancelled")
            raise

    with pytest.raises(TimeoutError):
        await race_cancel(work(), token, timeout_s=0.02)

    assert observed == ["cancelled"]
    assert token.fired is False


def test_01_18_flatten_eg_priority() -> None:
    kill = Cancelled("stop", "dashboard")
    group = ExceptionGroup("fan-out", [BudgetExhausted("cost"), kill, ValueError("other")])
    assert flatten_eg(group) is kill  # T-01-18

    budget = BudgetExhausted("cost")
    nested = ExceptionGroup(
        "nested", [ValueError("v"), ExceptionGroup("inner", [InvariantViolation("I7"), budget])]
    )
    assert flatten_eg(nested) is budget

    plain = ExceptionGroup("plain", [ValueError("only")])
    assert isinstance(flatten_eg(plain), ValueError)  # first other when nothing ranks

    ranked = ExceptionGroup("ranked", [ValueError("only"), HeadMoved("a" * 8, "b" * 8)])
    assert isinstance(flatten_eg(ranked), HeadMoved)  # MOD-01 §7 E30 order


async def test_01_13_bounded_gather_keeps_input_order_and_bounds_parallelism() -> None:
    live = 0
    peak = 0

    async def item(index: int, delay_s: float) -> int:
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        try:
            await asyncio.sleep(delay_s)
            return index
        finally:
            live -= 1

    delays = [0.04, 0.01, 0.03, 0.0]  # completion order is 3, 1, 2, 0
    results = await bounded_gather([item(index, delay) for index, delay in enumerate(delays)], max_parallel=2)
    assert results == [0, 1, 2, 3]
    assert peak == 2


async def test_01_13_bounded_gather_closes_unstarted_work_on_cancel() -> None:
    token = CancelToken(name="r_run")
    started: list[int] = []
    aborted: list[int] = []

    async def item(index: int) -> int:
        started.append(index)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            aborted.append(index)
            raise
        return index

    awaitables = [item(index) for index in range(4)]
    asyncio.get_running_loop().call_later(0.02, token.fire, "kill during fan-out", "dashboard")

    with pytest.raises(Cancelled):
        await bounded_gather(awaitables, max_parallel=2, token=token)

    await asyncio.sleep(0.01)  # let the in-flight work finish unwinding
    assert started == [0, 1]  # only the two that held a slot ever ran
    assert sorted(aborted) == [0, 1]  # in-flight work was cancelled, not abandoned
    for unstarted in awaitables[2:]:  # queued work is closed, never half-started
        assert inspect.getcoroutinestate(unstarted) == inspect.CORO_CLOSED


async def test_bounded_gather_handles_empty_and_invalid_parallelism() -> None:
    assert await bounded_gather([], max_parallel=2) == []
    with pytest.raises(ValueError):
        await bounded_gather([], max_parallel=0)


async def test_14_09_shielded_cleanup_finishes_after_the_caller_is_cancelled() -> None:
    finished = asyncio.Event()

    async def compensate() -> str:
        await asyncio.sleep(0.05)
        finished.set()
        return "compensated"

    async def caller() -> str:
        return await shielded(compensate(), timeout_s=2.0)

    task = asyncio.ensure_future(caller())
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()  # compensation completed despite the hard cancel


async def test_14_09_shielded_timeout_raises() -> None:
    async def slow() -> None:
        await asyncio.sleep(5)

    with pytest.raises(TimeoutError):
        await shielded(slow(), timeout_s=0.02)


async def test_15_06_sleep_cancellable_aborts_the_backoff_sleep() -> None:
    token = CancelToken(name="r_run")
    clock = _WallClock()
    asyncio.get_running_loop().call_later(0.01, token.fire, "wall_hard:660", "auto_wallclock")

    with pytest.raises(Cancelled):
        await sleep_cancellable(clock, 5.0, token)
    assert clock.slept_s == 5.0
    assert token.reason == "wall_hard:660"


async def test_15_06_sleep_cancellable_returns_on_a_virtual_clock() -> None:
    token = CancelToken(name="r_run")
    clock = _VirtualClock()

    await sleep_cancellable(clock, 3.0, token)
    assert clock.slept_s == 3.0
    assert token.fired is False
