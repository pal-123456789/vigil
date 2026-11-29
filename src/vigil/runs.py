"""Assemble a run: settings in, a wired :class:`RunContext` and orchestrator out.

This is the seam the CLI, the eval harness and the tests all use, so a run built here is the same
run everywhere. Nothing in this module reaches for a global: the clock, the cancel token, the
budget, the trace and the store are all constructed explicitly, which is what lets the offline and
replay paths share the exact code the live path uses.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vigil.budget import Budget
from vigil.cancel import CancelRegistry, CancelToken
from vigil.clock import FixedClock, SystemClock
from vigil.errors import ConfigError, VigilError
from vigil.models import BudgetLimits, Trigger
from vigil.orchestrator import Orchestrator, build_context
from vigil.phases import default_phases
from vigil.policy.engine import PolicyEngine
from vigil.runtime import ToolDeps
from vigil.tools.registry import ToolRegistry
from vigil.trace.writer import TraceWriter
from vigil.util.canon import canon, sha256_hex
from vigil.util.ids import new_run_id

if TYPE_CHECKING:
    from vigil.config import Settings

#: The modes a run may declare. `offline` and `replay` need no network and no key.
MODES = ("offline", "replay", "live")


@dataclass
class WiredRun:
    """Everything a caller needs to drive or inspect one run."""

    run_id: str
    ctx: Any
    orchestrator: Orchestrator
    trace: TraceWriter
    budget: Budget
    cancel: CancelToken
    registry: ToolRegistry
    policy: PolicyEngine
    trace_path: Path

    #: The registry that owns this run's token, so a kill-file watchdog can fire it. Without this
    #: the registry was unreachable from outside `build_run`, the watchdog found nothing to fire,
    #: and the `~/.vigil/STOP` channel did not work during a run while looking wired up.
    cancels: CancelRegistry | None = None

    async def drive(self) -> Any:
        """Drive the run; a durable run renews its lease while it works (``VIGIL_LEASE_RENEW_S``).

        The lease is what lets ``vigil resume`` tell a crashed run (lease expired) from one that is still
        alive in another process (lease live): a live lease is never stolen.
        """
        store = getattr(self.ctx, "store", None)
        beat = None
        if (
            store is not None
            and getattr(self.ctx, "owns_store", False)
            and callable(getattr(store, "renew_lease", None))
        ):
            beat = asyncio.ensure_future(_heartbeat(store, self.run_id, self.ctx.settings))
        try:
            return await self.orchestrator.drive()
        finally:
            if beat is not None:
                beat.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await beat


async def _heartbeat(store: Any, run_id: str, settings: Any) -> None:
    """Renew the durable run's lease every ``lease_renew_s`` for ``lease_s``. Never raises."""
    every = max(0.05, float(getattr(settings, "lease_renew_s", 2) or 2))
    ttl = max(every * 2, float(getattr(settings, "lease_s", 10) or 10))
    while True:
        await asyncio.sleep(every)
        with contextlib.suppress(Exception):
            store.renew_lease(run_id, os.getpid(), ttl_s=ttl)


class RunNotResumable(VigilError):
    """``vigil resume`` refused: the run is finished, unknown, has no checkpoint, or is alive elsewhere."""

    def __init__(self, run_id: str, why: str) -> None:
        self.run_id = run_id
        super().__init__(f"cannot resume {run_id}: {why}")


class RunAlreadyRecorded(VigilError):
    """A durable run for this exact head is already on record: reviewing it again would be a duplicate."""

    def __init__(self, run_id: str, repo: str, pr: int, head_sha: str) -> None:
        self.run_id = run_id
        super().__init__(
            f"{repo}#{pr} at {head_sha[:12] or '?'} already has a durable run on record ({run_id}); "
            "one review per head -- nothing was done"
        )


class DailyBudgetExhausted(VigilError):
    """Today's spend has reached VIGIL_DAILY_BUDGET_USD: no new run starts until tomorrow (UTC)."""

    def __init__(self, cap: float) -> None:
        super().__init__(
            f"the daily budget of ${cap:.2f} is spent; no new run starts today (VIGIL_DAILY_BUDGET_USD)"
        )


def _forge_kind(forge: Any) -> str:
    """``github`` for a GitHub client (or a wrapper around one), else ``fake``."""
    inner = getattr(forge, "inner", forge)
    return "github" if "github" in type(inner).__name__.lower() else "fake"


def _operator_signer() -> tuple[Any, str]:
    """``(signer, reason)``: the operator's Ed25519 signer, or ``None`` with why it is unsigned.

    No key is the normal judge path and gives no reason: the seal records ``key_kind: "none"``. A key
    that EXISTS but cannot be used is different -- the operator meant to sign -- so it is a reason on
    the run instead of a silent downgrade. A group- or world-readable key is refused, never trusted.
    """
    from vigil.security.seal import pick_signer

    try:
        return pick_signer(), ""
    except PermissionError:
        return None, "seal_unsigned:insecure_key_mode"
    except Exception:  # noqa: BLE001 - an unreadable key must not stop the review
        return None, "seal_unsigned:key_unreadable"


def vigil_home(settings: Any) -> Path:
    """The Vigil home for a run: ``Settings.home``, which ``load_settings`` fills from ``VIGIL_HOME``.

    This read ``settings.vigil_home``, an attribute ``Settings`` does not have, so it always fell back
    to ``~/.vigil`` and VIGIL_HOME was ignored for the default trace directory and for the cassettes:
    an "isolated" run (the judge's, a test's) recorded into and replayed from the real home.
    """
    value = getattr(settings, "home", None)
    if value:
        return Path(value)
    import os

    env = os.environ.get("VIGIL_HOME")
    return Path(env) if env else Path.home() / ".vigil"


def trace_dir_for(settings: Any) -> Path:
    """Where traces go: ``VIGIL_TRACE_DIR`` (``Settings.trace_dir``), relative to the Vigil home unless
    absolute. ``vigil monitor`` read ``settings.vigil_trace_dir`` (no such field) and ``build_run``
    hard-coded ``home/traces``, so the variable was documented and ignored by both."""
    configured = Path(getattr(settings, "trace_dir", None) or "traces")
    return configured if configured.is_absolute() else vigil_home(settings) / configured


def limits_from_settings(settings: Any) -> BudgetLimits:
    """Read the caps out of :class:`Settings`, falling back to the model's own defaults."""

    def get(name: str, default: Any) -> Any:
        return getattr(settings, name, default)

    return BudgetLimits(
        max_steps=int(get("max_steps", 60)),
        max_tool_calls=int(get("max_tool_calls", 120)),
        max_llm_calls=int(get("max_llm_calls", 40)),
        max_tokens_in=int(get("max_tokens_in", 500_000)),
        max_tokens_out=int(get("max_tokens_out", 60_000)),
        # `budget_usd` is the Settings field (VIGIL_BUDGET_USD). This read `max_cost_usd`, which Settings
        # does not declare, so the run's cost cap was the built-in $0.50 whatever the operator set.
        max_cost_usd=float(get("max_cost_usd", None) or get("budget_usd", 0.50)),
        max_wall_s=float(get("max_wall_s", 600.0)),
        max_sandbox_s=float(get("max_sandbox_s", 300.0)),
        max_comments=int(get("max_comments", 25)),
        max_pushes=int(get("max_pushes", 1)),
    )


def _build_gateway(*, mode: str, settings: Any, budget: Budget, home: Path) -> Any:
    """Choose the model provider for this mode.

    Returns ``None`` when nothing usable is configured, which is a valid outcome: the run then
    records a degradation and reports deterministic findings only.
    """
    try:
        from vigil.llm.gateway import LLMGateway, RouteTable
        from vigil.llm.openai_compat import build_provider
    except Exception:  # noqa: BLE001 - the model leg is optional by design
        return None

    cassette = None
    if mode == "replay":
        from vigil.llm.cassettes import CassetteStore, ChainedCassettes

        # The operator's own recordings first, then the ones COMMITTED with the project, PER KEY.
        # This used to pick ONE directory: the operator's as soon as it held any file at all. One live
        # run therefore switched the machine's whole replay scoreboard to a store holding a single
        # recording, and every other fixture missed. A judge has no recordings, so for a judge this is
        # exactly the committed set; for an operator, their recordings win only where they exist.
        user = home / "cassettes"
        bundled = Path(__file__).resolve().parents[2] / "tests" / "cassettes"
        stores = [CassetteStore(user, mode="replay")] if user.exists() and any(user.glob("*.jsonl")) else []
        stores.append(CassetteStore(bundled, mode="replay"))
        cassette = stores[0] if len(stores) == 1 else ChainedCassettes(stores)
    elif mode == "live":
        from vigil.llm.cassettes import CassetteStore

        cassette = CassetteStore(home / "cassettes", mode="record")
        # `recording` is what lets the gateway WRITE on a miss instead of raising.
        cassette.recording = True  # type: ignore[attr-defined]

    try:
        provider, caps, cassette = build_provider(settings=settings, mode=mode, cassette=cassette)
    except Exception:  # noqa: BLE001 - a missing key must degrade, not crash the run
        return None

    routes = RouteTable()
    # The environment may point a purpose at another model; a prompt never can.
    # VIGIL_MODEL_DEEP routes the second-look purposes (critique, diagnosis) -- it was declared and every
    # purpose read model_analyze instead.
    for purpose, attr in (
        ("analyze", "model_analyze"),
        ("critique", "model_deep"),
        ("diagnose", "model_deep"),
    ):
        chosen = getattr(settings, attr, None)
        if chosen:
            routes.override(purpose, str(chosen))
    fast = getattr(settings, "model_fast", None)
    if fast:
        for purpose in ("plan", "classify", "summarize", "question", "repair"):
            routes.override(purpose, str(fast))

    return LLMGateway(provider=provider, caps=caps, routes=routes, budget=budget, cassette=cassette)


def build_run(
    *,
    settings: "Settings",
    trigger: Trigger,
    deps: ToolDeps | None = None,
    run_id: str | None = None,
    trace_path: Path | None = None,
    registry: ToolRegistry | None = None,
    policy: PolicyEngine | None = None,
    store: Any = None,
    registry_of_cancels: CancelRegistry | None = None,
    gateway: Any = None,
    durable: bool = False,
) -> WiredRun:
    """Build a fully wired run. Deterministic when the mode asks for a fixed clock.

    ``durable=True`` opens ``$VIGIL_HOME/vigil.db`` and records the run there: a ``runs`` row,
    a checkpoint per transition and the two-phase effects ledger for every write. That is what makes
    a redelivered webhook or a restarted watcher refuse to review the same head twice (the row's
    dedupe key is repo + PR + head + mode) and what a resume reads. Until 29 Nov no entry point passed
    a store, so the ledger and the checkpoints existed only in tests.
    """
    mode = getattr(trigger, "mode", "offline")
    if mode not in MODES:
        raise ConfigError("VIGIL_MODE", f"unknown mode {mode!r}")

    # VIGIL_CHAOS: parsed FIRST, so a malformed spec is refused before anything is recorded or written.
    # Declared and documented, and wired to nothing until 29 Nov: the chaos tests built their wrappers by
    # hand, so "one environment variable injects a fault" was true only inside the test suite.
    from vigil.reliability.chaos import parse_spec

    chaos = parse_spec(str(getattr(settings, "chaos", "") or ""))

    # `offline` and `replay` use the fixed clock so two identical runs produce identical traces;
    # that is the property the replay claim rests on.
    fixed = mode in ("offline", "replay") or bool(getattr(settings, "fixed_clock", False))
    clock: Any = FixedClock() if fixed else SystemClock()

    # A deterministic mode must ALSO have a deterministic RUN ID, or two identical runs differ in
    # their very first byte and the replay claim is false. In a fixed mode the id is derived from
    # the trigger, which is the only input that defines the run. A live run keeps a time-based id,
    # because two live runs really are different runs.
    if run_id:
        rid = run_id
    elif fixed:
        rid = "r_" + sha256_hex(canon(trigger.model_dump(mode="json")))[:16]
    else:
        rid = new_run_id(0)

    cancels = registry_of_cancels or CancelRegistry()
    cancel = cancels.new_run(rid)
    budget = Budget.from_limits(limits_from_settings(settings))
    budget.reserve_tool_calls = max(0, int(getattr(settings, "reserve_tool_calls", 0) or 0))

    home = vigil_home(settings)
    path = Path(trace_path) if trace_path is not None else trace_dir_for(settings) / f"{rid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    # Durable mode: record the run BEFORE its trace is opened, so a head already on record is refused
    # before anything is written for it.
    owns_store = False
    if durable and store is None:
        from vigil.store.sqlite import RunExists, SqliteRunStore

        # The STORE keeps wall time even when the run's clock is fixed: a lease measured on a frozen clock
        # would never expire, and `vigil resume` could never take over a crashed run.
        store = SqliteRunStore.from_settings(settings, SystemClock(), path=home / "vigil.db")
        owns_store = True
        given = getattr(deps, "forge", None) if deps is not None else None
        try:
            store.create_run(
                trigger,
                limits_from_settings(settings),
                trace_path=path,
                forge=_forge_kind(given) if given is not None else "fake",
                run_id=rid,
            )
        except RunExists as exc:
            store.close()
            # Exactly once per head: the same repo, PR, head and mode already has a run on record.
            raise RunAlreadyRecorded(
                rid, str(trigger.repo), int(trigger.pr), str(trigger.head_sha or "")
            ) from exc
        # VIGIL_DAILY_BUDGET_USD: declared, documented, and read by nothing until 29 Nov. In durable mode
        # the store knows today's spend, so the daily cap binds: a run is refused once it is reached, and
        # a run that starts below it may spend at most what is left.
        from decimal import Decimal

        daily = Decimal(str(getattr(settings, "daily_budget_usd", 0) or 0))
        if daily > 0:
            remaining = daily - store.spend_today()
            # VIGIL_MIN_RUN_USD: a run that could not afford even a minimal review is not started at all
            # -- starting it would only produce a half-review that runs out of money midway.
            floor = Decimal(str(getattr(settings, "min_run_usd", 0) or 0))
            if remaining <= 0 or remaining < floor:
                store.set_status(rid, "failed", "daily_budget_exhausted")
                store.close()
                raise DailyBudgetExhausted(float(daily))
            budget.tighten({"max_cost_usd": float(remaining)})
        # The lease: this process owns the run for `lease_s`, renewed by WiredRun.drive's heartbeat.
        store.acquire_lease(rid, os.getpid(), ttl_s=float(getattr(settings, "lease_s", 10) or 10))

    from vigil.security.redact import Redactor

    trace = TraceWriter(path, run_id=rid, clock=clock, redactor=Redactor(), fsync_every=64)

    if registry is not None:
        reg = registry
    else:
        # A run with no tools has an empty plan, and PLAN correctly refuses to invent one. The read
        # tools are the minimum a run needs to do anything at all, so they are wired by default.
        from vigil.tools.handlers import register_read_tools

        reg = ToolRegistry()
        register_read_tools(reg)
    # Analyzers are wired by default: they need no key, no network and no sandbox, so a run always
    # produces findings even when the model or the sandbox is unavailable.
    if deps is None:
        deps = ToolDeps()
    if not getattr(deps, "analyzers", None):
        # Analyzers need no key, no network and no sandbox, so they are always present: a run
        # produces findings even when the model or the sandbox is unavailable.
        from vigil.analyzers import default_analyzers

        deps.analyzers = default_analyzers()

    # The model leg. `offline` and `replay` never touch the network, and `replay` misses LOUDLY
    # rather than silently calling a live provider -- a keyless run must stay keyless.
    #
    # An explicitly supplied gateway, or one already on `deps`, WINS. Overwriting it made every
    # caller-supplied provider silently ignored: a test with a scripted model got the offline one
    # instead, and a live run would have been downgraded the same way.
    if gateway is None:
        gateway = getattr(deps, "llm", None)
    if gateway is None:
        gateway = _build_gateway(mode=mode, settings=settings, budget=budget, home=home)
    if gateway is not None:
        deps.llm = gateway
    if chaos:
        from vigil.reliability.chaos import inject_into_gateway, wrap_forge

        if chaos.llm and gateway is not None and callable(getattr(gateway, "_provider_call", None)):
            inject_into_gateway(gateway, *chaos.llm)
        if chaos.forge and getattr(deps, "forge", None) is not None:
            deps.forge = wrap_forge(deps.forge, chaos)
    pol = policy or PolicyEngine()

    ctx = build_context(
        run_id=rid,
        trigger=trigger,
        settings=settings,
        clock=clock,
        cancel=cancel,
        budget=budget,
        trace=trace,
        store=store,
        deps=deps or ToolDeps(),
    )
    # The seal signer. `pick_signer`, `KeychainSigner`, `vigil audit pubkey` and
    # `audit verify --require-signature` all existed, and the orchestrator sealed with NO signer, so an
    # operator who provisioned a key still produced unsigned traces. Chosen here, at the composition
    # root, so every entry point signs the same way.
    ctx.owns_store = owns_store
    ctx.signer, unsigned = _operator_signer()
    if unsigned:
        ctx.reasons(unsigned)
    if chaos:
        # An injected run says so in its own result: a degraded run must never be mistaken for a real outage.
        ctx.reasons("chaos_active")

    from vigil.dispatch import Dispatcher

    dispatcher = Dispatcher(ctx=ctx, registry=reg, policy=pol, store=store)
    ctx._dispatcher = dispatcher
    orch = Orchestrator(ctx=ctx, phases=default_phases(), dispatcher=dispatcher)
    # The commit status is bound HERE rather than in the CLI so every entry point gets it: the watcher,
    # the eval harness and the tests all drive runs through this function.
    if hasattr(deps_for_status := getattr(deps, "forge", None), "upsert_check_run"):
        from vigil.forge.checkrun import publish as _publish_status

        async def _surface(run: Any) -> None:
            await _publish_status(
                deps_for_status,
                repo=str(trigger.repo),
                sha=str(trigger.head_sha or ""),
                run=run,
                record=ctx.record,
            )

        ctx.status_surface = _surface

    return WiredRun(
        cancels=cancels,
        run_id=rid,
        ctx=ctx,
        orchestrator=orch,
        trace=trace,
        budget=budget,
        cancel=cancel,
        registry=reg,
        policy=pol,
        trace_path=path,
    )


def resume_run(
    *,
    settings: "Settings",
    run_id: str,
    deps: ToolDeps | None = None,
    registry_of_cancels: CancelRegistry | None = None,
    gateway: Any = None,
) -> WiredRun:
    """Continue a durable run that a crash interrupted, from its newest checkpoint.

    What makes this safe rather than merely possible:

    * the checkpoint is verified against its digest before it is trusted (a tampered one raises);
    * a run whose lease is still LIVE belongs to a process that is still working: it is refused, never
      stolen; a finished run is refused too;
    * the SAME trace is reopened and continued (a torn tail from the crash is cut and recorded), so the
      audit trail is one chain across attempts, with a ``run_resumed`` event naming the phase and attempt;
    * the budget is restored from the checkpoint's snapshot, so a resumed run cannot spend twice;
    * every write goes through the effects ledger: a write the crashed attempt FINISHED is skipped with its
      recorded result, and one it left in doubt is reconciled with the forge (a staged review is found by
      the run's marker) instead of being repeated.
    """
    from vigil.models import BudgetSnapshot, RunState
    from vigil.store.sqlite import RunNotFound, SqliteRunStore

    db = vigil_home(settings) / "vigil.db"
    if not db.exists():
        raise RunNotResumable(run_id, f"no durable store at {db} (was it run with --durable?)")
    store = SqliteRunStore.from_settings(settings, SystemClock(), path=db)
    try:
        try:
            record = store.load(run_id)
        except RunNotFound:
            raise RunNotResumable(run_id, "no such durable run") from None
        if record.status != "running":
            raise RunNotResumable(run_id, f"it already finished ({record.status})")
        if store.lease_is_live(run_id) and record.owner_pid != os.getpid():
            raise RunNotResumable(run_id, f"a live process still holds it ({store.lease_holder(run_id)})")
        checkpoint = store.load_checkpoint(run_id)
        if checkpoint is None:
            raise RunNotResumable(run_id, "it crashed before its first checkpoint; nothing was done yet")
        trigger = Trigger.model_validate_json(record.trigger_json)
        attempt = store.bump_attempt(
            run_id, owner=os.getpid(), ttl_s=float(getattr(settings, "lease_s", 10) or 10)
        )
    except BaseException:
        store.close()
        raise

    wired = build_run(
        settings=settings,
        trigger=trigger,
        deps=deps,
        run_id=run_id,
        trace_path=Path(record.trace_path),
        store=store,
        registry_of_cancels=registry_of_cancels,
        gateway=gateway,
    )
    ctx = wired.ctx
    ctx.owns_store = True
    ctx.resuming = True
    ctx.attempt = attempt
    ctx.state = RunState.model_validate(checkpoint.state).model_copy(update={"phase": checkpoint.next_phase})
    snapshot = json.loads(checkpoint.budget_json or "{}")
    if snapshot:
        restored = Budget.from_snapshot(
            limits_from_settings(settings), BudgetSnapshot.model_validate(snapshot)
        )
        ctx.budget = restored
        wired.budget = restored
        llm = getattr(ctx.deps, "llm", None)
        if llm is not None and hasattr(llm, "budget"):
            llm.budget = restored
    # Call ids continue where the crashed attempt stopped, so no id is ever issued twice in one trace.
    ctx._call_seq = _highest_call_seq(Path(record.trace_path))
    return wired


def _highest_call_seq(trace_path: Path) -> int:
    """The largest ``c_NNNN`` already used in the trace (0 when none)."""
    import re

    try:
        text = trace_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    numbers = [int(n) for n in re.findall(r'"call_id":\s*"c_(\d{4,})"', text)]
    return max(numbers, default=0)


__all__ = [
    "MODES",
    "DailyBudgetExhausted",
    "RunAlreadyRecorded",
    "RunNotResumable",
    "WiredRun",
    "build_run",
    "limits_from_settings",
    "resume_run",
    "trace_dir_for",
    "vigil_home",
]
