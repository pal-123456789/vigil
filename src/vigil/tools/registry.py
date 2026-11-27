"""The tool registry (MOD-01 §4.2).

A tool is a :class:`~vigil.models.ToolSpec` (its declared capability, blast radius and allowed
phases) paired with an async handler. The registry is the *only* place a handler can be reached
from, and the dispatcher refuses anything the registry does not know -- so "unregistered tool" is a
DENY, never an exception that escapes as a crash.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vigil.errors import InvariantViolation
from vigil.models import ToolSpec
from vigil.util.canon import canon, sha256_hex


@dataclass(frozen=True)
class ToolEntry:
    """A registered tool: its spec plus the callable that performs it."""

    spec: ToolSpec
    handler: Any


class ToolRegistry:
    """Register tools, then freeze. Registration after ``freeze()`` is a bug, not a feature."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolEntry] = {}
        self._frozen = False

    # -- registration ----------------------------------------------------------
    def register(self, spec: ToolSpec, handler: Any) -> None:
        if self._frozen:
            raise InvariantViolation("registry", "register() after freeze()")
        if spec.name in self._tools:
            raise InvariantViolation("registry", f"duplicate tool {spec.name}")
        if not spec.allowed_phases:
            raise InvariantViolation("registry", f"{spec.name} allows no phase")
        self._tools[spec.name] = ToolEntry(spec=spec, handler=handler)

    def freeze(self) -> None:
        self._frozen = True

    @property
    def frozen(self) -> bool:
        return self._frozen

    # -- lookup ----------------------------------------------------------------
    def get(self, name: str) -> ToolEntry | None:
        return self._tools.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def specs(self) -> list[ToolSpec]:
        """Every spec, name-sorted. Feeds MOD-10's fuzz test and the AGENT.md tool table."""
        return [e.spec for e in sorted(self._tools.values(), key=lambda e: e.spec.name)]

    def names(self) -> list[str]:
        return sorted(self._tools)

    def table(self) -> list[dict[str, Any]]:
        """A doc-ready table: name, capability, blast, reversible, idempotent, phases, owner."""
        return [
            {
                "name": s.name,
                "capability": s.capability,
                "blast": s.blast,
                "reversible": s.reversible,
                "idempotent": s.idempotent,
                "allowed_phases": sorted(s.allowed_phases),
                "owner_module": s.owner_module,
                "effect": s.effect,
            }
            for s in self.specs()
        ]

    def digest(self) -> str:
        """A stable digest of the whole tool surface, for the run_start event."""
        return sha256_hex(canon(self.table()))


__all__ = ["ToolEntry", "ToolRegistry"]
