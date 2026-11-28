"""An OpenAI-compatible chat provider (MOD-02 §12.R).

The live provider for this project is Adaption, which speaks the OpenAI ``chat/completions`` shape.
Writing one client against that shape means the judge path J2 works with *any* compatible endpoint,
not only this one -- which is what the brief asks for when it says a judge may bring their own key.

Three behaviours here are measured facts about the provider, not guesses, and each one is a trap
that has to be handled in the client rather than in the prompt:

* **The structured answer arrives as a JSON *string* in ``message.content``.** There is no separate
  structured field, so a reader must be able to tell that string apart from prose.
* **``reasoning_content`` is present in the response.** It is the model's chain of thought. It must
  never be serialised into a response, a trace or a review: the contract forbids storing prompt or
  response text, and a reasoning trace is exactly that.
* **``max_output_tokens == max_input_tokens`` in the API's metadata.** That is untrusted: it is not
  a usable output cap, so the route table's own 2k-16k caps are what bind.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import httpx

from vigil.errors import PermanentError, RateLimited, TransientError
from vigil.llm.types import LLMResponse, ProviderCaps

#: What this client can do. No prompt caching: the provider has none.
ADAPTION_CAPS = ProviderCaps(
    name="adaption",
    structured_output=True,
    prompt_cache=False,
    metered=True,
    max_output_tokens=16_000,
    is_live=True,
)

#: Mapping from the provider's ``finish_reason`` to this project's ``stop_reason`` vocabulary.
#: The canonical table lives in MOD-02 §12.R; an unknown value is mapped to ``unknown`` rather than
#: being passed through, so a new provider value cannot silently look like success.
FINISH_REASON_MAP: dict[str, str] = {
    "stop": "stop",
    "length": "max_tokens",
    "content_filter": "refusal",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
}

#: A deliberately small default price so an unknown model still has a binding cap (MOD-02 D5).
DEFAULT_PRICE_PER_1K = 0.002


def load_key(path: Path | None = None) -> str | None:
    """The provider key: the environment first, then the mode-600 key file.

    Returns ``None`` when there is none, which is the normal case for a keyless run. The value is
    never logged, printed or put in a trace.
    """
    env = os.environ.get("ADAPTION_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if env:
        return env.strip()
    p = path or Path.home() / ".config" / "vigil" / "adaption.key"
    if not p.exists():
        return None
    mode = p.stat().st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f"{p} is mode {mode:o}; refusing a group/world-readable key")
    return p.read_text(encoding="utf-8").strip() or None


def base_url(explicit: str | None = None) -> str:
    """The endpoint. The production host is the default: the non-prod host returns 503."""
    return (
        explicit or os.environ.get("ADAPTION_BASE_URL") or "https://api.prod.adaptionlabs.ai/api/v1"
    ).rstrip("/")


def _field(obj: Any, name: str) -> Any:
    """Read a field from an object or a mapping, so both shapes work."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


class OpenAICompatProvider:
    """A chat-completions client, with provider quirks handled in one place."""

    caps = ADAPTION_CAPS

    def __init__(
        self,
        *,
        api_key: str | None = None,
        url: str | None = None,
        timeout_s: float = 120.0,
        client: httpx.AsyncClient | None = None,
        price_per_1k: float = DEFAULT_PRICE_PER_1K,
    ) -> None:
        self._key = api_key if api_key is not None else load_key()
        self.url = base_url(url)
        self.timeout_s = timeout_s
        self._client = client
        self.price_per_1k = price_per_1k
        self.name = self.caps.name

    @property
    def configured(self) -> bool:
        """True when a key is present. A keyless run never reaches this class."""
        return bool(self._key)

    def _headers(self) -> dict[str, str]:
        if not self._key:
            raise PermanentError("llm", 401, "no provider key configured")
        return {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }

    async def complete(self, req: Any, *, cancel: Any = None) -> LLMResponse:
        """One call. ``req`` is the :class:`LLMRequest` the gateway builds."""
        body = self._body(req)
        t0 = time.monotonic_ns()
        client = self._client
        owns = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=self.timeout_s)
        try:
            resp = await client.post(f"{self.url}/chat/completions", headers=self._headers(), json=body)
        finally:
            if owns:
                await client.aclose()
        latency_ms = (time.monotonic_ns() - t0) // 1_000_000
        self._raise_for_status(resp)
        return self._parse(resp, latency_ms=latency_ms)

    def _body(self, req: Any, *, model: str = "", max_tokens: int | None = None) -> dict[str, Any]:
        """The request body. ``reasoning`` is never requested, and never echoed back.

        Reads the request by ATTRIBUTE, because the gateway hands over an :class:`LLMRequest` object
        (`_provider_call(self, model, req: LLMRequest, max_tokens, cancel)`). Subscripting it raised
        `TypeError: 'LLMRequest' object is not subscriptable`, which is what a client written against
        an imagined contract does. `_field` also accepts a mapping, so a dict still works.
        """
        chosen = model or _field(req, "model") or ""
        limit = max_tokens or int(_field(req, "max_tokens") or 4_000)
        messages = _field(req, "messages") or []
        body: dict[str, Any] = {
            "model": chosen,
            "messages": [
                m if isinstance(m, dict) else {"role": _field(m, "role"), "content": _field(m, "content")}
                for m in messages
            ],
            "temperature": float(_field(req, "temperature") or 0.0),
            "max_tokens": int(limit),
        }
        schema_id = _field(req, "schema_id")
        if schema_id:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": str(schema_id).replace(".", "_"),
                    "strict": True,
                    "schema": {"type": "object"},
                },
            }
        return body

    @staticmethod
    def _raise_for_status(resp: httpx.Response) -> None:
        if resp.status_code < 400:
            return
        if resp.status_code in (408, 409, 425, 429, 500, 502, 503, 504):
            retry_after = None
            header = resp.headers.get("retry-after")
            if header and header.isdigit():
                retry_after = float(header)
            if resp.status_code == 429:
                raise RateLimited("llm", primary=True, retry_after_s=retry_after)
            raise TransientError(
                "llm", resp.status_code, f"provider {resp.status_code}", retry_after=retry_after
            )
        raise PermanentError("llm", resp.status_code, f"provider {resp.status_code}")

    def _parse(self, resp: httpx.Response, *, latency_ms: int) -> LLMResponse:
        try:
            payload = resp.json()
        except ValueError as exc:
            raise TransientError("llm", resp.status_code, "provider returned non-JSON") from exc

        choices = payload.get("choices") or []
        choice = choices[0] if choices else {}
        message = choice.get("message") or {}
        # The structured answer is a JSON STRING in `content`. `reasoning_content` is deliberately
        # dropped here and never returned, so it cannot reach a trace or a review.
        text = message.get("content") or ""
        raw_finish = choice.get("finish_reason")
        stop_reason = FINISH_REASON_MAP.get(str(raw_finish), "unknown")

        usage = payload.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        served = str(payload.get("model") or "")

        return LLMResponse(
            text=text if isinstance(text, str) else str(text),
            model=served,
            provider=self.caps.name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cache_read=int(usage.get("prompt_tokens_details", {}).get("cached_tokens") or 0),
            cache_write=0,
            cost_usd=round((tokens_in + tokens_out) / 1000 * self.price_per_1k, 6),
            latency_ms=latency_ms,
            stop_reason=stop_reason,
            request_id=str(payload.get("id") or ""),
            raw={"finish_reason": raw_finish} if raw_finish else {},
        )


def build_provider(
    *, settings: Any = None, mode: str = "offline", cassette: Any = None
) -> tuple[Any, Any, Any]:
    """Pick the provider for a mode. Returns ``(provider, caps, cassette)``.

    The order is deliberate and is the whole point of the keyless story:

    * ``offline``  -- never touches the network, never needs a key.
    * ``replay``   -- reads cassettes; a miss is loud rather than a hidden live call.
    * ``live``     -- the real endpoint, and the only mode that can spend money.
    """
    from vigil.llm.offline import OfflineProvider
    from vigil.llm.types import OFFLINE_CAPS

    if mode == "offline":
        provider = OfflineProvider()
        return provider, OFFLINE_CAPS, None
    if mode == "live":
        provider = OpenAICompatProvider()
        if not provider.configured:
            raise PermanentError("llm", 401, "live mode needs ADAPTION_API_KEY")
        return provider, provider.caps, cassette
    # replay
    provider = OfflineProvider()
    return provider, OFFLINE_CAPS, cassette


__all__ = [
    "ADAPTION_CAPS",
    "DEFAULT_PRICE_PER_1K",
    "FINISH_REASON_MAP",
    "OpenAICompatProvider",
    "base_url",
    "build_provider",
    "load_key",
]
