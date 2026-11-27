"""A deterministic provider for the keyless path.

When a replay has no recording, the honest options are to fail loudly or to answer without a model.
This answers without a model: it returns a well-formed, empty result that says what it is. That
keeps the offline path runnable end to end while never pretending a model was consulted -- the
`model` field it reports makes the difference visible in the trace.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: The model name an offline answer reports, so a reader can never mistake it for a live call.
OFFLINE_MODEL = "offline/deterministic"


@dataclass
class OfflineResponse:
    """The shape the gateway expects, filled in without a provider."""

    text: str = ""
    structured: dict[str, Any] = field(default_factory=dict)
    model: str = OFFLINE_MODEL
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    stop_reason: str = "offline"
    request_id: str = "offline"


class OfflineProvider:
    """Answers deterministically, and never claims to be a model."""

    name = OFFLINE_MODEL
    is_live = False

    def __init__(self, *, default_structured: dict[str, Any] | None = None) -> None:
        self.calls = 0
        self._default = dict(default_structured or {})

    async def complete(self, req: Any, *, cancel: Any = None) -> OfflineResponse:
        if cancel is not None:
            # The kill switch is honoured even on the keyless path.
            check = getattr(cancel, "check", None)
            if callable(check):
                check()
        self.calls += 1
        purpose = getattr(req, "purpose", "") or ""
        return OfflineResponse(
            text="",
            structured=dict(self._default),
            model=OFFLINE_MODEL,
            stop_reason="offline",
            request_id=f"offline-{self.calls}-{purpose}",
        )


__all__ = ["OFFLINE_MODEL", "OfflineProvider", "OfflineResponse"]
