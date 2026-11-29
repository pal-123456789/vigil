"""The orchestrator (MOD-01 §5.2, §5.8).

The orchestrator is the only component that owns the run's *shape*. Phases do work and return an
event; this file decides what that event means, keeps the trace honest, and guarantees the
invariants a reader relies on:

* **I1** ACT is never entered without VERIFY having completed or been skipped (also guarded in
  :func:`vigil.statemachine.next_phase`).
* **I3** exactly one ``run_end`` and one ``seal`` per run, enforced by an idempotent ``finish``.
* **I5/I8** no phase is entered twice and SUMMARIZE/ESCALATE are never chained.
* **I6** every ``phase_enter`` is followed by a ``phase_exit``, through ``try/finally``.
* **I7** the kill switch is checked immediately before each phase handler runs.

The checkpoint is written *before* the ``phase_exit`` event, deliberately. If the process dies
between the two, the trace has no matching ``phase_exit``, so resume treats the checkpoint as
unconfirmed and re-runs that phase -- safe, because the effects ledger makes a repeated write a
no-op.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import TYPE_CHECKING, Any, ClassVar

from vigil.errors import (
    BudgetExhausted,
    Cancelled,
    HeadMoved,
    InvariantViolation,
    Unsafe,
)
from vigil.runtime import RunContext, ToolDeps
from vigil.statemachine import TERMINAL, derive_status, next_phase

if TYPE_CHECKING:
    from vigil.models import RunState, Trigger


#: What a phase returns. Kept as a small dataclass so the orchestrator does not need the phases.
class Outcome:
    """A phase's verdict: which transition event, why, and which state fields to patch."""

    __slots__ = ("event", "patch", "reason")

    def __init__(self, event: str, reason: str = "", patch: dict[str, Any] | None = None) -> None:
        self.event = event
        self.reason = reason
        self.patch: dict[str, Any] = dict(patch or {})

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Outcome({self.event!r}, {self.reason!r}, {self.patch!r})"


def classify(exc: BaseException) -> str:
    """Map an exception to the short reason string used in the trace and the summary."""
    return type(exc).__name__


class Orchestrator:
    """Drives one run from INIT to a terminal phase."""

    def __init__(
        self,
        *,
        ctx: RunContext,
        phases: dict[str, Any],
        dispatcher: Any = None,
        watchdog: Any = None,
    ) -> None:
        self.ctx = ctx
        self.phases = phases
        self.dispatcher = dispatcher
        self.watchdog = watchdog
        self._finished = False
        #: Status tasks in flight, kept referenced so the loop cannot collect them mid-flight.
        self._status_tasks: set[Any] = set()
        self._summary: Any = None
        self._wd_stop = None

    # -- properties ------------------------------------------------------------
    @property
    def state(self) -> "RunState":
        return self.ctx.state

    @property
    def finished(self) -> bool:
        return self._finished

    # -- phase bookkeeping -----------------------------------------------------
    def _enter(self, phase: str) -> None:
        """Record entry and remember it. I1 is asserted here as a second line of defence."""
        if phase == "ACT" and not (self.state.verify_done or self.state.verify_skipped):
            raise InvariantViolation("I1", "ACT without VERIFY")
        visited = [*self.state.visited, phase]
        self.ctx.state = self.state.model_copy(update={"phase": phase, "visited": visited})
        self.ctx.record("phase_enter", {"phase": phase, "reason": ""})
        # The status surface is best effort and must never affect the run: a forge that refuses a
        # status is a UI problem, not a review failure. It is fire-and-forget on purpose -- awaiting it
        # would let a slow badge delay a phase.
        self._publish_status(phase=phase)

    def _exit(self, phase: str, outcome: Outcome, digest: str | None) -> None:
        """Record exit. Always reached, because the drive loop pairs this with ``_enter``."""
        self.ctx.record(
            "phase_exit",
            {
                "phase": phase,
                "reason": outcome.reason,
                "outcome": outcome.event,
                "state_digest": digest or "",
            },
        )

    def _publish_status(self, *, phase: str, final: bool = False, status: str = "") -> None:
        """Publish the commit status, if a surface is bound. Never fails a run, never blocks a phase.

        Two shapes are accepted, because the surface is injected and its caller may be either:

        * a **sync** callable that takes a `CheckRun` and does the I/O itself;
        * an **async** callable, which is scheduled as a task and whose failure is recorded when it
          lands. Awaiting it inline would let a slow badge delay a phase, which is the wrong trade for a
          convenience; dropping the coroutine on the floor would lose its failure, which is worse.
        """
        surface = getattr(self.ctx, "status_surface", None)
        if surface is None:
            return
        try:
            from vigil.forge.checkrun import describe_outcome, describe_phase

            if final:
                run = describe_outcome(
                    status=status or str(self.state.phase).lower(),
                    findings=len(self.state.findings),
                    degraded=list(self.state.degraded_caps),
                    review_posted=getattr(self.state.review, "state", "") == "SUBMITTED",
                )
            else:
                run = describe_phase(phase, findings=len(self.state.findings))
            result = surface(run)
            if inspect.isawaitable(result):
                task = asyncio.ensure_future(result)
                task.add_done_callback(self._status_landed)
        except Exception as exc:  # noqa: BLE001 - a badge must not fail a review
            self._status_failed(exc)

    async def _publish_final(self, status: str) -> None:
        """Publish the conclusion, awaiting it. Never raises; a badge cannot fail a run."""
        surface = getattr(self.ctx, "status_surface", None)
        if surface is None:
            return
        try:
            from vigil.forge.checkrun import describe_outcome

            run = describe_outcome(
                status=status,
                findings=len(self.state.findings),
                degraded=list(self.state.degraded_caps),
                review_posted=getattr(self.state.review, "state", "") == "SUBMITTED",
            )
            result = surface(run)
            if inspect.isawaitable(result):
                await result
        except BaseException as exc:  # noqa: BLE001 - includes Cancelled: a kill still stops
            from vigil.errors import Cancelled

            if isinstance(exc, Cancelled):
                raise
            self._status_failed(exc)

    def _status_failed(self, exc: BaseException) -> None:
        """Record a status failure as a degradation, so it is visible rather than swallowed."""
        try:
            self.ctx.record(
                "degraded",
                {"capability": "check_run", "why": f"{type(exc).__name__}: {str(exc)[:100]}"},
            )
        except Exception:  # noqa: BLE001 - a SEALED trace cannot be written, and that is fine here
            pass
        caps = list(self.ctx.state.degraded_caps)
        if "check_run" not in caps:
            self.ctx.state = self.ctx.state.model_copy(update={"degraded_caps": [*caps, "check_run"]})

    def _status_landed(self, task: Any) -> None:
        """The done-callback for a scheduled async status. Its failure must not vanish."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._status_failed(exc)

    def _apply(self, phase: str, outcome: Outcome) -> None:
        """Validate and apply a phase's patch, then append its reason."""
        if outcome.patch:
            self.ctx.apply_patch(phase, outcome.patch)  # type: ignore[arg-type]
        if outcome.reason:
            self.ctx.reasons(outcome.reason)

    def _checkpoint(self, phase: str, nxt: str, outcome: Outcome) -> str | None:
        """Persist the checkpoint for this transition. Returns its digest, or None."""
        store = self.ctx.store
        if store is None or not hasattr(store, "save_checkpoint"):
            return None
        try:
            # The store's REAL signature. This called it with `seq=`, `state_json=` and
            # `trace_seq=None` -- parameters it does not have, and None where it requires an int --
            # so every checkpoint would have raised and been recorded as checkpoint_failed. Nothing
            # noticed because no production run had a store (29 Nov).
            return str(
                store.save_checkpoint(
                    self.ctx.run_id,
                    phase=phase,
                    next_phase=nxt,
                    state=self.state.model_dump(mode="json"),
                    trace_seq=max(0, int(getattr(self.ctx.trace, "seq", 0) or 0)),
                    trace_head=str(getattr(self.ctx.trace, "head_hash", "") or "genesis"),
                    outcome=outcome.event,
                    budget=self.ctx.budget.snapshot().model_dump(mode="json"),
                )
            )
        except Exception:  # a checkpoint failure must not lose the run's result
            self.ctx.reasons(f"checkpoint_failed:{phase}")
            return None

    def _on_budget(self, phase: str, exc: BudgetExhausted) -> Outcome:
        """Budget exhaustion is a *soft* stop: the run still explains itself."""
        self.ctx.record("budget_exhausted", {"which": exc.cap, "limit": 0, "value": 0})
        self.ctx.budget.enter_reserve_mode()
        partial = self.state.model_copy(update={"partial": True})
        self.ctx.state = partial
        return Outcome("budget", f"budget:{exc.cap}")

    # -- the drive loop --------------------------------------------------------
    async def drive(self) -> Any:
        st = self.state
        # A reopened trace that cut a torn tail (a crash mid-write) says so, in the chain, before anything
        # else. The audit trail must not silently change underneath a reader.
        repaired = int(getattr(self.ctx.trace, "repaired_bytes", 0) or 0)
        if repaired:
            self.ctx.record("trace_repaired", {"dropped_bytes": repaired, "reason": "torn_tail_cut"})
        if st.phase == "INIT":
            self.ctx.record("run_start", self._run_start_data())
        else:
            # `vigil resume`: the same trace continues -- one chain across attempts -- and says where from.
            self.ctx.record(
                "run_resumed",
                {"from_phase": st.phase, "attempt": int(getattr(self.ctx, "attempt", 1) or 1)},
            )

        phase = st.phase
        while phase not in TERMINAL:
            handler = self.phases.get(phase)
            if handler is None:
                self.ctx.state = self.state.model_copy(update={"fatal": True})
                outcome = Outcome("fatal", f"no handler for {phase}")
                phase = "ABORTED"
                break

            outcome: Outcome
            try:
                # I7: the kill switch is checked immediately before the handler runs
                self.ctx.cancel.check()
                self._enter(phase)
                outcome = await handler.run(self.ctx)
                if not isinstance(outcome, Outcome):
                    outcome = Outcome(
                        getattr(outcome, "event", "ok"),
                        getattr(outcome, "reason", ""),
                        getattr(outcome, "patch", {}) or {},
                    )
            except Cancelled as exc:
                outcome = Outcome("cancel", getattr(exc, "reason", "cancelled") or "cancelled")
            except BudgetExhausted as exc:
                outcome = self._on_budget(phase, exc)
            except HeadMoved as exc:
                self.ctx.reasons(
                    f"head_moved:{exc.expected[:8]}->{exc.actual[:8]}"
                    if exc.expected and exc.actual
                    else "head_moved"
                )
                outcome = Outcome("head_moved", str(exc))
            except Unsafe as exc:
                # ESCALATE means a human must look. derive_status keys needs_human off
                # state.escalation, so the reason has to be recorded here, not only in the outcome.
                self.ctx.state = self.state.model_copy(update={"escalation": exc.reason})
                outcome = Outcome("unsafe", exc.reason)
            except InvariantViolation as exc:
                self.ctx.state = self.state.model_copy(update={"fatal": True})
                outcome = Outcome("fatal", f"{exc.invariant}: {exc.message}")
            except Exception as exc:  # noqa: BLE001 - a phase must never escape the loop
                self.ctx.state = self.state.model_copy(update={"fatal": True})
                outcome = Outcome("fatal", classify(exc))
                self.ctx.record(
                    "error",
                    {"error_class": classify(exc), "message": str(exc)[:300], "retryable": False},
                )

            try:
                # The transition guard reads state that the phase is allowed to change in its own
                # patch: row 14 asks for `verify_done or verify_skipped`, and VERIFY is precisely
                # the phase that sets it. Resolving the transition against the PRE-patch state
                # therefore rejects every run at VERIFY. The guard is evaluated against the
                # post-patch state, while the mutation itself is still applied once, below.
                projected = self.state.model_copy(update=outcome.patch) if outcome.patch else self.state
                nxt = next_phase(projected, phase, outcome.event)  # type: ignore[arg-type]
            except InvariantViolation as exc:
                self.ctx.state = self.state.model_copy(update={"fatal": True})
                self.ctx.record(
                    "error",
                    {"error_class": "InvariantViolation", "message": exc.message, "retryable": False},
                )
                self._exit(phase, outcome, None)
                self.ctx.state = self.state.model_copy(
                    update={"phase": "ABORTED", "visited": [*self.state.visited, "ABORTED"]}
                )
                phase = "ABORTED"
                break

            try:
                self._apply(phase, outcome)
            except InvariantViolation as exc:
                self.ctx.state = self.state.model_copy(update={"fatal": True})
                self.ctx.record(
                    "error",
                    {"error_class": "InvariantViolation", "message": exc.message, "retryable": False},
                )
                self._exit(phase, outcome, None)
                self.ctx.state = self.state.model_copy(
                    update={"phase": "ABORTED", "visited": [*self.state.visited, "ABORTED"]}
                )
                break
            digest = self._checkpoint(phase, nxt, outcome)
            self._exit(phase, outcome, digest)
            # Entering ESCALATE is itself the record that a human is needed. `escalation` is
            # writable only from GATHER/ANALYZE/ACT, so a run that escalates from PLAN (which may
            # not write it) would otherwise reach a human with no reason and report `done`. The
            # orchestrator owns the transition, so it owns this consequence.
            if nxt == "ESCALATE" and not self.state.escalation:
                self.ctx.state = self.state.model_copy(update={"escalation": outcome.reason or outcome.event})

            # A terminal phase is never "entered", so the loop would exit before _enter appended
            # it. Recording it here keeps state.phase and state.visited[-1] consistent for the
            # summary, for resume and for the tests that read the phase history.
            visited = [*self.state.visited, nxt] if nxt in TERMINAL else self.state.visited
            self.ctx.state = self.state.model_copy(update={"phase": nxt, "visited": visited})
            phase = nxt

        if phase == "ABORTED":
            await self._compensate()
        final_status = derive_status(self.state)
        # AWAITED, not scheduled. The final status must land before `finish()` seals the trace: a
        # fire-and-forget task ran after the seal and its own failure reached a sealed writer, which
        # raised inside a done-callback. Publishing here also means the badge is a conclusion by the
        # time the caller returns, which is what a human watching the pull request expects.
        await self._publish_final(final_status)
        return self.finish(final_status)

    def _run_start_data(self) -> dict[str, Any]:
        trig = self.ctx.trigger
        return {
            "trigger": trig.model_dump(mode="json") if trig is not None else {},
            "mode": getattr(trig, "mode", "offline") if trig is not None else "offline",
            "limits": {},
            "versions": {"vigil": "0.1.0", "policy": "pol-0.1.0", "prompts": "v1", "models": {}},
            # The public half of the key that will seal this trace ("" when unsigned), declared at the
            # START, inside the chain, so the claim of authorship is itself tamper-evident.
            "pubkey": _pubkey_hex(getattr(self.ctx, "signer", None)),
            "fixed_clock": bool(getattr(self.ctx.clock, "fixed", False)),
            "canon": "vigil-canon/2",
            "chain": "sha256-chain/1",
        }

    # -- terminal --------------------------------------------------------------
    async def _compensate(self) -> None:
        """Best-effort cleanup after an abort. Never raises: an abort must still produce a summary.

        ACT stages the review as PENDING and SUMMARIZE submits it, precisely so that a kill landing
        between the two can be undone. Until 29 Nov this method only RECORDED the abort, so a kill
        after staging left the pending review on the forge: never published, but never withdrawn
        either -- the design promised a compensation the code did not perform. It is performed here:
        the staged review is deleted, the deletion is recorded as a compensating write, and the
        run's state says DISCARDED, so the summary cannot claim more than happened.

        The kill token has already fired, so the delete must not be cancellable by it; it is bounded
        by ``compensation_timeout_s`` instead. A delete that fails or times out is recorded as such
        and leaves the reason ``review_left_pending`` -- an unsubmitted review is invisible to
        everyone but the bot, so that is the safe failure, but it is never a silent one.
        """
        try:
            self.ctx.record("cancelled", {"pending_not_started": [], "inflight_aborted": []})
        except Exception:  # noqa: BLE001 - compensation is best effort
            pass
        try:
            handles = self._staged_not_submitted()
            if "stage_review" in getattr(self.ctx, "uncertain_writes", []) and not handles:
                # The kill cancelled the stage call while its request was in flight, BEFORE the forge
                # answered: the review may or may not exist, and no id was ever seen. Ask the forge
                # for this run's pending reviews by the marker every review body carries.
                handles = await self._reconcile_by_marker()
            for handle in handles:
                await self._withdraw_review(handle)
        except Exception:  # noqa: BLE001 - an abort must still reach finish() and the seal
            self.ctx.reasons("review_left_pending")

    async def _reconcile_by_marker(self) -> list[Any]:
        """The pending reviews on the forge that carry this run's marker (the in-flight window).

        A forge that cannot search says so (``review_outcome_unknown``) rather than letting the run
        claim nothing was left behind.
        """
        from vigil.models import ReviewHandle
        from vigil.review.compose import run_marker

        forge = getattr(self.ctx.deps, "forge", None)
        finder = getattr(forge, "find_pending_reviews", None)
        trig = self.ctx.trigger
        if not callable(finder) or trig is None:
            self.ctx.reasons("review_outcome_unknown")
            return []
        timeout = float(getattr(self.ctx.settings, "compensation_timeout_s", 10) or 10)
        try:
            ids = await asyncio.wait_for(
                finder(trig.repo, trig.pr, run_marker(self.ctx.run_id)), timeout=timeout
            )
        except Exception:  # noqa: BLE001 - an unreachable forge leaves the outcome unknown, said so
            self.ctx.reasons("review_outcome_unknown")
            return []
        found = [str(i) for i in (ids or []) if str(i)]
        self.ctx.record(
            "compensation_write",
            {"route": "find_pending_reviews", "target": f"{trig.repo}#{trig.pr}", "ok": True, "found": found},
        )
        for rid in found:
            # Recorded as this run's own, so R-DISCARD can allow the withdrawal: the marker is the proof.
            self.ctx.note_effect("stage_review", review_id=rid, repo=trig.repo, pr=trig.pr, via="marker")
        return [ReviewHandle(review_id=rid, state="PENDING", repo=trig.repo, pr=trig.pr) for rid in found]

    def _staged_not_submitted(self) -> list[Any]:
        """Every review this run staged and did not submit, each once.

        Two sources, because a kill can land at two moments. After ACT finished, the handle is in
        ``state.review``. DURING ACT's stage call, the dispatcher discards the call's result (a value
        that arrives after a kill must not move the run on), so the handle never reaches the state;
        the tool's write-ahead note in ``ctx.effects`` is then the only record of the review's id.
        """
        from vigil.models import ReviewHandle

        current = getattr(self.state, "review", None)
        current_id = str(getattr(current, "review_id", "") or "")
        if current is not None and getattr(current, "state", "") != "PENDING":
            # Submitted (or already discarded): there is nothing staged left to withdraw.
            return []
        out: list[Any] = []
        seen: set[str] = set()
        if current is not None and current_id:
            out.append(current)
            seen.add(current_id)
        for effect in list(getattr(self.ctx, "effects", []) or []):
            rid = str(effect.get("review_id") or "")
            if effect.get("tool") != "stage_review" or not rid or rid in seen:
                continue
            seen.add(rid)
            out.append(
                ReviewHandle(
                    review_id=rid,
                    state="PENDING",
                    repo=str(effect.get("repo") or ""),
                    pr=int(effect.get("pr") or 0),
                )
            )
        return out

    async def _withdraw_review(self, handle: Any) -> bool:
        """Withdraw a staged (PENDING) review through the ``discard_review`` tool.

        Dispatched in COMPENSATION mode: policy-checked (R-DISCARD allows only this run's own review),
        recorded as a tool call, racing a fresh token because the run's own has fired, and bounded by
        ``compensation_timeout_s``. Returns True only when the forge confirmed the deletion.
        """
        rid = str(handle.review_id)
        timeout = float(getattr(self.ctx.settings, "compensation_timeout_s", 10) or 10)
        reason = "cancelled" if getattr(self.ctx.cancel, "fired", False) else "aborted"
        error = ""
        try:
            if self.dispatcher is not None:
                call = self.ctx.new_call(
                    "discard_review",
                    {"review_id": rid, "reason": reason},
                    rationale="compensation: withdraw the review this run staged and did not submit",
                )
                out = await asyncio.wait_for(
                    self.dispatcher.dispatch(call, compensation=True), timeout=timeout
                )
                if out.status != "ok":
                    error = f"{out.status}:{out.rule_id or out.reason or ''}".rstrip(":")
                    if out.status == "error" and out.reason:
                        error = str(out.reason)
            else:  # an orchestrator built without a dispatcher (unit tests): the forge directly
                forge = getattr(self.ctx.deps, "forge", None)
                delete = getattr(forge, "delete_pending_review", None)
                if not callable(delete):
                    error = "no_forge"
                else:
                    await asyncio.wait_for(delete(handle), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - TimeoutError, a forge error: all recorded
            error = type(exc).__name__
        if error:
            self.ctx.record(
                "compensation_write",
                {"route": "discard_review", "target": rid, "ok": False, "error": error},
            )
            self.ctx.reasons("review_left_pending")
            if getattr(self.state, "review", None) is None:
                # Known only from the write-ahead note: put it in the state, so `run_end` says a
                # review is pending instead of "none".
                self.ctx.state = self.state.model_copy(update={"review": handle})
            return False
        self.ctx.record("compensation_write", {"route": "discard_review", "target": rid, "ok": True})
        self.ctx.record(
            "review_discarded",
            {
                "review_id": rid,
                "reason": "cancelled" if getattr(self.ctx.cancel, "fired", False) else "aborted",
                "comments": len(self.state.findings),
            },
        )
        self.ctx.state = self.state.model_copy(
            update={"review": handle.model_copy(update={"state": "DISCARDED"})}
        )
        return True

    def finish(self, status: str) -> Any:
        """Write ``run_end`` and seal, exactly once (I3)."""
        if self._finished:
            return self._summary
        self._finished = True
        st = self.state
        try:
            self.ctx.record(
                "run_end",
                {
                    "status": status,
                    "reasons": list(st.reasons),
                    "budget": self.ctx.budget.snapshot().model_dump(mode="json"),
                    "findings_count": len(st.findings),
                    # The handle's real state. "submitted if a handle exists" reported a review that
                    # was staged and then withdrawn by a kill as submitted.
                    "review_state": str(getattr(st.review, "state", "none") or "none").lower(),
                },
            )
        except Exception:  # noqa: BLE001 - the seal still matters
            pass
        summary = None
        trace = self.ctx.trace
        if hasattr(trace, "seal"):
            try:
                signer = getattr(self.ctx, "signer", None)
                payload = trace.seal(status, signer=signer) if signer is not None else trace.seal(status)
                summary = {
                    "run_id": self.ctx.run_id,
                    "status": status,
                    "seal": payload,
                    "reasons": list(st.reasons),
                }
            except Exception as exc:  # noqa: BLE001 - report, do not crash the finish path
                summary = {
                    "run_id": self.ctx.run_id,
                    "status": status,
                    "seal": None,
                    "reasons": [*st.reasons, f"seal_failed:{classify(exc)}"],
                }
        if summary is None:
            summary = {"run_id": self.ctx.run_id, "status": status, "seal": None, "reasons": list(st.reasons)}
        self._record_final_status(status, summary)
        self._summary = summary
        return summary

    #: The run's status vocabulary -> the store's (``runs.status`` CHECK constraint).
    _STORE_STATUS: ClassVar[dict[str, str]] = {
        "done": "completed",
        "degraded": "degraded",
        "needs_human": "needs_human",
        "aborted": "aborted",
        "failed": "failed",
    }

    def _record_final_status(self, status: str, summary: dict[str, Any]) -> None:
        """Close the run's row in a durable store: final status, reasons, trace cursor, cost. Never raises."""
        store = self.ctx.store
        if store is None or not hasattr(store, "set_status"):
            return
        try:
            cost = self.ctx.budget.snapshot().cost_usd
            if cost and callable(getattr(store, "add_spend", None)):
                # Counted toward VIGIL_DAILY_BUDGET_USD, which a durable run checks before it starts.
                store.add_spend(self.ctx.run_id, str(cost))
            trace = self.ctx.trace
            store.set_status(
                self.ctx.run_id,
                self._STORE_STATUS.get(status, "failed"),
                reasons=[str(r) for r in self.state.reasons],
                phase=str(self.state.phase),
                trace_seq=max(0, int(getattr(trace, "seq", 0) or 0)),
                trace_head=str(getattr(trace, "head_hash", "") or ""),
                cost_micros=round(float(self.ctx.budget.snapshot().cost_usd) * 1_000_000),
            )
        except Exception:  # noqa: BLE001 - the trace is the audit trail; the store is a resume aid
            summary.setdefault("reasons", []).append("store_status_failed")
        finally:
            if bool(getattr(self.ctx, "owns_store", False)):
                close = getattr(store, "close", None)
                if callable(close):
                    close()

    def finish_sync(self, status: str, reason: str = "") -> Any:
        """A synchronous finish, safe to call where awaiting is impossible (hard cancel).

        It publishes a CONCLUSION before finishing. The async path does that in `drive` by awaiting
        `_publish_final`, and this path used to publish nothing at all -- so a hard-cancelled run left
        the commit status on `pending` forever, which this module's own comment calls worse than never
        publishing one. A badge that says "reviewing" indefinitely is a lie that outlives the process.

        The surface may be async and there is nothing to await here, so it is SCHEDULED when a loop is
        running and called directly when it is not. Either way the attempt is made: on a hard cancel the
        process may be about to die, and a scheduled task is still better than silence.
        """
        if reason:
            self.ctx.reasons(reason)
        surface = getattr(self.ctx, "status_surface", None)
        if surface is not None:
            try:
                from vigil.forge.checkrun import describe_outcome

                run = describe_outcome(
                    status=status,
                    findings=len(self.state.findings),
                    degraded=list(self.state.degraded_caps),
                    review_posted=getattr(self.state.review, "state", "") == "SUBMITTED",
                )
                result = surface(run)
                if inspect.isawaitable(result):
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        # no loop: nothing can await it, so close it rather than leak the warning
                        result.close()
                    else:
                        # Keep the reference: the loop holds a task WEAKLY, so an unreferenced task
                        # can be garbage-collected before it runs and the conclusion would never
                        # publish -- the same bug RUF006 caught in the webhook handler.
                        task = loop.create_task(result)
                        self._status_tasks.add(task)
                        task.add_done_callback(self._status_tasks.discard)
            except Exception as exc:  # noqa: BLE001 - a badge must never stop a finish
                self._status_failed(exc)
        return self.finish(status)


def _pubkey_hex(signer: Any) -> str:
    """The signer's raw public key as hex, or "" -- never raises (a run must start regardless)."""
    if signer is None:
        return ""
    try:
        return bytes(signer.public_raw()).hex()
    except Exception:  # noqa: BLE001 - an unreadable public half is reported as no key
        return ""


def build_context(
    *,
    run_id: str,
    trigger: "Trigger",
    settings: Any,
    clock: Any,
    cancel: Any,
    budget: Any,
    trace: Any,
    store: Any = None,
    deps: ToolDeps | None = None,
    repo_cfg: Any = None,
    bus: Any = None,
) -> RunContext:
    """Assemble a :class:`RunContext` for a run. The state starts at INIT."""
    from vigil.models import RunState

    state = RunState(phase="INIT")
    ctx = RunContext(
        run_id=run_id,
        state=state,
        settings=settings,
        clock=clock,
        cancel=cancel,
        budget=budget,
        trace=trace,
        store=store,
        deps=deps or ToolDeps(),
        repo_cfg=repo_cfg,
        bus=bus,
    )
    ctx.trigger = trigger
    return ctx


__all__ = ["Orchestrator", "Outcome", "build_context", "classify"]
