"""The hero trigger: an unattended polling watcher (MOD-04, trigger kind ``watch``).

A human runs ``vigil run``. This module is what replaces the human. A long-lived process asks a
forge which pull requests need review, and runs the existing pipeline on each new one. Its whole
value is that it is safe to leave running, so the engineering here is mostly about what the loop
*refuses* to do:

* It never reviews the same ``(repo, pr, head_sha)`` twice, and it *always* reviews a head it has
  not seen. Re-reviewing a new push is the point of a watcher; a dedupe keyed on the pull request
  alone would silently ignore every force-push and every follow-up commit.
* It never calls the review callable for a pull request it skipped. A skip is a decision, and the
  decision is made here, before the pipeline owns any resources.
* It never lets one failed review end the watch. An unattended process that dies on the first
  403, rate limit or malformed diff is worse than useless: it is a process everybody believes is
  running.
* It stops when told to, immediately. Cancellation is checked before every poll, before every
  review, and *during* the inter-poll wait, so a kill does not wait out the interval. The expensive
  mistake here is not a slow loop; it is a loop that will not die.

Two things are injected rather than imported, and both are on purpose:

* ``review`` -- a ``Callable[[Any], Awaitable[Any]]``. This module does not import
  :mod:`vigil.orchestrator` or :mod:`vigil.runs`, which keeps it at layer L5 with no import cycle
  and lets the whole watcher be exercised by a stub in milliseconds.
* ``sleep`` -- so a test can drive the loop without real time passing.

The forge is described structurally by :class:`WatchForge`. ``forge/fake.py`` does not implement it
-- :class:`~vigil.forge.fake.FixtureForge` serves *one* fixture, because it exists to make a single
run reproducible, and a watcher needs to enumerate -- so a watcher needs a forge that can list. The
CLI wiring decides which concrete forge that is; this module only states the contract it needs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from vigil.cancel import CancelToken
from vigil.errors import Cancelled
from vigil.monitor.channels import stop_path
from vigil.util.aio import sleep_cancellable

__all__ = ["WatchEvent", "WatchForge", "WatchPolicy", "Watcher"]

_log = logging.getLogger("vigil.trigger.watch")

#: How long an event's ``detail`` may be. The detail can quote a forge response or an exception
#: message, and an event is display text that may be printed once per poll; it is clipped rather
#: than trusted to be short.
_MAX_DETAIL = 300

#: Above this many skip notes per poll, the ``poll`` detail summarises rather than lists. A watcher
#: pointed at a busy repository would otherwise build an unbounded string on every tick.
_MAX_SKIP_DETAIL = 5


@runtime_checkable
class WatchForge(Protocol):
    """The read-only slice of a forge that a watcher needs.

    Deliberately one method wide. A watcher must be cheap to point at a fake, a real client or a
    test double, and it must be obvious that it cannot write: there is no method here that posts,
    labels, merges or approves, so a watcher built on this protocol *cannot* mutate a repository
    even if it wanted to.

    The signature is a note, not something Python enforces. In practice:

    * ``forge.list_pull_requests()`` -> the open pull requests. The zero-argument form is what this
      module calls. A forge that needs a repo or a page limit should bind those itself (a
      ``functools.partial``, or a configured client) so the watcher does not have to guess which
      arguments a given host accepts.
    * Each item may be a mapping or an object, and must expose a repository, a number, a head sha
      and (optionally) a diff-size hint. Both ``repo``/``number``/``head_sha``/``files`` and the
      common alternatives (``repository.full_name``, ``pr``, ``head.sha``, ``changed_files``) are
      understood -- see :func:`_parse_candidate`. An item the watcher cannot read is reported as a
      ``failed`` event, never guessed at.
    """

    def list_pull_requests(self) -> list[Any]:
        """Every open pull request the watcher may consider, in any order."""
        ...


@dataclass(frozen=True)
class WatchPolicy:
    """What the watcher is allowed to do. Frozen: a live process may never re-read its own policy.

    Every limit has a documented default, because the interesting question for a watcher is not
    "what can it do" but "what does it do if nobody configures it".

    ``max_open`` exists as a policy knob but this implementation runs reviews strictly
    sequentially -- one at a time, which is the right shape for a process on a low memory budget.
    The knob is honoured by rejecting a nonsensical value rather than pretending to support
    concurrency it does not have.
    """

    #: Seconds between polls. Also the granularity of the stop-file latency.
    interval_s: float = 30.0
    #: How many pull requests may be *reviewed* in one process lifetime. 0 = unlimited. A skipped
    #: pull request does not consume the quota: it cost nothing.
    max_runs: int = 0
    #: Wall-clock budget in seconds. 0 = unlimited. Reaching it is a clean stop, not an error.
    max_wall_s: float = 0.0
    #: Review only drafts.
    only_drafts: bool = False
    #: Skip drafts. On by default: a draft is its author saying "not yet", and a review on one is
    #: noise that trains people to ignore the bot.
    skip_drafts: bool = True
    #: Skip a pull request whose diff has more files than this. 0 = no limit. A diff this large
    #: cannot be reviewed meaningfully inside a time budget, and analysing it is the expensive part.
    max_diff_files: int = 300
    #: Concurrent reviews. This project runs one at a time; see the class docstring.
    max_open: int = 1

    def __post_init__(self) -> None:
        if self.interval_s < 0:
            raise ValueError("interval_s must not be negative")
        if self.max_runs < 0:
            raise ValueError("max_runs must not be negative")
        if self.max_wall_s < 0:
            raise ValueError("max_wall_s must not be negative")
        if self.max_diff_files < 0:
            raise ValueError("max_diff_files must not be negative")
        if self.max_open < 1:
            raise ValueError("max_open must be at least 1")
        if self.only_drafts and self.skip_drafts:
            # Only one of these is the default, so setting both is easy to do and invisible to
            # debug: the watcher would poll forever and review nothing, reporting only skips.
            raise ValueError("only_drafts and skip_drafts cannot both be set")


@dataclass
class WatchEvent:
    """One thing the watcher did, or refused to do.

    Emitted as it happens and also returned from :meth:`Watcher.poll_once` and
    :meth:`Watcher.run`, so a caller may stream it, assert on it, or ignore it. The ``detail``
    field is the honest part: a ``skipped`` event says *why*, because a watcher that quietly
    ignores things is worse than one that says why.
    """

    #: ``poll`` | ``picked`` | ``skipped`` | ``reviewed`` | ``failed`` | ``halted``.
    kind: str
    repo: str = ""
    pr: int = 0
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        """A dict a JSON writer may be handed. ``asdict`` on a flat, primitive-record dataclass."""
        return asdict(self)


@dataclass(frozen=True)
class _ReviewRequest:
    """What the injected ``review`` callable receives.

    A small object rather than a bare dict, with named fields. The point of the pinned
    ``head_sha`` is that the orchestration layer can build
    ``Trigger(kind="watch", ..., head_sha=...)`` from it and refuse to review a head that moved
    after the poll -- the same guarantee a webhook gets for free. ``snapshot`` is whatever the
    forge returned, untouched, for a caller that wants the whole payload.
    """

    repo: str
    pr: int
    head_sha: str
    snapshot: Any


def _clip(text: object, limit: int = _MAX_DETAIL) -> str:
    """Display text for an event: printable, one line, bounded."""
    collapsed = " ".join(str(text).split())
    return collapsed[:limit]


def _get(source: object, *names: str) -> Any:
    """First present field among *names* on a mapping or an object, else ``None``.

    A watcher talks to a forge whose payload shape this module does not own -- a GitHub response, a
    local fake, a test dict. Duck-typing here keeps the module independent of all of those, which
    is the whole reason it can be tested without any of them.
    """
    for name in names:
        if isinstance(source, Mapping):
            if name in source and source[name] is not None:
                return source[name]
        else:
            value = getattr(source, name, None)
            if value is not None:
                return value
    return None


def _dig(source: object, *path: str) -> Any:
    """Follow a dotted path through nested mappings/objects; ``None`` if any step is absent."""
    current = source
    for step in path:
        if current is None:
            return None
        current = _get(current, step)
    return current


def _file_count(item: object) -> int | None:
    """Files in the diff, or ``None`` when the forge did not say.

    ``None`` is not zero: an absent count must not be read as "a tiny diff". The watcher then does
    not skip on size, because skipping on a missing field would silently drop pull requests, and
    that is the failure mode this module exists to avoid.
    """
    files = _get(item, "files", "changed_files_list")
    if isinstance(files, (list, tuple)):
        return len(files)
    count = _get(item, "changed_files", "file_count")
    if isinstance(count, bool) or not isinstance(count, int):
        return None
    return count


def _is_draft(item: object) -> bool:
    """The draft flag, or a title convention when the host has no flag.

    ``DRAFT:``/``[WIP]`` in the title is a fallback only: it is a convention, not a promise. That is
    a documented weakness rather than a hidden one -- a forge that reports ``draft`` correctly
    never reaches the fallback.
    """
    draft = _get(item, "draft", "is_draft")
    if isinstance(draft, bool):
        return draft
    title = _get(item, "title")
    if not isinstance(title, str):
        return False
    upper = title.strip().upper()
    return upper.startswith("DRAFT:") or upper.startswith("[WIP]") or upper.startswith("WIP:")


def _parse_candidate(item: object) -> tuple[str, int, str] | None:
    """``(repo, pr, head_sha)`` for one forge item, or ``None`` when it cannot be read.

    Returning ``None`` rather than raising is deliberate: one malformed entry in a list of fifty
    must not lose the other forty-nine. The caller reports the bad entry as a ``failed`` event.
    """
    repo = _get(item, "repo", "repository")
    if not isinstance(repo, str):
        repo = _dig(item, "repository", "full_name") or _dig(item, "base", "repo", "full_name")
    number = _get(item, "number", "pr", "pr_number")
    head_sha = _get(item, "head_sha", "headSha")
    if head_sha is None:
        head_sha = _dig(item, "head", "sha")
    if not isinstance(repo, str) or not repo:
        return None
    if isinstance(number, bool) or not isinstance(number, int):
        return None
    if not isinstance(head_sha, str) or not head_sha:
        # No head sha means no way to tell a new push from one already reviewed. Reviewing anyway
        # would either double-review or never re-review, and both are worse than saying so.
        return None
    return repo, number, head_sha


class _Sleeper:
    """Adapts any ``Callable[[float], Awaitable[None]]`` to :class:`~vigil.util.aio.Sleeper`.

    ``sleep_cancellable`` takes a ``Sleeper``; the watcher takes a plain callable because that is
    what a test wants to inject. This is a few lines of glue instead of a second cancellation path.
    """

    __slots__ = ("_sleep",)

    def __init__(self, sleep: Callable[[float], Awaitable[None]]) -> None:
        self._sleep = sleep

    async def sleep(self, delay_s: float) -> None:
        await self._sleep(delay_s)


class Watcher:
    """Polls a forge for reviewable pull requests and runs the injected review on each new head.

    Not thread-safe, and it does not need to be: it is a single async loop, and the only external
    mutation it can see is a :class:`~vigil.cancel.CancelToken`, which is thread-safe by design.

    The loop owns exactly one forge call per poll and one review per new head. Anything more than
    that would make the process harder to reason about than the work it is automating.
    """

    def __init__(
        self,
        *,
        forge: Any,
        review: Callable[[Any], Awaitable[Any]],
        policy: WatchPolicy | None = None,
        cancel: CancelToken | None = None,
        on_event: Callable[[WatchEvent], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        home: Path | str | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.forge = forge
        self.review = review
        self.policy = policy if policy is not None else WatchPolicy()
        self.cancel = cancel
        self._on_event = on_event
        self._sleep = sleep if sleep is not None else asyncio.sleep
        #: Where ``STOP`` lives. Defaults the same way the CLI does, so ``vigil kill --all`` and an
        #: unattended watcher agree on one path without being told.
        self.home = Path(home) if home is not None else Path.home() / ".vigil"
        self._now = now if now is not None else time.monotonic

        #: Head shas already reviewed: ``(repo, pr, head_sha)``. The head sha is the whole point --
        #: a new push must be reviewed even though the pull request itself is not new.
        self._seen: set[tuple[str, int, str]] = set()
        #: Pull requests pinned by :meth:`mark`, where no head sha is known. Every head of such a
        #: pull request counts as handled. Permanent, and documented as such.
        self._handled_prs: set[tuple[str, int]] = set()

        self._polls = 0
        self._picked = 0
        self._reviewed = 0
        self._skipped = 0
        self._failed = 0
        self._halted = 0
        self._errors: list[dict[str, object]] = []
        self._started_mono: float | None = None
        #: Set by any path that stops the loop, so :meth:`run` knows not to keep waiting.
        self._stopped = False
        #: Why it stopped, and whether the caller has been told. Both exist so that the ``halted``
        #: event is emitted exactly once no matter which check noticed the stop first.
        self._halt_reason: str | None = None
        self._halt_sent = False

    # ------------------------------------------------------------------ state

    def seen(self) -> set[tuple[str, int]]:
        """The pull requests already handled, as ``(repo, pr)``.

        Heads are tracked internally; they are folded away here because this is the operator-facing
        view ("which pull requests has it touched"), and a caller diffing this set across polls
        would otherwise see a new entry for every push.
        """
        return {(repo, pr) for repo, pr, _sha in self._seen} | set(self._handled_prs)

    def mark(self, repo: str, pr: int) -> None:
        """Treat ``(repo, pr)`` as handled, whatever its head sha is.

        The escape hatch for a caller that already knows a pull request is being dealt with
        elsewhere -- another operator, a manual run, an external bot. Unlike a completed review,
        this is *permanent for the process*: it carries no head sha, so there is nothing to
        un-mark it with, and a later push will not resurrect the pull request. Saying that here is
        better than a silent surprise at 3am.
        """
        self._handled_prs.add((repo, pr))

    def stats(self) -> dict[str, object]:
        """Counters and the recent errors, JSON-safe by construction.

        JSON-safe means: no dataclass, no exception object, no ``Path``, no set. Everything here is
        a ``str``, ``int``, ``float``, ``bool`` or a list/dict of those, so a caller may hand the
        result straight to ``json.dumps`` for a status endpoint or a log line.
        """
        return {
            "polls": self._polls,
            "picked": self._picked,
            "reviewed": self._reviewed,
            "skipped": self._skipped,
            "failed": self._failed,
            "halted": self._halted,
            "seen": sorted([repo, pr] for repo, pr in self.seen()),
            "errors": list(self._errors),
        }

    # ------------------------------------------------------------------ one pass

    async def poll_once(self) -> list[WatchEvent]:
        """Exactly one pass over the forge, including the inter-poll wait. Returns everything.

        One pass means one forge call. It returns rather than looping, so a caller may drive a
        single tick from a scheduler of its own; it sleeps at the end because that is what makes it
        a faithful unit of the loop, and because a caller that forgets to sleep it would otherwise
        get a spin loop.

        :class:`~vigil.errors.Cancelled` is converted into a ``halted`` event rather than
        propagating: the CLI needs return values it can choose an exit code from, not an exception
        it has to pattern-match. A hard ``asyncio.CancelledError`` still propagates, because that
        belongs to whoever cancelled the task.
        """
        events: list[WatchEvent] = []

        stop = self._stop_reason()
        if stop is not None:
            self._note_halt(stop)
            return self._take_halt(events)

        self._polls += 1

        try:
            items = list(await self.forge.list_pull_requests())
        except Cancelled as exc:
            self._note_halt(f"cancelled: {exc.reason} ({exc.channel})")
            return self._take_halt(events)
        except Exception as exc:  # noqa: BLE001 - one bad poll must not end the watch
            self._failed += 1
            error_type = type(exc).__name__
            self._record_error("", 0, error_type, str(exc))
            detail = f"list_pull_requests: {error_type}: {_clip(exc)}"
            events.append(self._emit(WatchEvent("failed", detail=detail)))
            events.append(
                self._emit(WatchEvent("poll", detail="listing failed; no pull requests considered"))
            )
            await self._nap()
            return self._take_halt(events)

        poll_event = WatchEvent("poll", detail=f"{len(items)} pull requests")
        events.append(self._emit(poll_event))

        skip_notes: list[str] = []
        for item in items:
            stop = self._stop_reason()
            if stop is not None:
                self._note_halt(stop)
                return self._take_halt(events)
            candidate = _parse_candidate(item)
            if candidate is None:
                self._failed += 1
                detail = "unreadable pull request: no repo/number/head_sha"
                self._record_error("", 0, "UnreadableItem", detail)
                events.append(self._emit(WatchEvent("failed", detail=detail)))
                continue
            repo, pr, head_sha = candidate
            events.extend(await self._consider(repo, pr, head_sha, item, skip_notes))
            if self._stopped:
                return self._take_halt(events)

        if skip_notes:
            listed = "; ".join(skip_notes[:_MAX_SKIP_DETAIL])
            if len(skip_notes) > _MAX_SKIP_DETAIL:
                listed += f"; +{len(skip_notes) - _MAX_SKIP_DETAIL} more"
            poll_event.detail = _clip(f"{len(items)} pull requests; not reviewed: {listed}")

        await self._nap()
        return self._take_halt(events)

    async def _consider(
        self,
        repo: str,
        pr: int,
        head_sha: str,
        item: object,
        skip_notes: list[str],
    ) -> list[WatchEvent]:
        """Decide one pull request: skip it, or review it. Returns its events.

        The order of the checks is the order of the costs: cheap refusals first (already seen, over
        quota), then the policy refusals, and only then the review.
        """
        events: list[WatchEvent] = []

        reason = self._refusal(repo, pr, head_sha, item)
        if reason is not None:
            self._skipped += 1
            if reason.startswith("max_runs"):
                # The quota is exhausted, not this pull request refused. Stop rather than skip
                # forty more items one at a time: the caller asked for a bounded process.
                self._note_halt(reason)
                return self._take_halt(events)
            skip_notes.append(f"{repo}#{pr} ({reason})")
            events.append(self._emit(WatchEvent("skipped", repo, pr, reason)))
            return events

        self._picked += 1
        events.append(self._emit(WatchEvent("picked", repo, pr, f"head {head_sha}")))

        stop = self._stop_reason()
        if stop is not None:
            self._note_halt(stop)
            return self._take_halt(events)

        request = _ReviewRequest(repo=repo, pr=pr, head_sha=head_sha, snapshot=item)
        try:
            result = await self.review(request)
        except Cancelled as exc:
            self._note_halt(f"cancelled: {exc.reason} ({exc.channel})")
            return self._take_halt(events)
        except Exception as exc:  # noqa: BLE001 - a failed review must not end the watch
            self._failed += 1
            error_type = type(exc).__name__
            self._record_error(repo, pr, error_type, str(exc))
            # The head is recorded even though the review failed, so the same failure is not
            # retried every interval. That is the "safe to leave running" trade: a watcher that
            # hammers a broken dependency forever turns a bad afternoon into an outage, and the
            # failure is not hidden -- it is an event, and it is in ``stats()["errors"]``.
            self._seen.add((repo, pr, head_sha))
            events.append(self._emit(WatchEvent("failed", repo, pr, f"{error_type}: {_clip(exc)}")))
            return events

        self._seen.add((repo, pr, head_sha))
        self._reviewed += 1
        events.append(self._emit(WatchEvent("reviewed", repo, pr, _clip(result))))
        return events

    def _refusal(self, repo: str, pr: int, head_sha: str, item: object) -> str | None:
        """Why this pull request will not be reviewed, or ``None`` to proceed.

        Every branch returns a sentence a human can act on. "Skipped" with no reason is how a
        watcher becomes indistinguishable from a wedged one.
        """
        if (repo, pr, head_sha) in self._seen:
            return "already reviewed at this head"
        if (repo, pr) in self._handled_prs:
            return "marked as handled by the caller"
        if self.policy.max_runs and self._reviewed >= self.policy.max_runs:
            return f"max_runs reached ({self.policy.max_runs})"
        if self._stop_reason() is not None:
            return "stopping"
        draft = _is_draft(item)
        if draft and self.policy.skip_drafts:
            return "draft"
        if self.policy.only_drafts and not draft:
            return "not a draft (only_drafts)"
        count = _file_count(item)
        if count is not None and self.policy.max_diff_files and count > self.policy.max_diff_files:
            return f"diff too large ({count} files > {self.policy.max_diff_files})"
        return None

    # ------------------------------------------------------------------ the loop

    async def run(self) -> list[WatchEvent]:
        """Poll until cancelled, until the stop file appears, or until a limit is reached.

        Returns every event, including the final ``halted``. It returns rather than raising for
        every ordinary stop -- a kill, a ``STOP`` file, ``--max-runs``, ``--max-wall-s`` -- so the
        CLI can turn each into an exit code. The one thing it still raises is a hard task
        cancellation, which is not a decision this loop is entitled to swallow.
        """
        self._started_mono = self._now()
        events: list[WatchEvent] = []
        while True:
            reason = self._limit_reason() or self._stop_reason()
            if reason is not None:
                self._note_halt(reason)
                return self._take_halt(events)

            events.extend(await self.poll_once())
            if self._stopped:
                # ``poll_once`` may have stopped mid-pass (a kill during its own wait, a ``STOP``
                # file between two pull requests, the quota running out). It has already emitted
                # the ``halted`` event; this only has to stop looping.
                return events

            reason = self._limit_reason() or self._stop_reason()
            if reason is not None:
                self._note_halt(reason)
                return self._take_halt(events)

            if await self._nap():
                return self._take_halt(events)

    async def _nap(self) -> bool:
        """Sleep for (at most) one interval. Returns ``True`` when the caller must stop.

        The delay is capped by the wall-clock budget, so ``max_wall_s`` can overshoot only by the
        cost of one poll, never by a whole interval. ``sleep_cancellable`` is used rather than a
        bare ``asyncio.sleep`` because it races the token, so a kill during the wait lands in the
        same loop tick instead of one interval later -- which is the difference between a stop
        that works and a stop that works in thirty seconds.
        """
        delay = self.policy.interval_s
        budget = self.policy.max_wall_s
        if budget:
            delay = min(delay, max(0.0, budget - self._elapsed()))
        token = self.cancel
        try:
            if token is None:
                await self._sleep(delay)
            else:
                # Structures-as-protocols: the sleeper is built here so that ``sleep`` stays a
                # plain callable for the caller and for tests.
                await sleep_cancellable(_Sleeper(self._sleep), delay, token)
        except Cancelled:
            # The token fired mid-wait. The reason comes from the token rather than from the
            # exception so that the event says *why*, not just "cancelled".
            self._note_halt(self._stop_reason() or "cancelled")
            return True
        return self._stop_reason() is not None

    # ------------------------------------------------------------------ helpers

    def _limit_reason(self) -> str | None:
        """A sentence if a process limit has been reached, else ``None``."""
        if self.policy.max_runs and self._reviewed >= self.policy.max_runs:
            return f"max_runs reached ({self.policy.max_runs} reviewed)"
        if self.policy.max_wall_s and self._elapsed() >= self.policy.max_wall_s:
            return f"max_wall_s reached ({self.policy.max_wall_s:g}s)"
        return None

    def _stop_reason(self) -> str | None:
        """A sentence if the process must stop now: cancel token or ``STOP`` file.

        The ``STOP`` file's *contents are never parsed* -- its existence is the signal. Reading a
        file to decide whether to die would mean a malformed or empty file kept the watcher alive,
        which is exactly the wrong default for a latch.
        """
        token = self.cancel
        if token is not None and token.fired:
            reason = token.reason or "cancelled"
            channel = token.channel or "unknown"
            return f"cancelled: {reason} ({channel})"
        path = stop_path(self.home)
        try:
            if path.exists():
                return f"stop file present: {path}"
        except OSError as exc:
            # An unreadable home is a deployment mistake, not a reason to die: the watcher keeps
            # polling, and the next operator with a working filesystem can still stop it.
            _log.warning("watch: cannot check stop file under %s: %s", self.home, exc)
        return None

    def _elapsed(self) -> float:
        if self._started_mono is None:
            return 0.0
        return max(0.0, self._now() - self._started_mono)

    def _note_halt(self, reason: str) -> None:
        """Record why the loop is stopping. Idempotent, and emits nothing by itself.

        Splitting "why we stopped" from "tell the caller" is what keeps the ``halted`` event
        exactly once per stop, however many code paths noticed the stop first.
        """
        self._stopped = True
        if self._halt_reason is None:
            self._halt_reason = _clip(reason)

    def _halt_event(self) -> WatchEvent | None:
        """The single ``halted`` event for this watcher, or ``None`` if nothing has stopped.

        Returning ``None`` while the loop is running is what stops every ordinary poll from growing
        a spurious "halted" on the end.
        """
        if not self._stopped or self._halt_sent:
            return None
        self._halt_sent = True
        return WatchEvent("halted", detail=_clip(self._halt_reason or "halted"))

    def _take_halt(self, events: list[WatchEvent]) -> list[WatchEvent]:
        """Append the ``halted`` event if one is owed. Used at every exit from a pass."""
        event = self._halt_event()
        if event is not None:
            events.append(self._emit(event))
        return events

    def _record_error(self, repo: str, pr: int, error: str, message: str) -> None:
        self._errors.append({"repo": repo, "pr": pr, "error": error, "message": _clip(message)})

    def _emit(self, event: WatchEvent) -> WatchEvent:
        """Count, hand to the subscriber, and return the event for the caller's list.

        A subscriber that raises must not stop the watch: the whole point of an optional callback
        is that the watcher does not depend on it working.
        """
        if event.kind == "halted":
            self._halted += 1
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception as exc:  # noqa: BLE001 - a broken subscriber must not stop the watch
                _log.warning("watch: on_event callback failed: %s", exc)
        return event
