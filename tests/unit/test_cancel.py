"""Unit tests for the kill-switch core (MOD-14 T-14-01, T-14-02, T-14-03, T-14-13)."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from vigil.cancel import CancelRegistry, CancelToken, FireRecord, in_signal_handler
from vigil.errors import Cancelled


async def _deliver_tick(times: int = 3) -> None:
    """Let the loop run the delivery callbacks that ``fire()`` scheduled."""
    for _ in range(times):
        await asyncio.sleep(0)


def test_14_01_token_semantics() -> None:
    token = CancelToken(name="r_run")
    assert token.fired is False
    assert token.fires == []
    assert token.dupes == {}

    assert token.fire("cost_overrun:1.50", "auto_budget", actor="budget") is True
    first_ns = token.fired_mono_ns
    assert token.fired is True
    assert token.reason == "cost_overrun:1.50"
    assert token.channel == "auto_budget"
    assert token.actor == "budget"
    assert first_ns is not None
    assert [(rec.channel, rec.reason) for rec in token.fires] == [("auto_budget", "cost_overrun:1.50")]
    assert token.fires[0].thread == "loop"  # no loop yet: the main thread is the loop thread

    # a second fire on a *new* channel is recorded but never wins
    assert token.fire("signal:SIGTERM", "signal", actor="os") is False
    assert token.reason == "cost_overrun:1.50"
    assert token.channel == "auto_budget"
    assert token.actor == "budget"
    assert token.fired_mono_ns == first_ns
    assert [rec.channel for rec in token.fires] == ["auto_budget", "signal"]

    # repeats of an already-recorded channel only bump the dupe counter
    assert token.fire("signal:SIGTERM again", "signal") is False
    assert [rec.channel for rec in token.fires] == ["auto_budget", "signal"]
    assert token.dupes == {"signal": 1}
    assert token.fires[0].reason == "cost_overrun:1.50"


async def test_14_01_wait_wakes_within_10ms_of_a_thread_fire() -> None:
    token = CancelToken(name="r_run")
    waiter = asyncio.ensure_future(token.wait())
    await asyncio.sleep(0.02)  # park the waiter before the kill arrives

    thread = threading.Thread(target=token.fire, args=("dashboard kill", "dashboard"), name="kill")
    thread.start()
    await asyncio.wait_for(waiter, 2.0)
    woke_ns = time.monotonic_ns()
    thread.join()

    assert token.fired is True
    assert token.fired_mono_ns is not None
    # WHAT THIS BOUND IS FOR, and why it moved from 10 ms to 100 ms.
    #
    # The claim is that a kill fired from ANOTHER THREAD wakes the waiter through
    # `call_soon_threadsafe` rather than by polling: event-driven, not interval-driven. What proves that
    # is the wake happening far sooner than any polling interval in the system -- the monitor tailer
    # polls at 250 ms -- not a specific microsecond count.
    #
    # The 10 ms bound was a measurement on an idle machine (it actually takes about 0.2 ms here) that
    # had hardened into an assertion. It failed once under `make gate`, where lint and mypy run alongside
    # and the box is genuinely loaded, and passed 8 times out of 8 in isolation: a test that fails when
    # the machine is busy is testing the machine. 100 ms keeps the property (400x below any polling
    # interval, 10x below the tailer) and stops the gate reporting a false failure.
    elapsed_ns = woke_ns - token.fired_mono_ns
    assert elapsed_ns < 100_000_000, (
        f"the waiter took {elapsed_ns / 1e6:.1f} ms to wake after a thread fired the token; "
        f"that is slow enough to suggest polling rather than call_soon_threadsafe"
    )
    assert token.fires[0].thread == "thread"  # fired from a non-loop thread
    assert token.fires[0].channel == "dashboard"


async def test_14_01_child_semantics() -> None:
    parent = CancelToken(name="root")
    child = parent.child("r_child")
    assert child.fired is False

    assert parent.fire("superseded", "api", actor="api:127.0.0.1") is True
    assert child.fired is False  # children are fired during delivery, on the loop
    await _deliver_tick()
    assert child.fired is True
    assert child.fired_mono_ns == parent.fired_mono_ns
    assert child.reason == "superseded"
    assert child.channel == "api"
    assert child.actor == "api:127.0.0.1"

    born = parent.child("r_late")
    assert born.fired is True  # born fired
    assert born.fired_mono_ns == parent.fired_mono_ns  # one fire, one timestamp

    other = CancelToken(name="other")
    kid = other.child("r_other")
    assert kid.fire("child only", "cli") is True
    assert other.fired is False  # a child never fires its parent
    assert kid.reason == "child only"
    assert kid.channel == "cli"


async def test_14_02_fire_inside_a_record_write_is_reentrant() -> None:
    token = CancelToken(name="r_run")
    lines: list[str] = []
    flag_inside: list[bool] = []

    def record() -> None:  # a TraceWriter.record()-shaped synchronous write
        lines.append("line:begin")
        token.fire("signal:SIGTERM", "signal", actor="os")
        flag_inside.append(token.fired)
        lines.append("line:end")

    def on_fire(tok: CancelToken, rec: FireRecord) -> None:
        tok.fire("again", "signal")  # re-entrant fire from inside delivery: a duplicate
        lines.append("delivered")

    token.on_fire(on_fire)
    record()

    assert flag_inside == [True]  # the flag flips immediately ...
    assert lines == ["line:begin", "line:end"]  # ... but no subscriber tore the write open
    await _deliver_tick()
    assert lines == ["line:begin", "line:end", "delivered"]
    assert token.dupes == {"signal": 1}
    assert [rec.channel for rec in token.fires] == ["signal"]
    assert token.reason == "signal:SIGTERM"


def test_14_02_fire_without_a_running_loop_delivers_inline() -> None:
    token = CancelToken(name="pre_loop")
    seen: list[FireRecord] = []
    token.on_fire(lambda tok, rec: seen.append(rec))

    assert token.fire("fired before run()", "cli") is True
    assert [rec.channel for rec in seen] == ["cli"]  # no loop: delivered inline

    asyncio.run(asyncio.wait_for(token.wait(), 1.0))  # waiting later still returns at once


def test_fire_from_a_signal_handler_is_labelled_signal() -> None:
    token = CancelToken(name="r_run")
    with in_signal_handler():
        assert token.fire("signal:SIGINT", "signal", actor="os") is True
    assert token.fires[0].thread == "signal"


def test_check_raises_cancelled_with_reason_and_channel() -> None:
    token = CancelToken(name="r_run")
    token.check()  # not fired: never raises

    token.fire("wall_hard:660", "auto_wallclock")
    with pytest.raises(Cancelled) as excinfo:
        token.check()
    assert excinfo.value.reason == "wall_hard:660"
    assert excinfo.value.channel == "auto_wallclock"


def test_reason_is_clipped_and_stripped_of_control_characters() -> None:
    token = CancelToken(name="r_run")
    token.fire("  ign\x00ore\x1b\nme  " + "x" * 500, "pr_comment", actor="mallory")

    assert token.reason is not None
    assert token.reason.startswith("ignoreme")
    assert len(token.reason) == 200
    assert all(char.isprintable() for char in token.reason)


async def test_on_fire_unsubscribe_stops_delivery() -> None:
    token = CancelToken(name="r_run")
    calls: list[str] = []
    off = token.on_fire(lambda tok, rec: calls.append("a"))
    token.on_fire(lambda tok, rec: calls.append("b"))
    off()
    off()  # idempotent

    token.fire("stop", "cli")
    await _deliver_tick()
    assert calls == ["b"]


async def test_a_subscriber_that_arrives_after_the_fire_is_still_called() -> None:
    token = CancelToken(name="r_run")
    token.fire("stop", "cli")
    await _deliver_tick()

    seen: list[FireRecord] = []
    token.on_fire(lambda tok, rec: seen.append(rec))
    await _deliver_tick()
    assert [rec.channel for rec in seen] == ["cli"]


async def test_a_broken_subscriber_does_not_stop_the_others() -> None:
    token = CancelToken(name="r_run")
    calls: list[str] = []

    def boom(tok: CancelToken, rec: FireRecord) -> None:
        raise RuntimeError("subscriber bug")

    token.on_fire(boom)
    token.on_fire(lambda tok, rec: calls.append("second"))

    token.fire("stop", "cli")
    await _deliver_tick()
    assert calls == ["second"]


def test_14_03_registry_fire_outcomes() -> None:
    registry = CancelRegistry()
    assert registry.get("r_missing") is None
    assert registry.fire("r_missing", "stop", "cli") == "unknown"

    token = registry.new_run("r_a")
    assert registry.get("r_a") is token
    assert registry.new_run("r_a") is token  # idempotent while running
    assert token.fired is False

    assert registry.fire("r_a", "dashboard kill", "dashboard", actor="mc:127.0.0.1") == "fired"
    assert registry.fire("r_a", "dashboard kill", "dashboard") == "duplicate"
    assert token.reason == "dashboard kill"
    assert token.actor == "mc:127.0.0.1"

    registry.mark_finishing("r_a")
    assert registry.fire("r_a", "late kill", "cli") == "finishing"
    registry.mark_done("r_a")
    assert registry.fire("r_a", "late kill", "cli") == "not_running"
    assert registry.get("r_a") is token

    registry.mark_finishing("r_never_seen")  # unknown ids are ignored, never raised
    registry.mark_done("r_never_seen")

    fresh = registry.new_run("r_a")  # a terminal id may be reused
    assert fresh is not token
    assert fresh.fired is False


def test_14_13_terminal_runs_write_nothing() -> None:
    registry = CancelRegistry()
    finishing = registry.new_run("r_fin")
    done = registry.new_run("r_done")
    registry.mark_finishing("r_fin")
    registry.mark_done("r_done")

    seen: list[FireRecord] = []
    finishing.on_fire(lambda tok, rec: seen.append(rec))
    done.on_fire(lambda tok, rec: seen.append(rec))

    assert registry.fire("r_fin", "late", "cli") == "finishing"
    assert registry.fire("r_done", "late", "cli") == "not_running"
    assert finishing.fired is False
    assert done.fired is False
    assert seen == []
    assert registry.root.fired is False


async def test_14_03_fire_all_skips_terminal_runs() -> None:
    registry = CancelRegistry()
    running_a = registry.new_run("r_a")
    finishing = registry.new_run("r_b")
    running_c = registry.new_run("r_c")
    done = registry.new_run("r_d")
    registry.mark_finishing("r_b")
    registry.mark_done("r_d")

    assert registry.fire_all("kill all", "signal", actor="os") == ["r_a", "r_c"]
    assert running_a.fired is True
    assert running_c.fired is True
    assert registry.root.fired is True
    assert running_a.reason == "kill all"
    assert running_a.channel == "signal"

    await _deliver_tick()  # the root latch now propagates: terminal runs stay untouched
    assert finishing.fired is False
    assert done.fired is False

    assert registry.new_run("r_late").fired is True  # R16: a run after a kill-all is born fired


def test_registry_drops_done_entries_after_the_grace_window() -> None:
    registry = CancelRegistry()
    registry.new_run("r_a")
    registry.mark_done("r_a")
    assert registry.get("r_a") is not None

    registry._done_mono_ns["r_a"] = time.monotonic_ns() - 61 * 1_000_000_000
    assert registry.get("r_a") is None
    assert registry.fire("r_a", "very late", "cli") == "unknown"
