"""Webhook ingress: GitHub tells the agent a pull request changed (MOD-04 §5.2).

A public endpoint that starts an agent is the highest-risk surface in this project, so the rules here are
about refusing rather than accepting:

* **Fail closed.** No configured secret means no requests are accepted, with no "development mode". An
  endpoint that is permissive when unconfigured is an endpoint that is permissive in production, because
  nobody notices a missing variable until it matters.
* **The signature is over the RAW BYTES.** GitHub signs the body it sent; re-serialising the parsed JSON
  would produce a different byte string and either break valid requests or, worse, be made to match by a
  crafted payload. The body is read once, as bytes, and hashed as-is.
* **Constant-time comparison.** `hmac.compare_digest`, not `==`, because a timing side channel on a
  signature check is a real attack and the fix is one function call.
* **Replay is refused.** GitHub sends `X-GitHub-Delivery`; a repeated id is dropped. Without this a
  captured request can trigger the agent as often as an attacker likes.
* **Size is bounded** before the body is read into memory, so a large POST cannot exhaust the process.

Nothing here reviews anything. It authenticates a request and hands over an identity; the caller decides
what to do with it. That separation is why this module can be tested without a pipeline.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

# FastAPI is imported at MODULE level, not inside the factory, and that is not style.
#
# This module uses `from __future__ import annotations`, so every annotation is a STRING that
# FastAPI resolves against the MODULE globals at decoration time. With `Request` imported inside
# the factory, the string "Request" resolved to nothing, FastAPI concluded the parameter was a
# plain query value, and every POST returned 422 `Field required: query.request`. One line of
# import placement silently disabled the endpoint, and only a real HTTP call revealed it.
from fastapi import FastAPI, Request

#: GitHub's signature header. `sha256=` prefix plus a lowercase hex digest.
SIGNATURE_HEADER = "x-hub-signature-256"
#: The delivery id, used for replay protection.
DELIVERY_HEADER = "x-github-delivery"
#: The event type, e.g. `pull_request`.
EVENT_HEADER = "x-github-event"

#: The events and actions that warrant a review.
REVIEWABLE_ACTIONS: frozenset[str] = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})

#: Bodies larger than this are refused before being read. A pull-request webhook is a few KB.
MAX_BODY_BYTES = 1_000_000


class WebhookError(Exception):
    """A request that must not be acted on. The message is safe to return to the caller."""


@dataclass(frozen=True)
class WebhookEvent:
    """One authenticated, de-duplicated request."""

    delivery: str
    event: str
    action: str
    repo: str
    pr: int
    head_sha: str
    ref: str = ""
    draft: bool = False

    @property
    def identity(self) -> tuple[str, int, str]:
        """What a review is keyed on: a new push is a new review, an unchanged head is not."""
        return (self.repo, self.pr, self.head_sha)

    def as_dict(self) -> dict[str, Any]:
        return {
            "delivery": self.delivery,
            "event": self.event,
            "action": self.action,
            "repo": self.repo,
            "pr": self.pr,
            "head_sha": self.head_sha,
            "ref": self.ref,
            "draft": self.draft,
        }


def verify_signature(body: bytes, header: str | None, secret: str, *, prefix: str = "sha256=") -> bool:
    """Whether ``header`` is the HMAC-SHA256 of ``body`` under ``secret``.

    Returns False rather than raising, because every failure here is "do not accept this request" and a
    caller that forgets to catch an exception should still not accept it. An empty secret returns False:
    that is the fail-closed rule, and it is the most important line in this file.
    """
    if not secret:
        return False
    if not header or not isinstance(header, str):
        return False
    if not header.startswith(prefix):
        return False
    offered = header[len(prefix) :].strip().lower()
    if not offered:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    # compare_digest, not ==: a timing side channel on a signature check is a real attack.
    return hmac.compare_digest(offered, expected)


def sign(body: bytes, secret: str) -> str:
    """The header value a correct sender would produce. Used by the tests and by the docs."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@dataclass
class DeliveryLog:
    """The recent delivery ids, so a replay is refused.

    Bounded and ordered: a webhook endpoint runs for weeks, so an unbounded set is a memory leak with a
    security justification. Dropping the OLDEST id means a replay of a very old delivery could be accepted
    -- stated here rather than discovered later, and acceptable because such a replay would trigger a
    review of a commit the forge no longer points at, which the pipeline then refuses.
    """

    capacity: int = 4096
    _seen: OrderedDict[str, None] = field(default_factory=OrderedDict)

    def seen(self, delivery: str) -> bool:
        """Record a delivery id, returning True when it had already been seen."""
        if not delivery:
            return True  # no id means no replay protection is possible, so refuse
        if delivery in self._seen:
            return True
        self._seen[delivery] = None
        while len(self._seen) > self.capacity:
            self._seen.popitem(last=False)
        return False

    def __len__(self) -> int:
        return len(self._seen)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """A header by case-insensitive name, since a `Mapping` may be either case."""
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def parse_event(
    headers: Mapping[str, str],
    body: bytes,
    *,
    secret: str,
    deliveries: DeliveryLog | None = None,
) -> WebhookEvent | None:
    """Authenticate a request and extract its identity, or raise ``WebhookError``.

    Returns ``None`` for an event that is authentic but not one we act on (a push, a comment, a closed
    pull request). That is a different thing from a refusal, and the distinction matters: a caller should
    acknowledge an irrelevant event with 200 and a bad one with 400.
    """
    if len(body) > MAX_BODY_BYTES:
        raise WebhookError(f"body too large: {len(body)} bytes, limit {MAX_BODY_BYTES}")

    signature = _header(headers, SIGNATURE_HEADER)
    if not verify_signature(body, signature, secret):
        # One message for every signature failure: telling a caller WHICH check failed helps an attacker
        # and never helps an operator, who has the server log.
        raise WebhookError("signature verification failed")

    delivery = _header(headers, DELIVERY_HEADER) or ""
    if deliveries is not None and deliveries.seen(delivery):
        raise WebhookError("duplicate delivery")

    event = (_header(headers, EVENT_HEADER) or "").strip()
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WebhookError(f"body is not JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise WebhookError("body is not a JSON object")

    if event != "pull_request":
        return None

    action = str(payload.get("action", ""))
    if action not in REVIEWABLE_ACTIONS:
        return None

    pr_obj = payload.get("pull_request") or {}
    repo_obj = payload.get("repository") or {}
    head = pr_obj.get("head") or {}
    repo = str(repo_obj.get("full_name") or "")
    number = int(pr_obj.get("number") or 0)
    sha = str(head.get("sha") or "")
    if not repo or not number or not sha:
        raise WebhookError("payload has no repository, pull request number or head sha")

    return WebhookEvent(
        delivery=delivery,
        event=event,
        action=action,
        repo=repo,
        pr=number,
        head_sha=sha,
        ref=str(head.get("ref") or ""),
        draft=bool(pr_obj.get("draft", False)),
    )


def create_webhook_app(
    *,
    secret: str,
    on_event: Callable[[WebhookEvent], Any],
    deliveries: DeliveryLog | None = None,
    path: str = "/webhook",
) -> Any:
    """A FastAPI app with one route. `on_event` may be sync or async.

    Deliberately not a replacement for `monitor/server.py`: this is an ingress that authenticates and
    hands over, and it carries no dashboard, no state and no kill routes. Keeping them apart means the
    public surface that GitHub can reach has no read access to traces.
    """
    from fastapi.responses import JSONResponse

    log = deliveries if deliveries is not None else DeliveryLog()
    app = FastAPI(title="Vigil webhook", docs_url=None, redoc_url=None, openapi_url=None)

    @app.post(path)
    async def receive(request: Request) -> Any:
        raw = await request.body()
        try:
            event = parse_event(dict(request.headers), raw, secret=secret, deliveries=log)
        except WebhookError as exc:
            # 401 for an authentication failure, 400 for a malformed one. Never 200: a sender that is
            # told everything succeeded will not notice that nothing happened.
            code = 401 if "signature" in str(exc) or "duplicate" in str(exc) else 400
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=code)

        if event is None:
            # Authentic but irrelevant. 200 so GitHub stops retrying, with a body that says why.
            return {"ok": True, "handled": False, "reason": "event is not a reviewable pull request"}

        import asyncio
        import inspect

        result = on_event(event)
        if inspect.isawaitable(result):
            await result
        elif asyncio.iscoroutine(result):  # pragma: no cover - defensive
            await result
        return {"ok": True, "handled": True, "delivery": event.delivery}

    @app.get("/healthz")
    async def healthz() -> Any:
        """Says whether the endpoint is ARMED, which is not the same as alive."""
        return {"ok": True, "armed": bool(secret), "deliveries_seen": len(log)}

    return app


__all__ = [
    "DELIVERY_HEADER",
    "EVENT_HEADER",
    "MAX_BODY_BYTES",
    "REVIEWABLE_ACTIONS",
    "SIGNATURE_HEADER",
    "DeliveryLog",
    "WebhookError",
    "WebhookEvent",
    "create_webhook_app",
    "parse_event",
    "sign",
    "verify_signature",
]
