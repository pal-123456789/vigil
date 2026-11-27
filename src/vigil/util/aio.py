"""Async primitives for cooperative cancellation: racing, shielding, fan-out.

MOD-01 §5.9 rules 3 and 5 are the specification for :func:`race_cancel` and :func:`shielded`; the
error precedence of :func:`flatten_eg` is MOD-01 §7 E30.  The module is L0 (MOD-01 §4.1), so it
depends on nothing but the standard library and :mod:`vigil.errors` — the token it races against is
described structurally by :class:`Cancellable` rather than imported from ``vigil.cancel`` (L1).

Two rules hold everywhere in here:

* Every task this module creates is kept in a strong-reference set until it is done.  The loop only
  holds weak references, so a fire-and-forget task could be garbage collected mid-flight.
* ``asyncio.CancelledError`` is never swallowed.  When the *wrapped* awaitable is cancelled its
  ``CancelledError`` belongs to that task and is consumed by :func:`_retire`; when *our* task is
  cancelled the error keeps propagating.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Iterable
from typing import Any, Final, Protocol, cast, runtime_checkable

from vigil.errors import BudgetExhausted, Cancelled, HeadMoved, InvariantViolation, Unsafe

__all__ = [
    "Cancellable",
    "Sleeper",
    "bounded_gather",
    "flatten_eg",
    "race_cancel",
    "shielded",
    "sleep_cancellable",
]

#: Strong references to every task in flight here (the loop keeps weak ones only).
_KEEP: set[asyncio.Future[Any]] = set()

#: MOD-01 §7 E30: Cancelled > BudgetExhausted > HeadMoved > Unsafe > InvariantViolation > first other.
_EG_PRIORITY: Final[tuple[type[BaseException], ...]] = (
    Cancelled,
    BudgetExhausted,
    HeadMoved,
    Unsafe,
    InvariantViolation,
)


@runtime_checkable
class Cancellable(Protocol):
    """The slice of ``vigil.cancel.CancelToken`` that this module needs.

    Structural on purpose: ``util/aio.py`` is L0 and must not import the L1 token module, and any
    object with these members (a test double, a fresh compensation token) races identically.
    """

    @property
    def fired(self) -> bool: ...

    @property
    def reason(self) -> str | None: ...

    @property
    def channel(self) -> str | None: ...

    def check(self) -> None: ...

    async def wait(self) -> None: ...


@runtime_checkable
class Sleeper(Protocol):
    """A clock with an awaitable ``sleep`` (MOD-15 §5.4 ``SystemClock`` / ``FixedClock``)."""

    async def sleep(self, delay_s: float) -> None: ...


@runtime_checkable
class _Closable(Protocol):
    def close(self) -> None: ...


def _retire(task: asyncio.Future[Any]) -> None:
    """Done callback: drop the strong reference and consume any exception nobody will await."""
    _KEEP.discard(task)
    if task.cancelled():
        return
    with contextlib.suppress(Exception):  # InvalidStateError only; cancellation handled above
        task.exception()


def _keep[F: asyncio.Future[Any]](task: F) -> F:
    """Track a task for the lifetime of the call (no dangling tasks, no unretrieved exceptions)."""
    _KEEP.add(task)
    task.add_done_callback(_retire)
    return task


async def _settle(task: asyncio.Future[Any], grace_s: float) -> None:
    """Cancel *task* if it is still running and wait, bounded, for it to unwind.

    Never raises on the wrapped awaitable's account: the point of the grace window is to let it
    close sockets and release locks without letting it hold the kill path open.  Cancellation of
    *our* task still propagates.
    """
    if not task.done():
        task.cancel()
    if task.done() or grace_s <= 0:
        return
    with contextlib.suppress(TimeoutError):
        await asyncio.wait({task}, timeout=grace_s)


async def race_cancel[T](
    aw: Awaitable[T],
    token: Cancellable,
    *,
    timeout_s: float | None = None,
    grace_s: float = 2.0,
) -> T:
    """Await *aw*, but lose the race against the kill token or the timeout.

    Raises :class:`~vigil.errors.Cancelled` as soon as the token fires, and :class:`TimeoutError`
    once *timeout_s* elapses — MOD-01 §5.3 catches ``TimeoutError`` and turns it into
    ``ToolResult(error, reason="timeout")``, so the timeout is raised rather than returned.  A
    result that lands in the same loop tick as a fire is discarded: the token is re-checked before
    the value is returned.

    The wrapped awaitable is always cancelled: on the fire and timeout paths it is awaited for up
    to *grace_s* so it unwinds, and when *our* task is cancelled instead it is still cancelled and
    stays tracked — a hard cancel must not be held open by cleanup that ignores cancellation.
    """
    task = _keep(asyncio.ensure_future(aw))
    waiter = _keep(asyncio.ensure_future(token.wait()))
    try:
        async with asyncio.timeout(timeout_s):
            done, _pending = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    except TimeoutError:
        await _settle(task, grace_s)
        raise
    finally:
        waiter.cancel()
        if not task.done():
            task.cancel()
    if task in done:
        token.check()  # a fire in the same loop tick wins over the value that just arrived
        return task.result()
    await _settle(task, grace_s)
    raise Cancelled(token.reason or "cancelled", token.channel or "unknown")


async def shielded[T](coro: Awaitable[T], *, timeout_s: float) -> T:
    """Run cleanup that must finish even when the caller is cancelled (compensation).

    The inner task is shielded from the caller's cancellation, so a kill that hard-cancels the run
    cannot interrupt the compensation it triggered.  If the caller is cancelled, this waits up to
    *timeout_s* for the cleanup and re-raises; if the cleanup overruns *timeout_s*, ``TimeoutError``
    propagates and the cleanup keeps running (MOD-14 §5.8 bounds compensation at 10 s).

    Callers pass a coroutine built on a fresh compensation token — never the fired run token
    (MOD-01 §5.9 rule 5); this helper takes no token of its own.
    """
    task = _keep(asyncio.ensure_future(coro))
    try:
        async with asyncio.timeout(timeout_s):
            return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait({task}, timeout=timeout_s)
        raise


def flatten_eg(eg: BaseExceptionGroup[BaseException]) -> BaseException:
    """The highest-priority leaf of an exception group (MOD-01 §7 E30).

    The dispatcher and the fan-out end every phase with ``raise flatten_eg(eg) from None`` so that
    no phase ever sees a group; a kill must win over a budget stop, which wins over the rest.
    """
    leaves = _leaves(eg)
    if not leaves:  # pragma: no cover - an empty group cannot be constructed
        return eg
    for exc_type in _EG_PRIORITY:
        for leaf in leaves:
            if isinstance(leaf, exc_type):
                return leaf
    return leaves[0]


def _leaves(group: BaseExceptionGroup[BaseException]) -> list[BaseException]:
    out: list[BaseException] = []
    for exc in group.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            out.extend(_leaves(exc))
        else:
            out.append(exc)
    return out


async def bounded_gather[T](
    aws: Iterable[Awaitable[T]], *, max_parallel: int, token: Cancellable | None = None
) -> list[T]:
    """Await every awaitable, at most *max_parallel* at a time, and return results in input order.

    Awaitables are only *started* once they hold a slot, so under a fixed clock ``max_parallel=1``
    makes trace order equal input order (MOD-01 §5.4, rule D1).  The token is re-checked after the
    slot is granted — the dispatcher's last gate before a handler starts (MOD-01 §5.3 step 9) — so a
    fire can never be followed by newly started work: in-flight work is cancelled and settled, the
    work that never started has its coroutine closed, and :class:`~vigil.errors.Cancelled`
    propagates for the caller to close those calls as ``not_started``.
    """
    if max_parallel < 1:
        raise ValueError("max_parallel must be at least 1")
    items = list(aws)
    if not items:
        return []
    results: list[T | None] = [None] * len(items)
    started = [False] * len(items)
    sem = asyncio.Semaphore(max_parallel)

    async def one(index: int, aw: Awaitable[T]) -> None:
        async with sem:
            if token is not None:
                token.check()  # queued behind the semaphore when the kill fired: never start
            started[index] = True
            if token is None:
                results[index] = await aw
            else:
                results[index] = await race_cancel(aw, token)

    try:
        async with asyncio.TaskGroup() as group:  # the group holds the strong references itself
            for index, aw in enumerate(items):  # creation order = call order
                group.create_task(one(index, aw), name=f"vigil-bounded-{index}")
    except* BaseException as eg:
        raise flatten_eg(eg) from None
    finally:
        for index, aw in enumerate(items):
            if not started[index]:
                _close_unstarted(aw)
    return [cast(T, result) for result in results]


def _close_unstarted[T](aw: Awaitable[T]) -> None:
    """Close a coroutine that never ran, so Python never warns "was never awaited"."""
    if isinstance(aw, _Closable):
        with contextlib.suppress(RuntimeError):
            aw.close()


async def sleep_cancellable(clock: Sleeper, delay_s: float, token: Cancellable) -> None:
    """Backoff sleep that aborts the instant the token fires (MOD-15 §5.4, T-15-06)."""
    await race_cancel(clock.sleep(delay_s), token, timeout_s=None)
