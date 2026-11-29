"""The run context and its seams (MOD-01 §4.1, §4.2, §4.2.R).

``RunContext`` is the *only* way a phase acts. It deliberately exposes no write API for the
budget, the store, the trace or the clock's side effects: a phase asks, it does not reach in.
That is what keeps the audit trail trustworthy -- every mutation goes through here, and every one
of them is recorded.

Ownership rules this module enforces (all tested):

* ``next_call_id`` is the single ``c_NNNN`` sequence shared by tool *and* LLM calls (MOD-00 §12 C02).
* ``llm`` is a passthrough; the gateway reserves and settles budget (C01), so a phase cannot
  double-charge or overspend by calling the provider directly.
* ``mark_green`` is the only writer of ``RunState.green_patch_digest`` (C21 / MOD-01 §4.2.R rule 3).
* ``record`` stamps the current phase, so no event can lie about where it came from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from vigil.budget import Budget
from vigil.errors import InvariantViolation
from vigil.models import (
    ORCHESTRATOR_ONLY,
    WRITABLE,
    Phase,
    PolicyContext,
    ProposedCall,
    RunState,
    ToolResult,
    Trigger,
)
from vigil.util.ids import call_id

if TYPE_CHECKING:  # structural only, so this module imports in any order
    pass


# --------------------------------------------------------------------------- #
# outcomes and deps                                                            #
# --------------------------------------------------------------------------- #
class PhaseOutcome(Protocol):
    """What a phase returns. Declared as a Protocol so the concrete model can move."""


@dataclass
class ToolDeps:
    """The collaborators a tool handler may use.

    A handler receives this through :class:`ToolCtx`; it never sees the Budget, the Store's write
    API or the trace writer.
    """

    forge: Any = None
    sandbox: Any = None
    llm: Any = None
    fetch: Any = None
    extras: dict[str, Any] = field(default_factory=dict)

    def get(self, name: str) -> Any:
        return getattr(self, name, None) or self.extras.get(name)


@dataclass(frozen=True)
class ToolCtx:
    """A narrow view handed to a tool handler (MOD-01 §4.2)."""

    run_id: str
    call_id: str
    phase: Phase
    repo: str
    pr: int
    cancel: Any  # CancelToken
    deps: ToolDeps
    idem_key: str | None = None
    marker: str | None = None
    #: Write-ahead note of an external effect, called by a WRITE handler the instant the forge
    #: confirms it -- before the dispatcher's kill check can discard the result. See
    #: :meth:`RunContext.note_effect`.
    on_effect: Any = None


# --------------------------------------------------------------------------- #
# the context                                                                  #
# --------------------------------------------------------------------------- #
class RunContext:
    """Everything a phase may do, and nothing more."""

    def __init__(
        self,
        *,
        run_id: str,
        state: RunState,
        settings: Any,
        clock: Any,
        cancel: Any,
        budget: Budget,
        trace: Any,
        store: Any,
        deps: ToolDeps,
        dispatcher: Any = None,
        repo_cfg: Any = None,
        bus: Any = None,
        observers: list[Any] | None = None,
        attempt: int = 1,
        seq_start: int = 0,
    ) -> None:
        self.run_id = run_id
        self.state = state
        self.settings = settings
        self.repo_cfg = repo_cfg
        self.clock = clock
        self.cancel = cancel
        self.budget = budget
        self.trace = trace
        self.store = store
        self.deps = deps
        self.bus = bus
        #: Optional commit-status surface (MOD-04 F12a). Injected so the orchestrator can
        #: publish progress without importing a forge, and so a test can substitute one.
        self.status_surface: Any = None
        #: The operator's seal signer (``security.seal``), chosen by ``build_run``; ``None`` when no
        #: operator key exists, which is the judge path: the trace is chained, sealed and unsigned.
        self.signer: Any = None
        self.observers: list[Any] = list(observers or [])
        self.attempt = attempt
        self.trigger: Trigger | None = getattr(state, "trigger", None)
        self._dispatcher = dispatcher
        self._call_seq = seq_start
        self._events: list[Any] = []
        #: External effects this run created, noted write-ahead by the tool handlers (see
        #: :meth:`note_effect`). The abort path reads it to withdraw what a kill interrupted.
        self.effects: list[dict[str, Any]] = []
        #: Repeat keys (``policy.engine.repeat_key``) of the calls the policy engine denied in this
        #: run. The dispatcher appends; ``policy_context`` hands them to R-REPEAT.
        self.denied_calls: list[str] = []
        #: WRITE tools a kill cancelled while their request was in flight: the forge may or may not
        #: have acted. The abort path reconciles these (by marker) instead of assuming nothing happened.
        self.uncertain_writes: list[str] = []
        #: True for a run continued by ``vigil resume``: an in-doubt (pending) effect left by the crashed
        #: attempt is then reconciled with the forge instead of refused.
        self.resuming = False

    def note_effect(self, tool: str, **data: Any) -> None:
        """Remember an external effect the moment the forge confirms it.

        A kill that lands while a WRITE is in flight makes ``race_cancel`` discard the handler's
        return value (correctly: a result that arrives after the kill must not drive the run on).
        But the effect already exists on the forge, and the run would no longer know its id, so
        compensation could not undo it. Handlers call this before returning, which is before the
        dispatcher's kill check, so the id survives the discard. Never raises.
        """
        try:
            self.effects.append({"tool": str(tool), **data})
        except Exception:  # noqa: BLE001, S110 - bookkeeping must never fail the write it describes
            pass

    # -- ids -------------------------------------------------------------------
    def next_call_id(self) -> str:
        """The shared ``c_NNNN`` sequence for tool *and* LLM calls (MOD-00 §12 C02)."""
        self._call_seq += 1
        return call_id(self._call_seq)

    @property
    def calls_issued(self) -> int:
        return self._call_seq

    # -- recording -------------------------------------------------------------
    def record(self, kind: str, data: dict[str, Any]) -> Any:
        """Record a trace event stamped with the current phase."""
        ev = self.trace.record(kind, self.state.phase, data)
        self._events.append(ev)
        if self.bus is not None:
            try:
                self.bus.publish(ev)
            except Exception:  # noqa: S110 - a viewer must never fail a job
                # Mission Control is a viewer, not the audit trail. If it breaks, the run
                # continues and the trace -- which IS the audit trail -- is already written.
                pass
        return ev

    # -- acting ----------------------------------------------------------------
    def new_call(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        rationale: str,
        plan_step: str | None = None,
        origin: str = "code",
    ) -> ProposedCall:
        """Build a :class:`ProposedCall` and assign it a ``c_NNNN`` id."""
        return ProposedCall(
            call_id=self.next_call_id(),
            tool=tool,
            args=args,
            phase=self.state.phase,
            origin=origin,  # type: ignore[arg-type]
            rationale=rationale,
            plan_step=plan_step,
        )

    async def dispatch(self, call: ProposedCall) -> ToolResult:
        if self._dispatcher is None:
            raise InvariantViolation("dispatch", "no dispatcher bound to this RunContext")
        return await self._dispatcher.dispatch(call)

    async def dispatch_many(
        self, calls: list[ProposedCall], *, max_parallel: int | None = None
    ) -> list[ToolResult]:
        if self._dispatcher is None:
            raise InvariantViolation("dispatch", "no dispatcher bound to this RunContext")
        return await self._dispatcher.dispatch_many(calls, max_parallel=max_parallel)

    async def llm(self, req: Any) -> Any:
        """Passthrough to the gateway, which reserves and settles the budget (C01).

        `deps.llm` is the GATEWAY, not a provider: the gateway is what owns routing, the budget
        reservation and the validation, so the context must go through it rather than around it. A
        phase that could reach a provider directly could spend money the meter never sees.
        """
        gateway = self.deps.llm
        if gateway is None:
            raise InvariantViolation("llm", "no LLM gateway bound")
        call = getattr(gateway, "call", None)
        if call is None:
            # A provider bound where a gateway belongs is a wiring mistake worth naming.
            raise InvariantViolation("llm", f"{type(gateway).__name__} is not a gateway")
        return await call(req, cancel=self.cancel, phase=self.state.phase)

    # -- budget / progress -----------------------------------------------------
    def step(self, label: str = "") -> None:
        """Count a step and check the kill switch. Called at every phase boundary."""
        self.cancel.check()
        self.budget.charge_step()

    def mark_green(self, digest: str) -> RunState:
        """The ONLY writer of ``green_patch_digest`` (MOD-01 §4.2.R rule 3 / AUDIT C21)."""
        if not digest:
            raise InvariantViolation("mark_green", "empty digest")
        new = self.state.model_copy(update={"green_patch_digest": digest})
        self.state = new
        return new

    #: The HARD ceiling on inline comments. Nothing -- no setting, no repository file -- raises it.
    max_comments: int = 25

    def comment_cap(self) -> int:
        """The effective inline-comment cap: the LOWEST of every source that may set it.

        Sources: the hard ceiling above, the operator's ``VIGIL_MAX_COMMENTS`` setting, and the base
        branch's ``.vigil.toml`` (``review.max_comments`` and ``budget.max_comments``), which INIT
        has already parsed and clamped. Taking the minimum is what makes the repository file
        lower-only by construction: a value above the operator's limit simply loses.

        ACT composes the review with this cap and the policy engine checks the staged review against
        the same number, so the two cannot disagree. Before, neither read configuration: the setting
        and the file were parsed, documented and ignored, and every review was capped at 25.
        """
        candidates = [int(self.max_comments)]
        setting = getattr(self.settings, "max_comments", None)
        if isinstance(setting, int) and not isinstance(setting, bool):
            candidates.append(setting)
        for section in ("review", "budget"):
            value = self._cfg_int(section, "max_comments")
            if value is not None:
                candidates.append(value)
        # Never below zero; zero itself is a legitimate "summary only, no inline comments".
        return max(0, min(candidates))

    # -- state -----------------------------------------------------------------
    def policy_context(self) -> PolicyContext:
        """Built ONLY from typed state (I9): policy never reads prose."""
        trig = self.trigger
        # `plan_tools` maps each plan step id to the tools that step may use. Policy row 8
        # (R-PLAN) needs the per-step membership, not just the list of ids: without this mapping
        # every tool call is denied as "not in trusted plan" and the run can never act.
        plan_tools: dict[str, list[str]] = {}
        trusted: list[str] = []
        for step in self.state.plan:
            sid = str(step.get("id", ""))
            if not sid:
                continue
            trusted.append(sid)
            plan_tools[sid] = [str(t) for t in (step.get("tools") or [])]
        pr_state = self.state.pr
        return PolicyContext(
            run_id=self.run_id,
            base_sha=getattr(getattr(pr_state, "base", None), "sha", "") or "",
            head_sha=getattr(getattr(pr_state, "head", None), "sha", "") or "",
            merge_base_sha=getattr(pr_state, "merge_base_sha", "") or "",
            phase=self.state.phase,
            repo=getattr(trig, "repo", "") or "",
            pr=getattr(trig, "pr", 0) or 0,
            base_config=self.state.base_config or {},
            counters=dict(self.state.counters),
            tests_green_after_patch=bool(self.state.green_patch_digest),
            trusted_plan=trusted,
            approvals=None,
            now_ms=int(getattr(self, "_now_ms", 0)),
            plan_tools=plan_tools,
            # Counted from the run's own counters, so the rule reads typed state (I9) rather than a
            # forge call at decision time. The keys are TOOL NAMES, because that is what the
            # dispatcher increments.
            #
            # It must be the count of SUBMITTED reviews: counting staged ones denied the submit of
            # the review the run had just staged. The staging guard is separate, so a run may stage
            # once and submit once -- and not twice.
            reviews_on_head=int(dict(self.state.counters).get("submit_review", 0)),
            staged_reviews=int(dict(self.state.counters).get("stage_review", 0)),
            max_comments=self.comment_cap(),
            # R-REPEAT (row 9) reads these. Nothing supplied them before, so the rule could not fire.
            denied_digests=list(self.denied_calls),
            # R-DISCARD (row 3) reads these: the run's own staged reviews, from the state AND from the
            # stage tool's write-ahead notes (a kill during the stage call never reaches the state).
            own_review_ids=self.own_review_ids(),
            # R-EXEC-NOSANDBOX (row 12) reads this. It used to default to "docker" whether or not a
            # container existed; it is now the kind of the sandbox actually attached, or "none".
            sandbox_kind=self._sandbox_kind(),
        )

    def repo_config(self) -> dict[str, Any]:
        """The effective repository configuration: the base branch's (already clamped by the loader),
        else the built-in defaults. One accessor, so every phase reads the same values."""
        cfg = self.state.base_config
        if isinstance(cfg, dict) and cfg:
            return cfg
        cached = getattr(self, "_default_repo_cfg", None)
        if cached is None:
            from vigil.config import RepoConfig

            cached = RepoConfig().model_dump(mode="json")
            self._default_repo_cfg = cached
        return cached

    def _cfg_int(self, section: str, key: str) -> int | None:
        value = (self.repo_config().get(section) or {}).get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def size_caps(self) -> tuple[int, int]:
        """``(max_files, max_changed_lines)``: the lowest of the built-in ceiling, the operator's
        ``VIGIL_MAX_FILES``/``VIGIL_MAX_CHANGED_LINES`` and ``[triggers]`` in ``.vigil.toml``.

        GATHER used two hard-coded constants, so both the setting and the file were ignored.
        """
        files = [
            100,
            getattr(self.settings, "max_files", None),
            getattr(self.settings, "gather_max_files", None),
            self._cfg_int("triggers", "max_files"),
        ]
        lines = [
            2_000,
            getattr(self.settings, "max_changed_lines", None),
            getattr(self.settings, "gather_max_changed_lines", None),
            self._cfg_int("triggers", "max_changed_lines"),
        ]
        return (
            max(0, min(v for v in files if isinstance(v, int))),
            max(0, min(v for v in lines if isinstance(v, int))),
        )

    def ignored_paths(self) -> list[str]:
        """``[paths] ignore`` globs: changed files the review skips (vendored code, lockfiles)."""
        globs = (self.repo_config().get("paths") or {}).get("ignore") or []
        return [str(g) for g in globs if isinstance(g, str) and g]

    def own_review_ids(self) -> list[str]:
        """Every review id this run staged, in order, once each."""
        ids: list[str] = []
        current = getattr(self.state.review, "review_id", "") if self.state.review is not None else ""
        if current:
            ids.append(str(current))
        for effect in self.effects:
            rid = str(effect.get("review_id") or "")
            if effect.get("tool") == "stage_review" and rid and rid not in ids:
                ids.append(rid)
        return ids

    def _sandbox_kind(self) -> str:
        """The attached sandbox's ``caps().kind``, or ``"none"`` when there is none or it cannot say."""
        sandbox = getattr(self.deps, "sandbox", None)
        if sandbox is None:
            return "none"
        try:
            caps = sandbox.caps() if callable(getattr(sandbox, "caps", None)) else None
        except Exception:  # noqa: BLE001 - a sandbox that cannot describe itself is not trusted to run
            return "none"
        return str(getattr(caps, "kind", "none") or "none")

    def apply_patch(self, phase: Phase, patch: dict[str, Any]) -> RunState:
        """Apply a phase's ``PhaseOutcome.patch`` after checking the WRITABLE map.

        Reads every ``model_copy`` through one place so that no phase can write an
        orchestrator-only field by accident.
        """
        if not patch:
            return self.state
        allowed = WRITABLE.get(phase, frozenset())
        for key in patch:
            if key in ORCHESTRATOR_ONLY:
                raise InvariantViolation("WRITABLE", f"{key} is orchestrator-only")
            if key not in allowed:
                raise InvariantViolation("WRITABLE", f"{key} not writable in {phase}")
        unknown = set(patch) - set(RunState.model_fields)
        if unknown:
            raise InvariantViolation("WRITABLE", f"unknown RunState field(s): {sorted(unknown)}")
        if "reasons" in patch:
            # Reasons are APPENDED, never replaced: a phase that escalates with `{"reasons": [...]}` used to
            # overwrite every reason recorded before it -- `unsigned`, `chaos_active`, a degradation -- so the
            # final status was justified by only the last phase's opinion.
            patch = dict(patch)
            incoming = [str(r) for r in (patch.pop("reasons") or []) if r]
            self.reasons(*incoming)
        if patch:
            self.state = self.state.model_copy(update=patch)
        return self.state

    def reasons(self, *items: str) -> RunState:
        """Append reasons and ASSIGN them; reasons are never removed (they justify the status)."""
        keep = [r for r in self.state.reasons if r]
        for item in items:
            if item and item not in keep:
                keep.append(item)
        self.state = self.state.model_copy(update={"reasons": keep})
        return self.state

    def degraded(self, capability: str) -> RunState:
        """Record a lost capability, once. Assigned, so the flag actually sticks."""
        caps = list(self.state.degraded_caps)
        if capability not in caps:
            caps.append(capability)
        self.state = self.state.model_copy(update={"degraded_caps": caps})
        return self.state


@runtime_checkable
class PhaseHandler(Protocol):
    """A phase: pure-ish, and it returns an event rather than naming a target phase."""

    phase: Phase

    async def run(self, ctx: RunContext) -> Any: ...


__all__ = ["PhaseHandler", "PhaseOutcome", "RunContext", "ToolCtx", "ToolDeps"]
