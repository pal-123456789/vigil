"""Tests for the registry of runs in flight (`vigil.monitor.active`, MOD-01 section 6.2).

The kill routes need exactly one thing from `RunManager`: given a run id, find the run and fire its
kill. A mistake here is either a dashboard that lies (a finished run listed as running, a token leaked
into the JSON the browser receives) or a kill that is dropped. These tests pin:

* the lifecycle: register, update, finish, and what `active()` / `running_ids()` / `all()` report;
* the privacy rule: `view()` is what crosses to the browser and must never carry the cancel token;
* `update()`'s contract: an unknown run is ignored, a known field is patched, anything else lands in
  `extra` -- and nothing can overwrite the run's identity or its `view` method;
* `fire()` / `fire_all()` delegate to the cancel registry and return ITS verdict, never an invented one
  (checked against the real `CancelRegistry` as well as a recording stub);
* thread safety, because runs execute on worker threads while the server reads on another.
"""

from __future__ import annotations

import json
import sys
import threading
from typing import Any

import pytest

from vigil.cancel import CancelRegistry
from vigil.errors import Cancelled
from vigil.monitor.active import ActiveRun, RunManager


class _Cancels:
    """A recording stand-in for `CancelRegistry`, returning whatever it is told to."""

    def __init__(self, verdict: Any = "fired", halted: Any = ("r1",)) -> None:
        self.verdict = verdict
        self.halted = halted
        self.fire_calls: list[tuple[Any, ...]] = []
        self.fire_all_calls: list[tuple[Any, ...]] = []

    def fire(self, *args: Any) -> Any:
        self.fire_calls.append(args)
        return self.verdict

    def fire_all(self, *args: Any) -> Any:
        self.fire_all_calls.append(args)
        return self.halted


# --------------------------------------------------------------------------- #
# register / get
# --------------------------------------------------------------------------- #
def test_register_returns_the_run_with_its_fields() -> None:
    manager = RunManager()
    token = object()
    run = manager.register(
        "r1", token=token, phase="GATHER", repo="o/r", pr=7, mode="live", started_ts="2026-11-29T00:00:00Z"
    )
    assert isinstance(run, ActiveRun)
    assert (run.run_id, run.phase, run.repo, run.pr, run.mode) == ("r1", "GATHER", "o/r", 7, "live")
    assert run.started_ts == "2026-11-29T00:00:00Z"
    assert run.status == "running"
    assert run.token is token
    assert manager.get("r1") is run


def test_register_defaults() -> None:
    run = RunManager().register("r1")
    assert (run.phase, run.status, run.mode, run.pr, run.repo, run.started_ts) == (
        "INIT",
        "running",
        "offline",
        0,
        "",
        "",
    )
    assert run.token is None
    assert run.extra == {}


def test_get_of_an_unknown_run_is_none() -> None:
    assert RunManager().get("nope") is None


def test_each_run_gets_its_own_extra_dict() -> None:
    """A shared mutable default would leak one run's progress into every other run's view."""
    manager = RunManager()
    first, second = manager.register("a"), manager.register("b")
    first.extra["cost"] = 1
    assert second.extra == {}


def test_registering_an_id_again_replaces_the_run_and_does_not_double_count() -> None:
    """A resumed run re-registers under its id. It must appear once, as running, with the new token."""
    manager = RunManager()
    manager.register("r1", token="old")
    manager.finish("r1", "killed")
    fresh = manager.register("r1", token="new")
    assert manager.get("r1") is fresh
    assert fresh.status == "running" and fresh.token == "new"
    assert len(manager.all()) == 1
    assert manager.running_ids() == ["r1"]


# --------------------------------------------------------------------------- #
# finish / active / all / running_ids
# --------------------------------------------------------------------------- #
def test_active_lists_only_running_runs_in_registration_order() -> None:
    manager = RunManager()
    for run_id in ("c", "a", "b"):
        manager.register(run_id)
    manager.finish("a")
    assert [r.run_id for r in manager.active()] == ["c", "b"]
    assert manager.running_ids() == ["c", "b"]


def test_finish_marks_the_run_but_keeps_it_visible() -> None:
    """The dashboard still shows what just finished; only `active()` forgets it."""
    manager = RunManager()
    manager.register("r1")
    manager.finish("r1")
    assert manager.get("r1") is not None
    assert manager.get("r1").status == "done"  # type: ignore[union-attr]
    assert [r.run_id for r in manager.all()] == ["r1"]
    assert manager.active() == []
    assert manager.running_ids() == []


@pytest.mark.parametrize("status", ["done", "killed", "failed", "escalated"])
def test_finish_records_the_given_status(status: str) -> None:
    manager = RunManager()
    manager.register("r1")
    manager.finish("r1", status)
    assert manager.get("r1").status == status  # type: ignore[union-attr]
    assert manager.running_ids() == []


def test_finish_of_an_unknown_run_is_ignored_and_does_not_create_it() -> None:
    manager = RunManager()
    manager.finish("ghost", "killed")
    assert manager.get("ghost") is None
    assert manager.all() == []


def test_all_returns_a_snapshot_not_the_live_registry() -> None:
    manager = RunManager()
    manager.register("a")
    snapshot = manager.all()
    manager.register("b")
    assert [r.run_id for r in snapshot] == ["a"]
    snapshot.clear()
    assert len(manager.all()) == 2, "mutating the returned list must not alter the registry"


def test_active_returns_a_snapshot_too() -> None:
    manager = RunManager()
    manager.register("a")
    listing = manager.active()
    listing.clear()
    assert manager.running_ids() == ["a"]


# --------------------------------------------------------------------------- #
# update
# --------------------------------------------------------------------------- #
def test_update_patches_known_fields() -> None:
    manager = RunManager()
    run = manager.register("r1")
    manager.update("r1", phase="ACT", repo="o/r", pr=9, mode="replay", started_ts="t0", status="finishing")
    assert (run.phase, run.repo, run.pr, run.mode, run.started_ts, run.status) == (
        "ACT",
        "o/r",
        9,
        "replay",
        "t0",
        "finishing",
    )
    assert run.extra == {}, "a known field must not also be copied into extra"


def test_update_of_status_moves_a_run_out_of_active() -> None:
    manager = RunManager()
    manager.register("r1")
    manager.update("r1", status="done")
    assert manager.running_ids() == []


def test_update_routes_unknown_keys_to_extra() -> None:
    manager = RunManager()
    run = manager.register("r1")
    manager.update("r1", cost_usd=0.25, findings=3)
    assert run.extra == {"cost_usd": 0.25, "findings": 3}
    assert not hasattr(run, "cost_usd")
    manager.update("r1", findings=4)
    assert run.extra["findings"] == 4, "a later update overwrites the earlier value"


def test_update_with_no_fields_changes_nothing() -> None:
    manager = RunManager()
    run = manager.register("r1", phase="PLAN")
    manager.update("r1")
    assert run.phase == "PLAN" and run.extra == {}


def test_update_of_an_unknown_run_is_silently_ignored() -> None:
    manager = RunManager()
    manager.update("ghost", phase="ACT", cost_usd=1.0, token="t")
    assert manager.get("ghost") is None, "update must never create a run"
    assert manager.all() == []


def test_update_can_replace_the_token() -> None:
    manager = RunManager()
    run = manager.register("r1")
    token = object()
    manager.update("r1", token=token)
    assert run.token is token
    assert "token" not in run.extra, "the token must not be filed under extra, where view() would copy it"


@pytest.mark.parametrize("reserved", ["view", "extra", "__class__", "__dict__"])
def test_update_cannot_overwrite_the_runs_identity_or_methods(reserved: str) -> None:
    """`update` decides 'is this a field?' with `hasattr`, which is also true for the `view` method,
    for `extra`, and for dunders. A caller reporting a progress key with one of those names used to
    replace the method (so every later `view()` raised and the whole dashboard list failed), replace
    the `extra` dict (so the next unknown key crashed), or raise out of `update` itself."""
    manager = RunManager()
    run = manager.register("r1", phase="GATHER")
    manager.update("r1", **{reserved: "x"})
    assert run.run_id == "r1"
    assert callable(run.view)
    assert isinstance(run.extra, dict)
    assert manager.get("r1") is run
    view = run.view()
    assert view["run_id"] == "r1"
    json.dumps(view)


# --------------------------------------------------------------------------- #
# view
# --------------------------------------------------------------------------- #
def test_view_is_a_json_safe_summary() -> None:
    manager = RunManager()
    manager.register("r1", phase="ACT", repo="o/r", pr=3, mode="live", started_ts="t0")
    manager.update("r1", cost_usd=0.5)
    view = manager.get("r1").view()  # type: ignore[union-attr]
    assert view == {
        "run_id": "r1",
        "phase": "ACT",
        "status": "running",
        "started_ts": "t0",
        "repo": "o/r",
        "pr": 3,
        "mode": "live",
        "cost_usd": 0.5,
    }
    assert json.loads(json.dumps(view)) == view


def test_view_never_includes_the_token() -> None:
    manager = RunManager(_Cancels())
    secret = object()
    manager.register("r1", token=secret)
    manager.update("r1", token=secret)
    view = manager.get("r1").view()  # type: ignore[union-attr]
    assert "token" not in view
    assert secret not in view.values()
    json.dumps(view)  # an object() token in the view would make this raise


def test_view_drops_a_token_that_was_smuggled_into_extra() -> None:
    run = ActiveRun(run_id="r1", token="real", extra={"token": "also-secret", "cost": 1})
    view = run.view()
    assert "token" not in view
    assert view["cost"] == 1
    assert "also-secret" not in json.dumps(view)
    assert "real" not in json.dumps(view)


def test_view_does_not_mutate_the_run() -> None:
    run = ActiveRun(run_id="r1", extra={"a": 1})
    view = run.view()
    view["a"] = 2
    view["phase"] = "tampered"
    assert run.extra == {"a": 1}
    assert run.phase == "INIT"


# --------------------------------------------------------------------------- #
# fire / fire_all
# --------------------------------------------------------------------------- #
def test_fire_delegates_with_every_argument() -> None:
    cancels = _Cancels(verdict="fired")
    manager = RunManager(cancels)
    assert manager.fire("r1", "operator said stop", "dashboard", "alice") == "fired"
    assert cancels.fire_calls == [("r1", "operator said stop", "dashboard", "alice")]


def test_fire_without_an_actor_passes_none() -> None:
    cancels = _Cancels()
    RunManager(cancels).fire("r1", "why", "cli")
    assert cancels.fire_calls == [("r1", "why", "cli", None)]


@pytest.mark.parametrize("verdict", ["fired", "duplicate", "finishing", "not_running", "unknown"])
def test_fire_returns_the_registrys_verdict_verbatim(verdict: str) -> None:
    assert RunManager(_Cancels(verdict=verdict)).fire("r1", "why", "api") == verdict


def test_fire_returns_a_string_whatever_the_registry_returns() -> None:
    assert RunManager(_Cancels(verdict=None)).fire("r1", "why", "api") == "None"


def test_fire_does_not_consult_its_own_run_table() -> None:
    """The registry owns the semantics: a run the manager has never heard of is still the registry's
    to judge (it may belong to another process's token tree)."""
    cancels = _Cancels(verdict="fired")
    assert RunManager(cancels).fire("never-registered", "why", "api") == "fired"
    assert len(cancels.fire_calls) == 1


def test_fire_does_not_touch_the_runs_status() -> None:
    """Marking the run killed is the run's own job once its token is observed; a route that did it
    would report a kill the run's gates never honoured."""
    manager = RunManager(_Cancels())
    manager.register("r1")
    manager.fire("r1", "why", "dashboard")
    assert manager.get("r1").status == "running"  # type: ignore[union-attr]


def test_fire_all_delegates_and_returns_the_halted_ids() -> None:
    cancels = _Cancels(halted=["r1", "r2"])
    result = RunManager(cancels).fire_all("stop everything", "dashboard", "bob")
    assert result == ["r1", "r2"]
    assert cancels.fire_all_calls == [("stop everything", "dashboard", "bob")]


def test_fire_all_returns_a_list_even_for_a_tuple() -> None:
    assert RunManager(_Cancels(halted=("a", "b"))).fire_all("why", "api") == ["a", "b"]


def test_without_a_cancel_registry_fire_says_unknown_and_fire_all_halts_nothing() -> None:
    manager = RunManager(cancels=None)
    manager.register("r1")
    assert manager.fire("r1", "why", "dashboard") == "unknown"
    assert manager.fire_all("why", "dashboard") == []
    assert manager.get("r1").status == "running"  # type: ignore[union-attr]


def test_the_default_manager_has_no_cancel_registry() -> None:
    manager = RunManager()
    assert manager.cancels is None
    assert manager.fire("r1", "why", "cli") == "unknown"


# --------------------------------------------------------------------------- #
# against the real CancelRegistry
# --------------------------------------------------------------------------- #
def test_fire_walks_the_real_registrys_verdicts() -> None:
    cancels = CancelRegistry()
    manager = RunManager(cancels)
    token = cancels.new_run("r1")
    manager.register("r1", token=token)

    assert manager.fire("ghost", "why", "dashboard") == "unknown"
    assert manager.fire("r1", "stop", "dashboard", "alice") == "fired"
    assert token.fired and token.reason == "stop" and token.channel == "dashboard"
    assert manager.fire("r1", "stop again", "dashboard", "alice") == "duplicate"
    assert token.reason == "stop", "a duplicate must not overwrite the first reason"

    other = cancels.new_run("r2")
    cancels.mark_finishing("r2")
    assert manager.fire("r2", "late", "dashboard") == "finishing"
    assert not other.fired

    third = cancels.new_run("r3")
    cancels.mark_done("r3")
    assert manager.fire("r3", "late", "dashboard") == "not_running"
    assert not third.fired


def test_fire_all_fires_every_running_run_in_the_real_registry() -> None:
    cancels = CancelRegistry()
    manager = RunManager(cancels)
    tokens = {run_id: cancels.new_run(run_id) for run_id in ("a", "b", "c")}
    for run_id, token in tokens.items():
        manager.register(run_id, token=token)
    cancels.mark_done("c")

    assert manager.fire_all("stop all", "dashboard", "ops") == ["a", "b"]
    assert tokens["a"].fired and tokens["b"].fired
    assert not tokens["c"].fired, "a finished run is reported, never touched"
    assert cancels.root.fired, "the root latch must fire so a run that starts later is born fired"


def test_a_token_held_by_the_manager_is_the_one_the_registry_fires() -> None:
    """The route reads `manager.get(id).token` to check the run's own gates; it must be the live token."""
    cancels = CancelRegistry()
    manager = RunManager(cancels)
    manager.register("r1", token=cancels.new_run("r1"))
    manager.fire("r1", "stop", "api")
    token = manager.get("r1").token  # type: ignore[union-attr]
    with pytest.raises(Cancelled):
        token.check()


# --------------------------------------------------------------------------- #
# thread safety
# --------------------------------------------------------------------------- #
THREADS = 8
RUNS_PER_THREAD = 150


def _run_threads(target: Any, count: int = THREADS) -> list[BaseException]:
    errors: list[BaseException] = []
    barrier = threading.Barrier(count)

    def wrapped(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            target(index)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a worker hung: possible deadlock"
    return errors


def test_concurrent_register_update_finish_keeps_counts_consistent() -> None:
    manager = RunManager()

    def worker(index: int) -> None:
        for n in range(RUNS_PER_THREAD):
            run_id = f"t{index}-{n}"
            manager.register(run_id, repo="o/r", pr=n)
            manager.update(run_id, phase="ACT", step=n)
            manager.update(run_id, phase="SUMMARIZE")
            if n % 2:
                manager.finish(run_id, "done")

    errors = _run_threads(worker)
    assert errors == []

    total = THREADS * RUNS_PER_THREAD
    assert len(manager.all()) == total
    assert len(manager.active()) == total // 2
    assert len(manager.running_ids()) == total // 2
    assert len({r.run_id for r in manager.all()}) == total, "no run may be lost or duplicated"
    for run in manager.all():
        assert run.phase == "SUMMARIZE"
        assert run.extra["step"] == int(run.run_id.split("-")[1])
        assert (run.status == "done") == (run.extra["step"] % 2 == 1)


def test_concurrent_updates_to_one_run_lose_no_key() -> None:
    manager = RunManager()
    manager.register("shared")

    def worker(index: int) -> None:
        for n in range(RUNS_PER_THREAD):
            manager.update("shared", **{f"k{index}_{n}": n})

    assert _run_threads(worker) == []
    assert len(manager.get("shared").extra) == THREADS * RUNS_PER_THREAD  # type: ignore[union-attr]


def test_reading_views_while_runs_are_being_updated_never_raises() -> None:
    """The server calls `view()` on a request thread while a run's thread adds progress keys. Iterating
    a dict that is growing raises `RuntimeError: dictionary changed size during iteration`."""
    manager = RunManager()
    run = manager.register("busy")
    stop = threading.Event()
    seen: list[int] = []
    keys = 3_000

    def writer() -> None:
        for n in range(keys):
            manager.update("busy", **{f"key{n}": n})
        stop.set()

    def reader() -> None:
        while not stop.is_set():
            seen.append(len(run.view()))

    # Switch threads as often as the interpreter allows, so a window the default 5 ms interval would
    # almost never expose is hit on every run.
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        errors = _run_threads(lambda i: writer() if i == 0 else reader(), count=3)
    finally:
        sys.setswitchinterval(interval)
    assert errors == []
    assert seen, "the readers must have actually run"
    assert len(run.view()) == 7 + keys


def test_concurrent_register_of_the_same_id_leaves_exactly_one_run() -> None:
    manager = RunManager()
    _run_threads(lambda i: manager.register("same", token=i))
    assert len(manager.all()) == 1
    assert manager.running_ids() == ["same"]
