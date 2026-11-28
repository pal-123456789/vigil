"""A deterministic provider for the keyless path.

When a replay has no recording, the honest options are to fail loudly or to answer without a model.
This answers without a model: it returns a well-formed, EMPTY result that says what it is.

It returns the same :class:`~vigil.llm.types.LLMResponse` the gateway expects, and sets
``provider="offline"`` and ``model="offline/deterministic"``. That matters twice over:

* a caller can tell "the model found nothing" from "no model was consulted", which are very
  different statements about a pull request;
* it was originally a separate dataclass, which meant the gateway read ``.provider`` on an object
  that had no such field and the run degraded with an ``AttributeError`` instead of a reason. One
  type, one contract.
"""

from __future__ import annotations

from typing import Any

from vigil.llm.types import LLMResponse

#: The model name an offline answer reports, so a reader can never mistake it for a live call.
OFFLINE_MODEL = "offline/deterministic"


class OfflineProvider:
    """Answers deterministically, and never claims to be a model."""

    name = OFFLINE_MODEL
    is_live = False

    def __init__(self, *, default_structured: dict[str, Any] | None = None) -> None:
        self.calls = 0
        self._default = dict(default_structured or {})

    async def complete(self, req: Any, *, cancel: Any = None) -> LLMResponse:
        """Return an empty, clearly-labelled answer. Honours the kill switch like any provider."""
        if cancel is not None:
            check = getattr(cancel, "check", None)
            if callable(check):
                check()
        self.calls += 1
        # `req` is the provider-shaped mapping the gateway builds, or any object with these fields.
        purpose = _field(req, "purpose") or ""
        return LLMResponse(
            text="",
            model=OFFLINE_MODEL,
            provider="offline",
            tokens_in=0,
            tokens_out=0,
            cache_read=0,
            cache_write=0,
            thinking_tokens=0,
            cost_usd=0.0,
            latency_ms=0,
            stop_reason="stop",
            request_id=f"offline-{self.calls}-{purpose}",
            raw={"structured": dict(self._default)},
        )


def _field(req: Any, name: str) -> Any:
    """Read a field from either a mapping or an object."""
    if isinstance(req, dict):
        return req.get(name)
    return getattr(req, name, None)


__all__ = ["OFFLINE_MODEL", "OfflineProvider"]
