"""The shapes that cross the model boundary (MOD-02 §4).

Named here rather than inline so the gateway, every provider and the cassettes all agree on one
definition. A field added in one place and forgotten in another is how a trace ends up claiming a
model was consulted when it was not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

#: What a call is for. Routing, prompts and the cost meter are all keyed on this, so it is a closed
#: set: an unknown purpose cannot silently get the default model and the default prompt.
Purpose = Literal["plan", "analyze", "critique", "diagnose", "classify", "summarize", "question", "repair"]

#: How a call ended. Every terminal attempt records exactly one of these (MOD-02 X3).
LLMStatus = Literal["ok", "refusal", "schema_error", "cancelled", "error", "cassette_miss", "budget_clamped"]

#: Which implementation served the call. Recorded so a reader can tell a real answer from a replay.
Provider = str  # "adaption" | "cassette" | "offline" | a test fake


@dataclass(frozen=True)
class Message:
    """One rendered message."""

    role: Literal["system", "user", "assistant"]
    content: str


@dataclass
class LLMRequest:
    """A request to the gateway.

    ``purpose`` and ``schema`` are the routing inputs; ``messages`` is what was actually rendered.
    Deliberately no request id or timestamp: neither may influence a cassette key, and the key is
    derived from this object's content.
    """

    purpose: Purpose
    messages: list[Message] = field(default_factory=list)
    schema_id: str | None = None
    model: str = ""
    temperature: float = 0.0
    max_tokens: int = 0
    #: Present for this provider's capability reporting; 0 means "this provider has none".
    cache_breakpoints: int = 0

    def render(self) -> str:
        """The exact text that will be sent, for the cassette key and for the trace digest."""
        return "\n\n".join(f"[{m.role}]\n{m.content}" for m in self.messages)


@dataclass
class LLMResponse:
    """A response, with the meter fields the trace needs.

    ``model`` is the model that ACTUALLY served the call, which is not always the one requested: a
    cassette replays a different model's answer, and the offline provider served none at all. Saying
    so is the point.
    """

    text: str = ""
    model: str = ""
    provider: Provider = "offline"
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    stop_reason: str = ""
    request_id: str = ""
    repaired: bool = False
    #: Set when a capability was lost for this call, e.g. "prompt_cache".
    degraded_why: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderCaps:
    """What a provider can do. Read by routing so a capability is never assumed."""

    name: str
    structured_output: bool = True
    prompt_cache: bool = False
    #: True when a call costs money, which decides whether the budget must bind.
    metered: bool = True
    max_output_tokens: int = 16_000
    is_live: bool = False


#: The provider a keyless run uses. Its capabilities are deliberately minimal and honest.
OFFLINE_CAPS = ProviderCaps(
    name="offline",
    structured_output=True,
    prompt_cache=False,
    metered=False,
    max_output_tokens=0,
    is_live=False,
)


__all__ = [
    "OFFLINE_CAPS",
    "LLMRequest",
    "LLMResponse",
    "LLMStatus",
    "Message",
    "Provider",
    "ProviderCaps",
    "Purpose",
]
