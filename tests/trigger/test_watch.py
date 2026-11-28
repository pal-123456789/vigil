"""Watcher tests (MOD-04, the ``watch`` trigger).

The watcher is the component nobody is sitting in front of, so these tests are about the ways an
unattended loop goes wrong: reviewing the same head twice, ignoring a new push, dying on one bad
pull request, refusing to die when killed, and calling the pipeline for work it already decided to
skip. Every rule in the module's docstring has a test here, including the ones that assert
something *did not* happen.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from vigil.cancel import CancelToken
from vigil.errors import Cancelled
from vigil.trigger import Watcher, WatchEvent, WatchForge, WatchPolicy

# --------------------------------------------------------------------------- #
# stubs                                                                        #
# --------------------------------------------------------------------------- #


class StubForge:
    """A forge that serves whatever list of pull requests the test hands it.

    Deliberately a duck type and not the ``WatchForge`` instance: the module documents its forge
    contract structurally, and a test that needed a class hierarchy to satisfy it would be
    documenting the wrong contract.
    """

    def __init__(self, prs: list[Any] | None = None, *, error: Exception | None = None) -> None:
        self.prs: list[Any] = list(prs or [])
        self.error = error
        self.calls = 0

    async def list_pull_requests(self) -> list[Any]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.prs)


class StubPR:
    """A pull request as an *object* with attributes, rather than a mapping.

    Both shapes reach the watcher in practice (a forge client returns models, a raw API response is
    a dict), so both are exercised.
    """

    def __init__(
        self,
        repo: str,
        pr: int,
        head_sha: str,
        *,
        draft: bool = False,
        files: list[str] | None = None,
        title: str = "a change",
    ) -> None:
        self.repo = repo
        self.number = pr
        self.head_sha = head_sha
        self.draft = draft
        self.files = list(files or ["src/a.py"])
        self.title = title


class RecordingReview:
    """A stub for the injected ``review`` callable: records calls, optionally raises per key."""

    def __init__(self, *, fail: dict[str, Exception] | None = None, result: str = "ok") -> None:
        self.calls: list[Any] = []
        self.fail = dict(fail or {})
        self.result = result

    async def __call__(self, request: Any) -> str:
        self.calls.append(request)
        key = f"{request.repo}#{request.pr}"
        if key in self.fail:
            raise self.fail[key]
        return self.result

    def keys(self) -> list[str]:
        return [f"{r.repo}#{r.pr}" for r in self.calls]

    def heads(self) -> list[str]:
        return [r.head_sha for r in self.calls]


class RecordingSleep:
    """An injected sleep: records the delays instead of waiting them out."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


class RecordingEvents:
    """An ``on_event`` subscriber that keeps what it was handed."""

    def __init__(self, *, explode: bool = False) -> None:
        self.events: list[WatchEvent] = []
        self.explode = explode

    def __call__(self, event: WatchEvent) -> None:
        self.events.append(event)
        if self.explode:
            raise RuntimeError("subscriber is broken")


def pr_row(
    repo: str = "acme/api",
    pr: int = 1,
    sha: str = "a" * 40,
    *,
    draft: bool = False,
    changed_files: int = 3,
    title: str = "a change",
) -> dict[str, Any]:
    """A pull request in the simpler mapping shape, with a size hint."""
    return {
        "repo": repo,
        "number": pr,
        "head_sha": sha,
        "draft": draft,
        "changed_files": changed_files,
        "title": title,
    }


def kinds(events: list[WatchEvent]) -> list[str]:
    return [e.kind for e in events]


# --------------------------------------------------------------------------- #
# one review per (repo, pr, head_sha)                                          #
# --------------------------------------------------------------------------- #


async def test_a_pr_is_picked_once_and_not_again_while_its_head_is_unchanged() -> None:
    """The dedupe key includes the head sha; an unchanged head is the same review, not a new one."""
    forge = StubForge([pr_row(pr=7, sha="a" * 40)])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    first = await watcher.poll_once()
    second = await watcher.poll_once()

    assert review.keys() == ["acme/api#7"]
    assert kinds(first) == ["poll", "picked", "reviewed"]
    assert kinds(second) == ["poll", "skipped"]
    assert second[-1].detail == "already reviewed at this head"
    assert watcher.stats()["reviewed"] == 1
    assert watcher.seen() == {("acme/api", 7)}


async def test_a_new_push_is_reviewed_again() -> None:
    """A watcher that ignored a new head would be useless: the push is the whole event."""
    forge = StubForge([pr_row(pr=7, sha="a" * 40)])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    await watcher.poll_once()
    forge.prs = [pr_row(pr=7, sha="b" * 40)]
    events = await watcher.poll_once()

    assert review.keys() == ["acme/api#7", "acme/api#7"]
    assert review.heads() == ["a" * 40, "b" * 40]
    assert kinds(events) == ["poll", "picked", "reviewed"]
    assert watcher.stats()["reviewed"] == 2


async def test_the_head_sha_is_what_is_tracked_not_the_pull_request() -> None:
    """Two shas of one pull request leave two entries; ``seen()`` folds them to one pull request."""
    forge = StubForge([pr_row(pr=7, sha="a" * 40)])
    watcher = Watcher(forge=forge, review=RecordingReview(), sleep=RecordingSleep())
    await watcher.poll_once()
    forge.prs = [pr_row(pr=7, sha="b" * 40)]
    await watcher.poll_once()
    assert watcher.seen() == {("acme/api", 7)}
    assert watcher.stats()["seen"] == [["acme/api", 7]]


async def test_mark_stops_a_pull_request_being_reviewed_even_at_a_new_head() -> None:
    """``mark`` is the operator's escape hatch and carries no head sha, so it pins the pull
    request. Saying so loudly is better than discovering it at 3am."""
    forge = StubForge([pr_row(pr=7, sha="a" * 40)])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())
    watcher.mark("acme/api", 7)

    events = await watcher.poll_once()
    forge.prs = [pr_row(pr=7, sha="b" * 40)]
    events += await watcher.poll_once()

    assert review.calls == []
    assert kinds(events) == ["poll", "skipped", "poll", "skipped"]
    assert events[1].detail == "marked as handled by the caller"
    assert watcher.seen() == {("acme/api", 7)}


# --------------------------------------------------------------------------- #
# skips are decisions with reasons                                             #
# --------------------------------------------------------------------------- #


async def test_drafts_are_skipped_by_default_with_a_reason() -> None:
    forge = StubForge([pr_row(pr=1, draft=True), pr_row(pr=2)])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    events = await watcher.poll_once()

    skipped = [e for e in events if e.kind == "skipped"]
    assert [e.pr for e in skipped] == [1]
    assert skipped[0].detail == "draft"
    assert review.keys() == ["acme/api#2"]
    assert watcher.stats()["skipped"] == 1


async def test_only_drafts_reviews_drafts_and_skips_the_rest() -> None:
    """``only_drafts`` is the inverse filter, and it must skip for its own stated reason."""
    forge = StubForge([pr_row(pr=1, draft=True), pr_row(pr=2)])
    review = RecordingReview()
    policy = WatchPolicy(skip_drafts=False, only_drafts=True)
    watcher = Watcher(forge=forge, review=review, policy=policy, sleep=RecordingSleep())

    events = await watcher.poll_once()

    skipped = [e for e in events if e.kind == "skipped"]
    assert [e.pr for e in skipped] == [2]
    assert skipped[0].detail == "not a draft (only_drafts)"
    assert review.keys() == ["acme/api#1"]


async def test_an_oversized_diff_is_skipped_with_the_numbers_in_the_reason() -> None:
    forge = StubForge([pr_row(pr=1, changed_files=301), pr_row(pr=2, changed_files=300)])
    review = RecordingReview()
    policy = WatchPolicy(max_diff_files=300)
    watcher = Watcher(forge=forge, review=review, policy=policy, sleep=RecordingSleep())

    events = await watcher.poll_once()

    skipped = [e for e in events if e.kind == "skipped"]
    assert [e.pr for e in skipped] == [1]
    assert skipped[0].detail == "diff too large (301 files > 300)"
    assert review.keys() == ["acme/api#2"]


async def test_a_file_list_is_counted_when_the_forge_gives_no_number() -> None:
    """``files`` as a list and ``changed_files`` as a count are both understood."""
    forge = StubForge([StubPR("acme/api", 1, "a" * 40, files=[f"f{i}.py" for i in range(301)])])
    review = RecordingReview()
    watcher = Watcher(
        forge=forge, review=review, policy=WatchPolicy(max_diff_files=300), sleep=RecordingSleep()
    )

    events = await watcher.poll_once()

    assert [e.kind for e in events] == ["poll", "skipped"]
    assert events[-1].detail == "diff too large (301 files > 300)"
    assert review.calls == []


async def test_an_unknown_diff_size_is_not_read_as_a_small_diff() -> None:
    """An absent count must not silently drop a pull request: no count means no size skip."""
    forge = StubForge([{"repo": "acme/api", "number": 1, "head_sha": "a" * 40}])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    await watcher.poll_once()

    assert review.keys() == ["acme/api#1"]


async def test_a_policy_that_would_review_nothing_is_rejected() -> None:
    """``only_drafts`` with ``skip_drafts`` is a configuration that polls forever and does
    nothing; it fails at construction instead."""
    with pytest.raises(ValueError, match="cannot both be set"):
        WatchPolicy(only_drafts=True, skip_drafts=True)
    with pytest.raises(ValueError, match="max_open"):
        WatchPolicy(max_open=0)
    with pytest.raises(ValueError, match="interval_s"):
        WatchPolicy(interval_s=-0.1)


async def test_an_unreadable_pull_request_is_reported_and_the_rest_still_run() -> None:
    """One malformed entry in a list must not lose the others."""
    forge = StubForge(
        [
            {"repo": "acme/api", "number": 1},  # no head sha: nothing to dedupe on
            {"number": 2, "head_sha": "c" * 40},  # no repo
            pr_row(pr=3),
        ]
    )
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert [e.kind for e in events] == ["poll", "failed", "failed", "picked", "reviewed"]
    assert review.keys() == ["acme/api#3"]
    assert watcher.stats()["failed"] == 2
    assert [e["error"] for e in watcher.stats()["errors"]] == ["UnreadableItem", "UnreadableItem"]  # type: ignore[index]


# --------------------------------------------------------------------------- #
# the nested GitHub-shaped payload                                             #
# --------------------------------------------------------------------------- #


async def test_a_github_shaped_payload_is_understood() -> None:
    """A live forge returns the host's own shape: ``repository.full_name``, ``number``,
    ``head.sha``. Reading it is the difference between the module working live and only in
    tests."""
    forge = StubForge(
        [
            {
                "number": 42,
                "repository": {"full_name": "acme/api"},
                "head": {"sha": "d" * 40, "ref": "feature/x"},
                "draft": False,
                "changed_files": 2,
            }
        ]
    )
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    await watcher.poll_once()

    assert review.keys() == ["acme/api#42"]
    assert review.heads() == ["d" * 40]


async def test_a_title_only_draft_convention_is_a_documented_fallback() -> None:
    forge = StubForge([{"repo": "acme/api", "number": 1, "head_sha": "a" * 40, "title": "[WIP] nope"}])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert [e.kind for e in events] == ["poll", "skipped"]
    assert review.calls == []


# --------------------------------------------------------------------------- #
# one failure does not stop the watcher                                        #
# --------------------------------------------------------------------------- #


async def test_one_raising_review_does_not_stop_the_next_pull_request() -> None:
    """The failure is an event with the error type and message, not an exception and not a
    silently short poll."""
    forge = StubForge([pr_row(pr=1), pr_row(pr=2), pr_row(pr=3)])
    review = RecordingReview(fail={"acme/api#2": ValueError("diff is not parseable")})
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert [e.kind for e in events] == [
        "poll",
        "picked",
        "reviewed",
        "picked",
        "failed",
        "picked",
        "reviewed",
    ]
    failed = events[4]
    assert failed.repo == "acme/api" and failed.pr == 2
    assert failed.detail == "ValueError: diff is not parseable"
    assert review.keys() == ["acme/api#1", "acme/api#2", "acme/api#3"]
    stats = watcher.stats()
    assert stats["failed"] == 1 and stats["reviewed"] == 2


async def test_a_failed_review_is_not_retried_every_interval() -> None:
    """A permanent failure must not become an unbounded retry loop against a broken dependency;
    it stays visible in the event and in ``stats()['errors']`` instead."""
    forge = StubForge([pr_row(pr=1)])
    review = RecordingReview(fail={"acme/api#1": RuntimeError("forge said 503")})
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    first = await watcher.poll_once()
    second = await watcher.poll_once()

    assert kinds(first) == ["poll", "picked", "failed"]
    assert kinds(second) == ["poll", "skipped"]
    assert len(review.calls) == 1
    assert watcher.stats()["errors"] == [
        {"repo": "acme/api", "pr": 1, "error": "RuntimeError", "message": "forge said 503"}
    ]


async def test_a_failing_forge_listing_does_not_kill_the_watcher() -> None:
    forge = StubForge(error=RuntimeError("rate limited"))
    watcher = Watcher(forge=forge, review=RecordingReview(), sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert kinds(events) == ["failed", "poll"]
    assert "RuntimeError: rate limited" in events[0].detail
    assert watcher.stats()["polls"] == 1


async def test_a_broken_event_subscriber_does_not_stop_the_watch() -> None:
    forge = StubForge([pr_row(pr=1)])
    review = RecordingReview()
    watcher = Watcher(
        forge=forge, review=review, on_event=RecordingEvents(explode=True), sleep=RecordingSleep()
    )

    events = await watcher.poll_once()

    assert kinds(events) == ["poll", "picked", "reviewed"]
    assert review.keys() == ["acme/api#1"]


# --------------------------------------------------------------------------- #
# cancellation                                                                 #
# --------------------------------------------------------------------------- #


async def test_a_fired_token_stops_the_run_before_the_first_poll() -> None:
    token = CancelToken(name="watch")
    token.fire("operator stop", "cli")
    forge = StubForge([pr_row(pr=1)])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, cancel=token, sleep=RecordingSleep())

    events = await watcher.run()

    assert kinds(events) == ["halted"]
    assert "operator stop" in events[0].detail
    assert forge.calls == 0
    assert review.calls == []


async def test_a_fire_between_polls_stops_before_the_next_poll() -> None:
    """Cancelled is checked before each poll, so a fire during a review is not overtaken by a new
    poll.

    The token is created *after an await* on purpose: a :class:`CancelToken` binds to the loop
    that is running when it is constructed, and a token built outside one delivers its fire inline
    and parks ``wait()`` on a different loop -- so a kill would be invisible to the watcher. That
    is a property of the token rather than of the watcher, but a test that got it wrong would
    "prove" cancellation works while testing nothing.
    """
    await asyncio.sleep(0)  # there is a running loop from here on, so the token can bind to it
    token = CancelToken(name="watch")
    forge = StubForge([pr_row(pr=1)])

    class CancelAfterOne(RecordingReview):
        async def __call__(self, request: Any) -> str:
            result = await super().__call__(request)
            token.fire("operator stop", "cli")
            return result

    watcher = Watcher(
        forge=forge,
        review=CancelAfterOne(),
        cancel=token,
        policy=WatchPolicy(max_runs=0),
        sleep=RecordingSleep(),
    )

    events = await watcher.run()

    assert forge.calls == 1
    assert kinds(events) == ["poll", "picked", "reviewed", "halted"]
    assert "operator stop" in events[-1].detail


async def test_a_cancel_raised_by_the_review_halts_instead_of_propagating() -> None:
    """A pipeline that reports a kill as ``Cancelled`` must not take the watcher down with an
    exception; the caller gets a return value it can pick an exit code from."""
    token = CancelToken(name="watch")
    forge = StubForge([pr_row(pr=1)])

    class CancelsItself(RecordingReview):
        async def __call__(self, request: Any) -> str:
            token.fire("budget", "auto_budget")
            raise Cancelled("budget", "auto_budget")

    watcher = Watcher(forge=forge, review=CancelsItself(), cancel=token, sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert kinds(events) == ["poll", "picked", "halted"]
    assert watcher.stats()["failed"] == 0


async def test_a_kill_during_the_wait_takes_effect_immediately() -> None:
    """The interval must not be waited out. This runs against the real clock: a kill 50 ms into a
    30 s wait has to land in well under the interval, which is the property the project cares
    about."""
    await asyncio.sleep(0)  # bind the token to the running loop; see the note above
    token = CancelToken(name="watch")
    forge = StubForge([])
    watcher = Watcher(
        forge=forge, review=RecordingReview(), cancel=token, policy=WatchPolicy(interval_s=30.0)
    )

    async def kill_soon() -> None:
        await asyncio.sleep(0.05)
        token.fire("operator stop", "cli")

    started = time.monotonic()
    killer = asyncio.create_task(kill_soon())
    events = await asyncio.wait_for(watcher.run(), timeout=5.0)
    elapsed = time.monotonic() - started
    await killer

    assert kinds(events) == ["poll", "halted"]
    assert elapsed < 5.0, "the kill waited out the interval"
    assert "operator stop" in events[-1].detail
    # Exactly one halted event: a stop noticed inside ``poll_once`` and again by the loop must not
    # be reported twice, which would make "how many times did it stop" unanswerable.
    assert watcher.stats()["halted"] == 1


class SlowSleep:
    """A sleep long enough to be interrupted, short enough not to slow the suite."""

    def __init__(self, delay: float = 30.0) -> None:
        self.delay = delay
        self.calls = 0

    async def __call__(self, delay: float) -> None:
        self.calls += 1
        await asyncio.sleep(self.delay)


async def test_a_kill_during_the_wait_is_immediate_even_with_an_injected_sleep() -> None:
    """The injected sleeper still has to be interruptible: a watcher is only as stoppable as the
    sleep it is willing to abandon. Note that ``sleep_cancellable`` races the token against the
    sleep, so this passes *because* the wait is abandoned, not because the sleeper returned."""
    await asyncio.sleep(0)  # bind the token to the running loop; see the note above
    token = CancelToken(name="watch")
    sleeper = SlowSleep(30.0)
    watcher = Watcher(forge=StubForge([]), review=RecordingReview(), cancel=token, sleep=sleeper)

    async def kill_soon() -> None:
        await asyncio.sleep(0.02)
        token.fire("operator stop", "cli")

    started = time.monotonic()
    killer = asyncio.create_task(kill_soon())
    events = await asyncio.wait_for(watcher.run(), timeout=5.0)
    elapsed = time.monotonic() - started
    await killer

    assert kinds(events) == ["poll", "halted"]
    assert elapsed < 5.0
    assert sleeper.calls == 1  # the sleep was entered once and never completed


# --------------------------------------------------------------------------- #
# the STOP file                                                                #
# --------------------------------------------------------------------------- #


async def test_a_stop_file_halts_the_watcher_before_any_poll(tmp_path: Path) -> None:
    """``<home>/STOP`` is the latch with no protocol: its existence is the signal, and its
    contents are never parsed."""
    (tmp_path / "STOP").write_text("whatever this says does not matter", encoding="utf-8")
    forge = StubForge([pr_row(pr=1)])
    review = RecordingReview()
    watcher = Watcher(forge=forge, review=review, home=tmp_path, sleep=RecordingSleep())

    events = await watcher.run()

    assert kinds(events) == ["halted"]
    assert "STOP" in events[-1].detail
    assert forge.calls == 0
    assert review.calls == []


async def test_an_empty_stop_file_is_still_a_stop(tmp_path: Path) -> None:
    (tmp_path / "STOP").touch()
    watcher = Watcher(forge=StubForge([]), review=RecordingReview(), home=tmp_path, sleep=RecordingSleep())
    events = await watcher.run()
    assert kinds(events) == ["halted"]


async def test_a_stop_file_created_mid_watch_halts_at_the_next_check(tmp_path: Path) -> None:
    """The latch is polled, not watched: creating it while the loop runs stops it at the next
    check rather than never."""
    forge = StubForge([pr_row(pr=1)])

    class StopsAfterOnePoll(RecordingReview):
        async def __call__(self, request: Any) -> str:
            (tmp_path / "STOP").write_text("be right back", encoding="utf-8")
            return await super().__call__(request)

    watcher = Watcher(forge=forge, review=StopsAfterOnePoll(), home=tmp_path, sleep=RecordingSleep())

    events = await watcher.run()

    assert kinds(events) == ["poll", "picked", "reviewed", "halted"]
    assert "STOP" in events[-1].detail


async def test_the_default_home_is_the_projects_vigil_home() -> None:
    """Defaulting somewhere else would mean ``vigil kill`` and a watcher disagreeing about where
    the latch is."""
    watcher = Watcher(forge=StubForge([]), review=RecordingReview(), sleep=RecordingSleep())
    assert watcher.home == Path.home() / ".vigil"


# --------------------------------------------------------------------------- #
# limits are clean stops, not exceptions                                       #
# --------------------------------------------------------------------------- #


async def test_max_runs_stops_cleanly_with_a_halted_event() -> None:
    forge = StubForge([pr_row(pr=1), pr_row(pr=2)])
    review = RecordingReview()
    policy = WatchPolicy(max_runs=1, interval_s=0.0)
    watcher = Watcher(forge=forge, review=review, policy=policy, sleep=RecordingSleep())

    events = await watcher.run()

    assert [e.kind for e in events] == ["poll", "picked", "reviewed", "halted"]
    assert "max_runs" in events[-1].detail
    assert review.keys() == ["acme/api#1"]
    assert forge.calls == 1


async def test_a_skipped_pull_request_does_not_consume_the_run_quota() -> None:
    """A skip cost nothing, so it must not spend a run; otherwise one draft would exhaust a
    ``--max-runs 1`` process."""
    forge = StubForge([pr_row(pr=1, draft=True), pr_row(pr=2)])
    review = RecordingReview()
    policy = WatchPolicy(max_runs=1, interval_s=0.0)
    watcher = Watcher(forge=forge, review=review, policy=policy, sleep=RecordingSleep())

    events = await watcher.run()

    assert [e.kind for e in events] == ["poll", "skipped", "picked", "reviewed", "halted"]
    assert review.keys() == ["acme/api#2"]


def _clock(values: list[float]) -> Any:
    """A monotonic clock that walks a fixed list and then sticks on its last value.

    Sticking matters: a clock that kept advancing would make ``_limit_reason()`` report that the
    wall budget had been reached on every later check, so a test written to observe one stop would
    observe a stop before the work it meant to watch.
    """
    state = {"i": 0}

    def now() -> float:
        index = min(state["i"], len(values) - 1)
        state["i"] += 1
        return values[index]

    return now


async def test_max_wall_s_stops_cleanly() -> None:
    """Wall-clock exhaustion is a return value, not a timeout exception."""
    forge = StubForge([pr_row(pr=1)])
    review = RecordingReview()
    policy = WatchPolicy(max_wall_s=10.0, interval_s=1.0)
    watcher = Watcher(
        forge=forge,
        review=review,
        policy=policy,
        sleep=RecordingSleep(),
        now=_clock([0.0, 0.5, 11.0]),
    )

    events = await watcher.run()

    assert kinds(events) == ["poll", "picked", "reviewed", "halted"]
    assert "max_wall_s" in events[-1].detail
    assert review.keys() == ["acme/api#1"]


async def test_the_wait_is_capped_by_the_remaining_wall_budget() -> None:
    """``max_wall_s`` may overshoot by one poll's cost, never by a whole interval."""
    forge = StubForge([])
    sleeper = RecordingSleep()
    policy = WatchPolicy(max_wall_s=10.0, interval_s=30.0)
    watcher = Watcher(
        forge=forge,
        review=RecordingReview(),
        policy=policy,
        sleep=sleeper,
        now=_clock([0.0, 0.0, 9.0, 10.0]),
    )

    events = await watcher.run()

    # 9 s of a 10 s budget had been spent, so the 30 s interval had to become 1 s -- and the wait
    # was the last thing the watcher did, rather than a full interval spent past the deadline.
    assert sleeper.delays == [1.0]
    assert kinds(events) == ["poll", "halted"]
    assert "max_wall_s" in events[-1].detail


# --------------------------------------------------------------------------- #
# an empty poll must not spin                                                  #
# --------------------------------------------------------------------------- #


async def test_an_empty_poll_emits_a_poll_event_and_sleeps() -> None:
    """No pull requests is not silence and not a spin: one event, one wait."""
    forge = StubForge([])
    sleeper = RecordingSleep()
    watcher = Watcher(
        forge=forge, review=RecordingReview(), policy=WatchPolicy(interval_s=30.0), sleep=sleeper
    )

    events = await watcher.poll_once()

    assert kinds(events) == ["poll"]
    assert events[0].detail == "0 pull requests"
    assert sleeper.delays == [30.0]


async def test_a_poll_with_a_skip_says_so_in_the_poll_detail() -> None:
    forge = StubForge([pr_row(pr=1, draft=True)])
    watcher = Watcher(forge=forge, review=RecordingReview(), sleep=RecordingSleep())
    events = await watcher.poll_once()
    assert events[0].detail == "1 pull requests; not reviewed: acme/api#1 (draft)"


async def test_skipping_many_pull_requests_does_not_build_an_unbounded_detail() -> None:
    forge = StubForge([pr_row(pr=n, draft=True) for n in range(1, 13)])
    watcher = Watcher(forge=forge, review=RecordingReview(), sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert len(events) == 13  # one poll, twelve skips
    assert "+7 more" in events[0].detail
    assert len(events[0].detail) <= 300


# --------------------------------------------------------------------------- #
# events and stats                                                             #
# --------------------------------------------------------------------------- #


async def test_an_event_is_json_serialisable() -> None:
    event = WatchEvent("skipped", "acme/api", 3, "draft")
    assert event.as_dict() == {"kind": "skipped", "repo": "acme/api", "pr": 3, "detail": "draft"}
    assert json.loads(json.dumps(event.as_dict()))["pr"] == 3


async def test_stats_is_json_safe_and_counts_every_kind() -> None:
    """A status endpoint or a log line must be able to take this directly."""
    forge = StubForge([pr_row(pr=1), pr_row(pr=2, draft=True)])
    review = RecordingReview(fail={"acme/api#1": ValueError("nope")})
    watcher = Watcher(forge=forge, review=review, sleep=RecordingSleep())

    await watcher.poll_once()
    stats = watcher.stats()

    assert stats["polls"] == 1
    assert stats["picked"] == 1
    assert stats["reviewed"] == 0
    assert stats["skipped"] == 1
    assert stats["failed"] == 1
    assert stats["halted"] == 0
    assert json.loads(json.dumps(stats)) == stats


async def test_the_subscriber_sees_every_event_the_caller_gets() -> None:
    subscriber = RecordingEvents()
    forge = StubForge([pr_row(pr=1)])
    watcher = Watcher(forge=forge, review=RecordingReview(), on_event=subscriber, sleep=RecordingSleep())

    events = await watcher.poll_once()

    assert subscriber.events == events


async def test_run_returns_the_halted_event_even_when_nothing_was_reviewed() -> None:
    """An empty watch still ends with a reason. Note the explicit ``max_wall_s``: ``max_runs``
    cannot stop a watcher that has reviewed nothing, so a test that used only ``max_runs`` and a
    zero interval would spin instead of failing."""
    watcher = Watcher(
        forge=StubForge([]),
        review=RecordingReview(),
        policy=WatchPolicy(max_runs=1, max_wall_s=10.0, interval_s=30.0),
        sleep=RecordingSleep(),
        now=_clock([0.0, 5.0, 5.0, 12.0]),
    )

    events = await watcher.run()

    assert kinds(events) == ["poll", "halted"]
    assert "max_wall_s" in events[-1].detail


# --------------------------------------------------------------------------- #
# the interface the module documents                                           #
# --------------------------------------------------------------------------- #


def test_the_module_publishes_the_interface_it_promises() -> None:
    from dataclasses import FrozenInstanceError

    from vigil.trigger import watch

    assert watch.__all__ == ["WatchEvent", "WatchForge", "WatchPolicy", "Watcher"]
    # A frozen policy is the point: a live watcher may not re-read its own limits mid-flight.
    with pytest.raises(FrozenInstanceError):
        WatchPolicy().max_runs = 3  # type: ignore[misc]


def test_watchforge_is_a_runtime_checkable_protocol() -> None:
    """The contract is structural, so an object with the method satisfies it without importing
    anything from this module."""
    assert isinstance(StubForge([]), WatchForge)
    assert not isinstance(object(), WatchForge)


async def test_the_forge_contract_is_one_read_only_call_per_poll() -> None:
    """A watcher must not be able to write: the protocol it is written against has no write
    method, and this asserts the loop makes exactly one forge call per poll."""
    forge = StubForge([pr_row(pr=1), pr_row(pr=2)])
    watcher = Watcher(forge=forge, review=RecordingReview(), sleep=RecordingSleep())

    await watcher.poll_once()
    await watcher.poll_once()

    assert forge.calls == 2
