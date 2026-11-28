"""The in-process event bus (MOD-13 §5).

The bus exists so a viewer can watch a run *as it happens*. It is deliberately **not** the audit
trail: the trace file is, and it is written first. If the bus drops an event, or a subscriber is
slow, or nobody is listening at all, the run is unaffected -- which is why `publish` can never
raise.

That separation matters for a second reason. Chained events go to the file; the bus also carries
*ephemeral* events (a heartbeat, a process tree) which must never enter the chain, because they
would make a fixed-clock replay depend on wall-clock sampling.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vigil.events import Event


@dataclass
class Resync:
    """Told to a subscriber when its cursor is too old for the ring.

    The subscriber must reload from the trace file rather than silently continue with a gap. A
    viewer with a hole in it is worse than a viewer that says "reloading".
    """

    run_id: str
    from_seq: int
    reason: str = "ring_gap"


@dataclass
class BusStats:
    """For the dashboard header and for tests."""

    published: int = 0
    dropped: int = 0
    subscribers: int = 0
    runs: int = 0
    ring_size: int = 0


class Subscription:
    """An async iterator over events, with bounded buffering.

    Bounded on purpose: a viewer that cannot keep up must not be able to grow the agent's memory
    until it dies. When the buffer is full the oldest events are dropped and the subscriber is told
    to resync.
    """

    def __init__(
        self,
        bus: "EventBus",
        run_id: str | None,
        *,
        since_seq: int = 0,
        maxsize: int = 512,
    ) -> None:
        self._bus = bus
        self.run_id = run_id
        self._queue: deque[Any] = deque(maxlen=maxsize)
        self._event = asyncio.Event()
        self._closed = False
        self._maxsize = maxsize
        self._last: dict[str, int] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        # Replay what the ring already holds, so a late subscriber sees the run so far.
        for ev in bus.ring(run_id) if run_id else []:
            if int(getattr(ev, "seq", -1)) >= since_seq:
                self._queue.append(ev)

    # -- delivery --------------------------------------------------------------
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def offer(self, ev: "Event", *, drop_oldest: bool = True) -> None:
        """Hand an event to this subscriber. Never raises.

        Called from `publish`, which may run on any thread, so the wake-up is scheduled on the loop
        rather than set directly.
        """
        if self._closed:
            return
        try:
            if len(self._queue) == self._maxsize and drop_oldest:
                self._queue.popleft()
                self._queue.append(Resync(run_id=str(getattr(ev, "run_id", "")), from_seq=0))
            self._queue.append(ev)
        except Exception:  # noqa: BLE001 - a viewer must never break a run
            self._bus.dropped += 1
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._event.set)
            except RuntimeError:
                self._event.set()
        else:
            self._event.set()

    def close(self) -> None:
        self._closed = True
        self._event.set()

    # -- iteration -------------------------------------------------------------
    def __aiter__(self) -> "Subscription":
        return self

    async def __anext__(self) -> Any:
        while True:
            if self._queue:
                item = self._queue.popleft()
                # Chained events only are deduped by seq; ephemeral ones have seq -1.
                seq = int(getattr(item, "seq", -1))
                run = str(getattr(item, "run_id", ""))
                if seq >= 0:
                    if seq <= self._last.get(run, -1):
                        continue
                    self._last[run] = seq
                return item
            if self._closed:
                raise StopAsyncIteration
            self._event.clear()
            await self._event.wait()


class EventBus:
    """Fan-out with a per-run ring buffer. Sync, thread-safe, never raises on publish."""

    def __init__(
        self,
        *,
        ring_size: int = 4096,
        max_runs: int = 8,
        max_subscribers: int = 16,
    ) -> None:
        self._rings: dict[str, deque[Any]] = {}
        self._order: deque[str] = deque(maxlen=max_runs)
        self._subs: set[Subscription] = set()
        self._lock = threading.RLock()
        self.ring_size = ring_size
        self.max_subscribers = max_subscribers
        self.published = 0
        self.dropped = 0

    # -- publishing ------------------------------------------------------------
    def publish(self, ev: "Event") -> None:
        """Record in the ring and fan out. Deliberately swallows every error."""
        try:
            run_id = str(getattr(ev, "run_id", "")) or "?"
            with self._lock:
                ring = self._rings.get(run_id)
                if ring is None:
                    ring = deque(maxlen=self.ring_size)
                    self._rings[run_id] = ring
                    self._order.append(run_id)
                    while len(self._rings) > len(self._order):
                        oldest = self._order[0]
                        if oldest in self._rings:
                            self._rings.pop(oldest, None)
                ring.append(ev)
                self.published += 1
                subs = list(self._subs)
            for sub in subs:
                if sub.run_id in (None, run_id):
                    sub.offer(ev)
        except Exception:  # noqa: BLE001 - the trace is the record; the bus is a convenience
            self.dropped += 1

    # -- subscribing -----------------------------------------------------------
    def subscribe(
        self,
        run_id: str | None,
        since_seq: int = 0,
        *,
        maxsize: int = 512,
    ) -> Subscription:
        with self._lock:
            if len(self._subs) >= self.max_subscribers:
                # Refuse rather than degrade an existing viewer.
                raise RuntimeError("too many subscribers")
            sub = Subscription(self, run_id, since_seq=since_seq, maxsize=maxsize)
            self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)
        sub.close()

    # -- reading ---------------------------------------------------------------
    def ring(self, run_id: str | None) -> list[Any]:
        """Events for a run, ascending. `None` means every known run, merged by seq."""
        with self._lock:
            if run_id is None:
                out: list[Any] = []
                for rid in list(self._order):
                    out.extend(self._rings.get(rid, ()))
                return sorted(out, key=lambda e: (str(getattr(e, "run_id", "")), int(getattr(e, "seq", -1))))
            return list(self._rings.get(run_id, ()))

    def last_seq(self, run_id: str) -> int:
        ring = self.ring(run_id)
        return int(getattr(ring[-1], "seq", -1)) if ring else -1

    def known_runs(self) -> list[str]:
        with self._lock:
            return list(self._order)

    def stats(self) -> BusStats:
        with self._lock:
            return BusStats(
                published=self.published,
                dropped=self.dropped,
                subscribers=len(self._subs),
                runs=len(self._rings),
                ring_size=self.ring_size,
            )


__all__ = ["BusStats", "EventBus", "Resync", "Subscription"]
