"""The kill-switch core: one token, its fire records, and the per-process run registry.

MOD-14 §4.2 is authoritative for this module (``kickoff/CLAUDE.md`` §10: MOD-01 B4 takes
``cancel.py`` from MOD-14 K1).  The module is L1 and imports nothing but the standard library and
:mod:`vigil.errors`.

Three binding rules explain the shape of the code and are worth reading before changing anything:

1. :meth:`CancelToken.fire` holds ``threading.Lock`` only while it flips the flag and appends the
   record.  That makes it safe from a POSIX signal handler interrupting the loop thread between
   bytecodes, from a worker thread such as the MOD-14 sentinel, and from a re-entrant caller.
2. :meth:`CancelToken.fire` never writes a trace line, a store row or a subscriber.  It schedules
   :meth:`CancelToken._deliver` with ``loop.call_soon_threadsafe``, so a signal cannot tear a trace
   line mid-write: the event, the children and the ``on_fire`` callbacks are all handled on the
   loop thread.  With no running loop (a token fired before ``run()`` or after the loop closed)
   delivery happens inline and ``wait()`` resolves from the flag.
3. ``reason`` is untrusted display text — it can come from a kill file or a PR comment.  It is
   clipped to :data:`_MAX_REASON_CHARS` characters with control characters stripped on the way in,
   and it must never reach a policy decision or a prompt.

MOD-14 §4.1 files ``CancelRegistry`` under ``kill/registry.py``; the orchestrator build places it
here instead so that the token and its registry are one reviewable unit.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final, Literal, TypedDict

from vigil.errors import Cancelled

__all__ = [
    "CancelRegistry",
    "CancelToken",
    "FireOutcome",
    "FireRecord",
    "FireThread",
    "KillChannel",
    "RunEntry",
    "RunState",
    "in_signal_handler",
]

_log = logging.getLogger("vigil.cancel")

#: MOD-00 §2.  Kept local so that ``cancel.py`` stays free of ``vigil.models`` (L1 importing L0 is
#: fine, importing the models module is not part of this build); the members are identical to the
#: contract alias, so the two are interchangeable for a type checker.
KillChannel = Literal[
    "dashboard",
    "cli",
    "signal",
    "pr_comment",
    "kill_file",
    "auto_budget",
    "auto_wallclock",
    "auto_anomaly",
    "api",
]

#: Where a fire came from: the loop thread, a signal handler, or an ordinary worker thread.
FireThread = Literal["loop", "signal", "thread"]

#: Lifecycle of a run entry in :class:`CancelRegistry`.
RunState = Literal["running", "finishing", "done"]

#: The result of :meth:`CancelRegistry.fire`, exactly as MOD-14 §4.2 spells it.
FireOutcome = Literal["fired", "duplicate", "finishing", "not_running", "unknown"]

OnFire = Callable[["CancelToken", "FireRecord"], None]

_MAX_REASON_CHARS: Final = 200
_DONE_TTL_S: Final = 60.0
_NS_PER_S: Final = 1_000_000_000

_MAIN_THREAD_IDENT = threading.main_thread().ident


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """The loop of the calling thread, or ``None`` when it has none."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _clip_reason(reason: str) -> str:
    """Untrusted display text to at most :data:`_MAX_REASON_CHARS` printable characters."""
    printable = "".join(char for char in reason if char.isprintable())
    return printable.strip()[:_MAX_REASON_CHARS]


class _SignalMark(threading.local):
    """Per-thread depth of :func:`in_signal_handler` (a handler can itself be interrupted)."""

    depth: int = 0


_SIGNAL = _SignalMark()


@contextlib.contextmanager
def in_signal_handler() -> Iterator[None]:
    """Mark the calling thread as executing inside a signal handler.

    ``loop.add_signal_handler`` callbacks run on the loop thread and need nothing; the
    ``signal.signal`` path of MOD-14 §5.6 (Windows ``SIGBREAK``, POSIX handlers installed without
    asyncio) runs between bytecodes and is indistinguishable from ordinary main-thread code, so it
    wraps its handler in this context manager and :class:`FireRecord` labels the fire ``"signal"``.
    """
    _SIGNAL.depth += 1
    try:
        yield
    finally:
        _SIGNAL.depth = max(0, _SIGNAL.depth - 1)


def _classify_thread(loop_thread_id: int | None) -> FireThread:
    """Label the calling thread for :attr:`FireRecord.thread`."""
    if _SIGNAL.depth > 0:
        return "signal"
    ident = threading.get_ident()
    if loop_thread_id is not None:
        return "loop" if ident == loop_thread_id else "thread"
    return "loop" if ident == _MAIN_THREAD_IDENT else "thread"


@dataclass(frozen=True, slots=True)
class FireRecord:
    """One accepted fire.

    ``CancelToken.fires`` keeps the first record per channel, so a repeated fire never overwrites
    the record that carries the timestamp the harness measures latency against.
    """

    channel: KillChannel
    reason: str
    actor: str | None
    mono_ns: int
    thread: FireThread


class CancelToken:
    """A hierarchical, thread-safe, idempotent kill signal.

    ``fired`` is a plain boolean read without a lock (the GIL makes the read atomic), so a
    watchdog or a dispatcher gate can test it on the hot path.  Everything else is derived from the
    first fire and never changes afterwards.

    The token is deliberately *not* an :class:`asyncio.Event`: it must be firable from a signal
    handler, a worker thread and the loop thread, and observable before any loop exists.
    """

    __slots__ = (
        "__weakref__",
        "_actor",
        "_callbacks",
        "_channel",
        "_channel_records",
        "_children",
        "_delivered",
        "_dupes",
        "_event",
        "_fired",
        "_fires",
        "_lock",
        "_loop",
        "_loop_thread_id",
        "_mono_ns",
        "_name",
        "_parent",
        "_reason",
    )

    # Declared here (not annotated at the assignment) so that the child constructor can read the
    # parent's loop without a self-referential inference cycle.
    _loop: asyncio.AbstractEventLoop | None
    _loop_thread_id: int | None

    def __init__(
        self,
        *,
        name: str = "",
        parent: CancelToken | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._name = name
        self._parent = parent
        self._lock = threading.Lock()
        self._fired = False
        self._delivered = False
        self._reason: str | None = None
        self._channel: KillChannel | None = None
        self._actor: str | None = None
        self._mono_ns: int | None = None
        self._fires: list[FireRecord] = []
        self._channel_records: set[KillChannel] = set()
        self._dupes: dict[KillChannel, int] = {}
        self._callbacks: list[OnFire] = []
        self._children: weakref.WeakSet[CancelToken] = weakref.WeakSet()
        self._event: asyncio.Event | None = None

        inherited_thread: int | None = None
        if loop is None and parent is not None:
            loop = parent._loop
            inherited_thread = parent._loop_thread_id
        self._loop = loop if loop is not None else _running_loop()
        if self._loop is None:
            self._loop_thread_id = None
        elif inherited_thread is not None:
            self._loop_thread_id = inherited_thread
        else:
            self._loop_thread_id = threading.get_ident()

        if parent is not None:
            # Registering under the parent's lock and reading its flag there closes the window in
            # which a fire could otherwise miss a brand-new child.
            with parent._lock:
                parent._children.add(self)
                parent_record = parent._fires[0] if parent._fired and parent._fires else None
            if parent_record is not None:
                self._inherit(parent_record)

    # ------------------------------------------------------------------ state

    @property
    def name(self) -> str:
        return self._name

    @property
    def fired(self) -> bool:
        """Lock-free, GIL-atomic read of the flag (MOD-14 §4.2)."""
        return self._fired

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def channel(self) -> KillChannel | None:
        return self._channel

    @property
    def actor(self) -> str | None:
        return self._actor

    @property
    def fired_mono_ns(self) -> int | None:
        return self._mono_ns

    @property
    def fires(self) -> list[FireRecord]:
        """One record per distinct channel, first fire wins, in fire order."""
        return list(self._fires)

    @property
    def dupes(self) -> dict[KillChannel, int]:
        """Repeat count per channel: fires of an already-recorded channel."""
        return dict(self._dupes)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"CancelToken(name={self._name!r}, fired={self._fired!r}, channel={self._channel!r})"

    # ------------------------------------------------------------------ firing

    def fire(self, reason: str, channel: KillChannel, actor: str | None = None) -> bool:
        """Fire the token.  Returns ``True`` only for the very first fire.

        Later fires never overwrite the first ``reason``/``channel``/``actor``/``fired_mono_ns``;
        the first fire of each *channel* is appended to :attr:`fires` and every repeat bumps
        :attr:`dupes`.  The lock covers the mutation only, and delivery is scheduled — never run
        here (rules 1 and 2 in the module docstring).
        """
        record = FireRecord(
            channel=channel,
            reason=_clip_reason(reason),
            actor=actor,
            mono_ns=time.monotonic_ns(),
            thread=_classify_thread(self._loop_thread_id),
        )
        with self._lock:
            first = not self._fired
            if first:
                self._fired = True
                self._reason = record.reason
                self._channel = record.channel
                self._actor = record.actor
                self._mono_ns = record.mono_ns
            if record.channel in self._channel_records:
                self._dupes[record.channel] = self._dupes.get(record.channel, 0) + 1
            else:
                self._channel_records.add(record.channel)
                self._fires.append(record)
        if first:
            self._schedule(record)
        return first

    def _inherit(self, record: FireRecord) -> None:
        """Adopt a parent fire: one fire, one timestamp, and never a fire of the parent."""
        with self._lock:
            if self._fired:
                return
            self._fired = True
            self._reason = record.reason
            self._channel = record.channel
            self._actor = record.actor
            self._mono_ns = record.mono_ns
            inherited = FireRecord(
                channel=record.channel,
                reason=record.reason,
                actor=record.actor,
                mono_ns=record.mono_ns,
                thread=record.thread,
            )
            self._channel_records.add(inherited.channel)
            self._fires.append(inherited)
        self._schedule(inherited)

    def _schedule(self, record: FireRecord) -> None:
        """Hand the record to the loop thread; fall back to inline delivery with no running loop."""
        loop = self._loop
        if loop is not None and loop.is_running():
            with contextlib.suppress(RuntimeError):  # the loop closed since the check
                loop.call_soon_threadsafe(self._deliver, record)
                return
        self._deliver(record)

    def _deliver(self, record: FireRecord) -> None:
        """Loop thread: wake ``wait()``, propagate to children, then run callbacks in order."""
        self._delivered = True
        event = self._event
        if event is None:
            event = asyncio.Event()
            self._event = event
        event.set()
        for child in list(self._children):
            child._inherit(record)
        for callback in list(self._callbacks):
            self._run_callback(callback, record)

    def _run_callback(self, callback: OnFire, record: FireRecord) -> None:
        try:
            callback(self, record)
        except Exception:  # a broken subscriber must never break the kill path
            _log.exception("on_fire callback failed on token %r", self._name)

    # ------------------------------------------------------------------ observation

    def check(self) -> None:
        """Raise :class:`~vigil.errors.Cancelled` if the token has fired."""
        if self._fired:
            raise Cancelled(self._reason or "cancelled", self._channel or "unknown")

    async def wait(self) -> None:
        """Resolve when the fire is delivered.  Never raises ``Cancelled``.

        Fired-before-wait (no loop, inline delivery) resolves from the flag; otherwise the waiter
        parks on the delivery event, which ``_deliver`` sets on the loop thread.
        """
        if self._delivered:
            return
        event = self._event
        if event is None:
            event = asyncio.Event()
            self._event = event
            if self._delivered:  # delivery beat the assignment: never park on a stale event
                event.set()
        await event.wait()

    def on_fire(self, cb: OnFire) -> Callable[[], None]:
        """Subscribe to this token's fire; returns an idempotent unsubscribe callable.

        Callbacks run in registration order on the loop thread, each isolated from the others.  A
        subscriber that arrives after delivery has already happened is invoked on the loop thread
        (inline when there is no loop): a component must never miss a kill.
        """
        with self._lock:
            self._callbacks.append(cb)
            pending = self._fires[0] if self._fired and self._delivered and self._fires else None

        if pending is not None:
            loop = self._loop
            if loop is not None and loop.is_running():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._run_callback, cb, pending)
                    pending = None
            if pending is not None:  # pragma: no cover - no loop, or the loop closed
                self._run_callback(cb, pending)

        def unsubscribe() -> None:
            with self._lock, contextlib.suppress(ValueError):
                self._callbacks.remove(cb)

        return unsubscribe

    def child(self, name: str = "") -> CancelToken:
        """A child token: born fired if this token is fired, and never able to fire its parent."""
        return CancelToken(name=name, parent=self)


def _detach(token: CancelToken) -> None:
    """Drop a finished run from its parent's children so a later kill cannot relabel it.

    MOD-14 R7: a fire on a ``finishing``/``done`` entry writes nothing, and a process-wide fire of
    the registry root propagates through this set — a terminal run must not be reachable from it.
    """
    parent = token._parent
    if parent is None:
        return
    with parent._lock:
        parent._children.discard(token)


class RunEntry(TypedDict):
    """One entry of :class:`CancelRegistry` (MOD-14 §4.2)."""

    token: CancelToken
    state: RunState
    started_mono_ns: int


class CancelRegistry:
    """The process-wide token tree: a root latch plus one token per run.

    ``Done`` entries are kept for :data:`_DONE_TTL_S` seconds so that a late kill can still be told
    ``not_running`` instead of ``unknown`` (a late kill must be explainable, not silent).
    """

    def __init__(self, *, name: str = "root", loop: asyncio.AbstractEventLoop | None = None) -> None:
        self.root = CancelToken(name=name, loop=loop)
        self._lock = threading.Lock()
        self._runs: dict[str, RunEntry] = {}
        self._done_mono_ns: dict[str, int] = {}

    # ------------------------------------------------------------------ lifecycle

    def new_run(self, run_id: str) -> CancelToken:
        """A running run token, a child of :attr:`root`.

        Re-registering a *running* id returns the existing token instead of orphaning in-flight
        work; a terminal id is replaced.  If the root has already fired, the token is born fired and
        the run aborts before its first phase (MOD-14 R16).
        """
        with self._lock:
            self._prune_locked()
            entry = self._runs.get(run_id)
            if entry is not None and entry["state"] == "running":
                return entry["token"]
            token = self.root.child(run_id)
            self._runs[run_id] = RunEntry(token=token, state="running", started_mono_ns=time.monotonic_ns())
            self._done_mono_ns.pop(run_id, None)
        return token

    def get(self, run_id: str) -> CancelToken | None:
        with self._lock:
            self._prune_locked()
            entry = self._runs.get(run_id)
        return entry["token"] if entry is not None else None

    def mark_finishing(self, run_id: str) -> None:
        """Called by MOD-01 ``_finish`` *before* ``run_end``: no kill may relabel the run now."""
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None or entry["state"] != "running":
                return
            entry["state"] = "finishing"
            token = entry["token"]
        _detach(token)

    def mark_done(self, run_id: str) -> None:
        """Called after the trace is sealed; the entry is dropped after the 60 s grace."""
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return
            entry["state"] = "done"
            self._done_mono_ns[run_id] = time.monotonic_ns()
            token = entry["token"]
        _detach(token)

    # ------------------------------------------------------------------ firing

    def fire(self, run_id: str, reason: str, channel: KillChannel, actor: str | None = None) -> FireOutcome:
        """Fire one run.  A terminal run is reported, never touched, and writes nothing."""
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return "unknown"
            state = entry["state"]
            token = entry["token"]
        if state == "finishing":
            return "finishing"
        if state == "done":
            return "not_running"
        if token.fire(reason, channel, actor):
            return "fired"
        return "duplicate"

    def fire_all(self, reason: str, channel: KillChannel, actor: str | None = None) -> list[str]:
        """Fire every running run plus the root latch; returns the halted run ids in run order.

        Runs that are already fired are included (this is the delivered set, so a second
        ``KILL ALL`` stays idempotent); ``finishing``/``done``/unknown runs are not returned and are
        not touched.  The root fire is what makes a run that starts *after* the kill born fired.
        """
        with self._lock:
            self._prune_locked()
            running = [
                (run_id, entry["token"])
                for run_id, entry in self._runs.items()
                if entry["state"] == "running"
            ]
        self.root.fire(reason, channel, actor)
        for _run_id, token in running:
            token.fire(reason, channel, actor)
        return [run_id for run_id, _token in running]

    # ------------------------------------------------------------------ internals

    def _prune_locked(self) -> None:
        if not self._done_mono_ns:
            return
        cutoff = time.monotonic_ns() - int(_DONE_TTL_S * _NS_PER_S)
        stale = [run_id for run_id, done_ns in self._done_mono_ns.items() if done_ns <= cutoff]
        for run_id in stale:
            self._done_mono_ns.pop(run_id, None)
            entry = self._runs.get(run_id)
            if entry is not None and entry["state"] == "done":
                self._runs.pop(run_id, None)
