"""The dispatcher: propose -> policy -> cancel-check -> execute -> record (MOD-01 §5.3).

Every tool call in Vigil goes through here, and the order is the safety property:

1. charge the call at *proposal* (catches runaway chatter before it costs anything)
2. write ``tool_call{proposed}`` **before** anything can fail -- writer-first, so a crash still
   leaves evidence
3. resolve the tool; an unregistered tool is DENY, never an exception
4. validate the arguments strictly; a schema mismatch is DENY
5. ask the policy engine (pure and synchronous, so it cannot be raced)
6. re-check the phase in code even though the policy already did (I2, belt and braces)
7. consult the effects ledger for writes, so a resumed run never writes twice
8. inject chaos (a no-op unless ``VIGIL_CHAOS`` is set)
9. check the kill switch **last**, with no ``await`` between the check and the handler start (I7)
10. execute under ``race_cancel`` so a kill stops the call and a per-tool timeout bounds it
11. record the terminal status exactly once (I10) and settle the budget

Contract with the trace: every ``tool_call(proposed)`` reaches exactly one terminal status
(``ok``/``denied``/``needs_approval``/``error``/``cancelled``/``not_started``/``skipped``).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from vigil.errors import (
    Cancelled,
    InvariantViolation,
    PermanentError,
    SandboxUnavailable,
    SchemaError,
    TransientError,
)
from vigil.models import ProposedCall, ToolResult
from vigil.tools.ids import args_digest, idem_key, marker_for, should_be_idempotent
from vigil.util.aio import race_cancel

if TYPE_CHECKING:
    from vigil.models import PolicyDecision, ToolSpec
    from vigil.runtime import RunContext, ToolCtx

#: Terminal statuses a call may reach. Exactly one per call (I10).
TERMINAL_STATUSES = frozenset(
    {"ok", "denied", "needs_approval", "error", "cancelled", "not_started", "skipped"}
)


def _short(exc: Exception | str, limit: int = 180) -> str:
    text = str(exc).replace("\n", " ").strip()
    return text[:limit]


class Dispatcher:
    """Executes proposed tool calls under the policy, the budget and the kill switch."""

    def __init__(
        self,
        *,
        ctx: "RunContext",
        registry: Any,
        policy: Any,
        store: Any = None,
        chaos: Any = None,
        comp_token: Any = None,
    ) -> None:
        self.ctx = ctx
        self.registry = registry
        self.policy = policy
        self.store = store
        self.chaos = chaos
        self._comp_token = comp_token
        self._denials = 0
        self.max_denials = getattr(getattr(ctx, "settings", None), "max_denials", 8)
        self._terminals: list[ToolResult] = []

    # -- helpers ---------------------------------------------------------------
    def _rec(self, call: ProposedCall, status: str, **extra: Any) -> None:
        data: dict[str, Any] = {
            "call_id": call.call_id,
            "tool": call.tool,
            "origin": call.origin,
            "status": status,
            "args": call.args,
            "rationale": call.rationale,
        }
        data.update({k: v for k, v in extra.items() if v is not None})
        self.ctx.trace.record("tool_call", self.ctx.state.phase, data)

    def _result(
        self,
        call: ProposedCall,
        status: str,
        dec: "PolicyDecision | None" = None,
        *,
        payload: dict[str, Any] | None = None,
        reason: str | None = None,
        idem: str | None = None,
        duration_ms: int = 0,
    ) -> ToolResult:
        if status not in TERMINAL_STATUSES:
            raise InvariantViolation("I10", f"{status} is not terminal")
        # one place builds the extra fields; passing rule_id both explicitly and via **kwargs
        # raised TypeError on every error path.
        self._rec(
            call,
            status,
            rule_id=dec.rule_id if dec else None,
            idem=idem,
            duration_ms=duration_ms,
        )
        snap = self.ctx.budget.snapshot()
        self.ctx.trace.record("budget", self.ctx.state.phase, snap.model_dump(mode="json"))
        result = ToolResult(
            call_id=call.call_id,
            status=status,  # type: ignore[arg-type]
            payload=payload,
            reason=reason,
            rule_id=dec.rule_id if dec else None,
            duration_ms=duration_ms,
        )
        self._terminals.append(result)
        return result

    # -- the one entry point ---------------------------------------------------
    async def dispatch(self, call: ProposedCall, *, compensation: bool = False) -> ToolResult:
        t0 = time.monotonic_ns()
        # 1. budget, counted at proposal (compensation calls are exempt)
        if not compensation:
            self.ctx.budget.charge_tool_call()
        # 2. writer-first proposal
        self._rec(call, "proposed")
        terminal: ToolResult | None = None
        try:
            # 3./4. resolve and validate; default DENY before policy
            entry = self.registry.get(call.tool)
            dec: Any
            if entry is None:
                dec = self._deny("R-DEFAULT", "unregistered tool")
                args = None
                spec = None
            else:
                spec, handler = entry.spec, entry.handler
                try:
                    args = spec.input_model.model_validate(call.args, strict=True)
                except ValidationError as exc:
                    dec = self._deny("R-SCHEMA", _short(exc))
                    args = None
                else:
                    # 5. policy (pure and synchronous -- I9)
                    dec = self.policy.check(spec, call, self.ctx.policy_context(), args=args)

            self.ctx.trace.record(
                "policy_decision",
                self.ctx.state.phase,
                {
                    "call_id": call.call_id,
                    "tool": call.tool,
                    "decision": dec.kind,
                    "rule_id": dec.rule_id,
                    "reason": dec.reason,
                    "evaluated": list(dec.evaluated),
                },
            )

            if dec.kind == "DENY":
                self._denials += 1
                if self._denials > self.max_denials:
                    self.ctx.cancel.fire(f"policy_denials>{self.max_denials}", "auto_anomaly")
                terminal = self._result(call, "denied", dec, reason=dec.reason)
                return terminal
            if dec.kind == "REQUIRE_APPROVAL":
                terminal = self._result(call, "needs_approval", dec, reason=dec.reason)
                return terminal

            # 6. phase check in code as well (I2)
            if spec is None:
                raise InvariantViolation("I2", "allowed without a spec")
            if not compensation and self.ctx.state.phase not in spec.allowed_phases:
                raise InvariantViolation("I2", f"{spec.name} is not allowed in {self.ctx.state.phase}")

            # 7. idempotency for writes
            idem = None
            if should_be_idempotent(spec, call):
                idem = idem_key(self.ctx, spec, args)
                row = self.store.effect_state(idem) if self.store is not None else None
                if row is not None and getattr(row, "status", None) == "done":
                    payload = getattr(row, "result", None)
                    terminal = self._result(
                        call, "skipped", dec, payload=payload, reason="effect_done", idem=idem
                    )
                    return terminal
                if row is not None and getattr(row, "status", None) == "pending":
                    raise InvariantViolation("effects", "pending effect outside resume")

            # 8. chaos injection (a no-op unless VIGIL_CHAOS is set)
            if self.chaos is not None:
                self.chaos.maybe_inject(f"tool:{spec.name}:pre")

            # 9. LAST kill-switch gate: no await between here and the handler starting (I7)
            if not compensation:
                self.ctx.cancel.check()

            if idem is not None and self.store is not None:
                self.store.begin_effect(
                    self.ctx.run_id, idem, call.call_id, spec.name, args_digest(call.args)
                )
            self._rec(call, "running", rule_id=dec.rule_id, idem=idem)

            # 10. execute
            token = self._comp_token if compensation else self.ctx.cancel
            tctx = self._tool_ctx(call, spec, token, idem)
            try:
                out = await race_cancel(handler(args, tctx), token, timeout_s=spec.timeout_s)
                # the handler returns its output_model; validate it so a misbehaving
                # handler cannot smuggle an untyped payload past the contract
                payload = spec.output_model.model_validate(out).model_dump(mode="json")
            except Cancelled:
                if idem is not None and self.store is not None:
                    self.store.fail_effect(idem, "cancelled_inflight_unknown")
                terminal = self._result(call, "cancelled", dec, idem=idem, reason="cancelled")
                raise
            except TimeoutError:
                if idem is not None and self.store is not None:
                    self.store.fail_effect(idem, "timeout_unknown")
                terminal = self._result(call, "error", dec, reason="timeout", idem=idem)
                return terminal
            except (TransientError, PermanentError, SchemaError, SandboxUnavailable) as exc:
                if idem is not None and self.store is not None:
                    self.store.fail_effect(idem, type(exc).__name__)
                terminal = self._result(call, "error", dec, reason=type(exc).__name__, idem=idem)
                return terminal

            # 11. effect first, then the terminal line
            if idem is not None and self.store is not None:
                self.store.record_effect(self.ctx.run_id, idem, payload)
            counters = dict(self.ctx.state.counters)
            counters[spec.name] = counters.get(spec.name, 0) + 1
            self.ctx.state = self.ctx.state.model_copy(update={"counters": counters})
            terminal = self._result(
                call,
                "ok",
                dec,
                payload=payload,
                idem=idem,
                duration_ms=(time.monotonic_ns() - t0) // 1_000_000,
            )
            return terminal

        except Cancelled:
            if terminal is None:
                terminal = self._result(
                    call, "not_started", None, reason=getattr(self.ctx.cancel, "reason", None)
                )
            raise
        except BaseException:
            if terminal is None:
                terminal = self._result(call, "error", None, reason="internal")
                self._rec(call, "error", reason="internal")
            raise
        finally:
            # I10: the trace already holds a terminal line by now
            if terminal is None:  # pragma: no cover - defensive
                self._result(call, "error", None, reason="internal")

    # -- fan-out ---------------------------------------------------------------
    async def dispatch_many(
        self, calls: list[ProposedCall], *, max_parallel: int | None = None
    ) -> list[ToolResult]:
        """Run read-only calls concurrently; results keep the input order."""
        import asyncio

        if not calls:
            return []
        # `settings.max_parallel` is Any by construction and a mistaken None would reach max()
        # and then Semaphore(). Coerce once, with a usable default.
        raw = max_parallel if max_parallel is not None else getattr(self.ctx.settings, "max_parallel", 4)
        limit = int(raw) if isinstance(raw, int) else 4
        sem = asyncio.Semaphore(max(1, limit))
        results: list[ToolResult | None] = [None] * len(calls)

        async def one(i: int, c: ProposedCall) -> None:
            async with sem:
                results[i] = await self.dispatch(c)

        tasks = [asyncio.create_task(one(i, c), name=f"call-{c.call_id}") for i, c in enumerate(calls)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raise
        return [r for r in results if r is not None]

    # -- misc ------------------------------------------------------------------
    def _deny(self, rule_id: str, reason: str) -> Any:
        from vigil.models import PolicyDecision

        return PolicyDecision(kind="DENY", rule_id=rule_id, reason=reason, evaluated=[rule_id])

    def _tool_ctx(self, call: ProposedCall, spec: "ToolSpec", token: Any, idem: str | None) -> "ToolCtx":
        from vigil.runtime import ToolCtx

        trig = self.ctx.trigger
        return ToolCtx(
            run_id=self.ctx.run_id,
            call_id=call.call_id,
            phase=self.ctx.state.phase,
            repo=getattr(trig, "repo", "") or "",
            pr=getattr(trig, "pr", 0) or 0,
            cancel=token,
            deps=self.ctx.deps,
            idem_key=idem,
            marker=marker_for(idem) if idem else None,
        )


__all__ = ["TERMINAL_STATUSES", "Dispatcher"]
