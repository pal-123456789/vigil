"""Hard budget caps (MOD-01 §4.2 / §5.4).

The cap is a *structural* guarantee, not a hope: the LLM gateway asks for an upper bound before
it sends anything, and a call that cannot be afforded raises :class:`BudgetExhausted` instead of
being dispatched. Money is ``Decimal`` internally to avoid float drift; events carry 6-dp floats
because that is what ``vigil-canon/2`` hashes.

Ownership rule (MOD-00 §12 C01): **only the LLM gateway** reserves and settles. ``RunContext.llm``
is a passthrough, so a double charge is impossible by construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from vigil.errors import BudgetExhausted, InvariantViolation
from vigil.models import BudgetLimits, BudgetSnapshot

SIX = Decimal("0.000001")


def q6(value: Decimal) -> Decimal:
    """Quantise to 6 dp, the precision events and the canon profile use."""
    return value.quantize(SIX, rounding=ROUND_HALF_UP)


@dataclass(slots=True)
class Reservation:
    """A held, not-yet-settled amount. ``released`` is the only safe way to drop it."""

    usd: Decimal
    purpose: str
    released: bool = False


@dataclass
class Budget:
    """Tracks spend against a :class:`BudgetLimits` and refuses what cannot be afforded."""

    limits: BudgetLimits
    cost_usd: Decimal = Decimal("0")
    tokens_in: int = 0
    tokens_out: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    comments: int = 0
    pushes: int = 0
    sandbox_s: float = 0.0
    wall_s: float = 0.0
    cache_read_tokens: int = 0
    reserve_mode: bool = False
    #: Extra tool calls granted in reserve mode (VIGIL_RESERVE_TOOL_CALLS), set by build_run.
    reserve_tool_calls: int = 0
    exhausted_caps: list[str] = field(default_factory=list)
    _held: Decimal = Decimal("0")
    _steps: int = 0

    # -- construction helpers --------------------------------------------------
    @classmethod
    def from_limits(cls, limits: BudgetLimits) -> "Budget":
        return cls(limits=limits)

    def tighten(self, caps: dict[str, Any]) -> list[str]:
        """Lower caps to ``caps`` where that is LOWER; never raise one. Returns the names lowered.

        This is how ``[budget]`` in ``.vigil.toml`` binds: the loader already clamps the file to the
        operator's ceilings, and this takes the minimum again, so a repository can only ever make a run
        cheaper or shorter. Unknown names and non-numbers are ignored; a negative value is floored at 0.
        """
        update: dict[str, Any] = {}
        for name, value in sorted((caps or {}).items()):
            if name not in BudgetLimits.model_fields or value is None or isinstance(value, bool):
                continue
            if not isinstance(value, (int, float)):
                continue
            current = getattr(self.limits, name)
            lowered = type(current)(max(0, value))
            if lowered < current:
                update[name] = lowered
        if update:
            self.limits = self.limits.model_copy(update=update)
        return sorted(update)

    @classmethod
    def from_snapshot(cls, limits: BudgetLimits, snap: BudgetSnapshot) -> "Budget":
        """Rebuild from a checkpoint, so a resumed run cannot spend twice.

        Field names come from the real :class:`BudgetSnapshot`: ``steps`` and
        ``cache_read_tokens`` are folded into the counters they belong to.
        """
        return cls(
            limits=limits,
            cost_usd=q6(Decimal(str(snap.cost_usd))),
            tokens_in=snap.tokens_in + snap.cache_read_tokens,
            tokens_out=snap.tokens_out,
            llm_calls=snap.llm_calls,
            tool_calls=snap.tool_calls,
            sandbox_s=snap.sandbox_s,
            _steps=snap.steps,
        )

    # -- observation -----------------------------------------------------------
    def snapshot(self) -> BudgetSnapshot:
        """The event-shaped view. ``cache_read_tokens`` is reported separately."""
        return BudgetSnapshot(
            steps=self._steps,
            tool_calls=self.tool_calls,
            llm_calls=self.llm_calls,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            cache_read_tokens=self.cache_read_tokens,
            cost_usd=float(q6(self.cost_usd)),
            wall_s=self.wall_s,
            sandbox_s=self.sandbox_s,
        )

    @property
    def cap_usd(self) -> Decimal:
        """The run cap as a ``Decimal``.

        ``BudgetLimits`` carries ``max_cost_usd`` as a float (MOD-00 §3), so it is converted
        once here rather than relying on implicit float/Decimal coercion, which raises.
        """
        return Decimal(str(self.limits.max_cost_usd))

    @property
    def remaining_usd(self) -> Decimal:
        """What is left for *new* work, excluding amounts already reserved."""
        return self.cap_usd - self.cost_usd - self._held

    def can_afford(self, usd: Decimal | float) -> bool:
        return Decimal(str(usd)) <= self.remaining_usd

    def remaining_sandbox_s(self) -> float:
        return max(0.0, self.limits.max_sandbox_s - self.sandbox_s)

    # -- LLM reservation protocol (gateway calls ONLY these three) -------------
    def reserve_llm(self, upper_bound_usd: Decimal | float, purpose: str) -> Reservation:
        amount = q6(Decimal(str(upper_bound_usd)))
        if amount < 0:
            raise InvariantViolation("budget_negative_reservation")
        if self.llm_calls + 1 > self.limits.max_llm_calls:
            self._exhaust("llm_calls")
            raise BudgetExhausted("llm_calls")
        if amount > self.remaining_usd:
            self._exhaust("cost_usd")
            raise BudgetExhausted("cost_usd")
        self._held += amount
        return Reservation(usd=amount, purpose=purpose)

    def settle_llm(self, reservation: Reservation, resp: Any) -> None:
        if reservation.released:
            raise InvariantViolation("budget_settle_after_release")
        self._held -= reservation.usd
        actual = q6(Decimal(str(getattr(resp, "cost_usd", 0.0))))
        self.cost_usd = q6(self.cost_usd + actual)
        self.tokens_in += int(getattr(resp, "tokens_in", 0))
        self.cache_read_tokens += int(getattr(resp, "cache_read", 0))
        self.tokens_out += int(getattr(resp, "tokens_out", 0))
        self.llm_calls += 1

    def release(self, reservation: Reservation) -> None:
        """Give a reservation back after a failure. Idempotent."""
        if not reservation.released:
            self._held -= reservation.usd
            reservation.released = True

    # -- other charges ---------------------------------------------------------
    def charge_tool_call(self, count: int = 1) -> None:
        # In reserve mode (entered when a cap was hit) the run may spend `reserve_tool_calls` MORE calls,
        # so it can still stage and submit the review that explains why it stopped. enter_reserve_mode()
        # always promised this; until 29 Nov nothing granted the reserve, so it changed nothing.
        limit = self.limits.max_tool_calls + (self.reserve_tool_calls if self.reserve_mode else 0)
        if self.tool_calls + count > limit:
            self._exhaust("tool_calls")
            raise BudgetExhausted("tool_calls")
        self.tool_calls += count

    def charge_step(self) -> None:
        self._steps += 1

    def charge_comments(self, count: int) -> None:
        self.comments += count

    def charge_push(self) -> None:
        self.pushes += 1

    def charge_sandbox(self, seconds: float) -> None:
        self.sandbox_s += float(seconds)
        if self.sandbox_s > self.limits.max_sandbox_s:
            self._exhaust("sandbox_s")
            raise BudgetExhausted("sandbox_s")

    def enter_reserve_mode(self) -> None:
        """SUMMARIZE draws on a small reserve so a run can always explain itself."""
        self.reserve_mode = True

    def mark_exhausted(self, cap: str) -> None:
        self._exhaust(cap)

    @property
    def exhausted(self) -> bool:
        return bool(self.exhausted_caps)

    def _exhaust(self, cap: str) -> None:
        if cap not in self.exhausted_caps:
            self.exhausted_caps.append(cap)

    # -- guards used by tests and by the dispatcher ----------------------------
    def _inc(self, amount: Decimal) -> None:
        """Monotonicity guard: spend may never decrease."""
        if amount < 0:
            raise InvariantViolation("budget_decrease")
        self.cost_usd = q6(self.cost_usd + amount)


__all__ = ["Budget", "Reservation", "q6"]
