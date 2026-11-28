"""Webhook ingress tests (MOD-04 §5.2).

A public endpoint that starts an agent is the highest-risk surface in this project, so the tests are
weighted towards REFUSAL. The failure that matters is not "it missed a review" — it is "an unauthenticated
stranger made it act".

Every test here is one someone could plausibly get wrong: signing the re-serialised JSON instead of the
raw bytes, comparing signatures with `==`, forgetting that an empty secret must fail closed, and leaving
the endpoint open to replay.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from vigil.trigger.webhook import (
    MAX_BODY_BYTES,
    DeliveryLog,
    WebhookError,
    create_webhook_app,
    parse_event,
    sign,
    verify_signature,
)

SECRET = "s3cret-webhook-value"


def _payload(*, action: str = "opened", draft: bool = False, repo: str = "acme/api", pr: int = 7) -> bytes:
    return json.dumps(
        {
            "action": action,
            "pull_request": {
                "number": pr,
                "draft": draft,
                "head": {"sha": "a" * 40, "ref": "feature/x"},
            },
            "repository": {"full_name": repo},
        }
    ).encode("utf-8")


def _headers(
    body: bytes,
    *,
    secret: str = SECRET,
    delivery: str = "d-1",
    event: str = "pull_request",
    signature: str | None = None,
) -> dict[str, str]:
    return {
        "x-hub-signature-256": signature if signature is not None else sign(body, secret),
        "x-github-delivery": delivery,
        "x-github-event": event,
        "content-type": "application/json",
    }


# --------------------------------------------------------------------------- #
# the signature
# --------------------------------------------------------------------------- #
def test_a_correct_signature_verifies() -> None:
    body = b'{"a":1}'
    assert verify_signature(body, sign(body, SECRET), SECRET) is True


def test_an_empty_secret_fails_closed() -> None:
    """The most important line in the module: no secret means NO requests, with no development mode."""
    body = b'{"a":1}'
    assert verify_signature(body, sign(body, ""), "") is False
    # and a signature computed with the empty secret must not rescue it
    assert verify_signature(body, sign(body, ""), "") is False


def test_a_missing_or_malformed_header_is_refused() -> None:
    body = b'{"a":1}'
    for header in (None, "", "sha256=", "deadbeef", "sha1=abc", "sha256=nothex"):
        assert verify_signature(body, header, SECRET) is False, header


def test_a_signature_over_different_bytes_is_refused() -> None:
    """The signature is over the RAW BODY. Re-serialising the parsed JSON changes the bytes, so a
    correct implementation must reject a signature computed over the re-serialised form.

    The body below is COMPACT on purpose: `json.dumps` re-serialises it WITH spaces, so the two byte
    strings really differ. My first version used already-spaced JSON, which `json.dumps` reproduces
    exactly -- the assertion `reserialised != body` failed and told me the premise was wrong, not the
    code. A test whose premise does not hold proves nothing about the thing it names.
    """
    body = b'{"a":1,"b":2}'
    reserialised = json.dumps(json.loads(body)).encode()
    assert reserialised != body, "the premise requires the bytes to actually differ"
    assert verify_signature(body, sign(reserialised, SECRET), SECRET) is False
    # and the RAW bytes do verify, which is the property being protected
    assert verify_signature(body, sign(body, SECRET), SECRET) is True


def test_the_comparison_is_constant_time() -> None:
    """`hmac.compare_digest` rather than `==`. Checked by source, because a timing assertion is flaky
    and the property that matters is which function is used."""
    import inspect

    from vigil.trigger import webhook

    source = inspect.getsource(webhook.verify_signature)
    assert "compare_digest" in source
    assert "offered ==" not in source and "expected ==" not in source


def test_a_wrong_signature_is_refused() -> None:
    body = b'{"a":1}'
    assert verify_signature(body, sign(body, "other-secret"), SECRET) is False


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #
def test_a_valid_pull_request_event_parses() -> None:
    body = _payload()
    event = parse_event(_headers(body), body, secret=SECRET)
    assert event is not None
    assert event.repo == "acme/api" and event.pr == 7 and event.head_sha == "a" * 40
    assert event.action == "opened"
    assert event.identity == ("acme/api", 7, "a" * 40)


@pytest.mark.parametrize("action", ["opened", "synchronize", "reopened", "ready_for_review"])
def test_every_reviewable_action_parses(action: str) -> None:
    body = _payload(action=action)
    assert parse_event(_headers(body), body, secret=SECRET) is not None


@pytest.mark.parametrize("action", ["closed", "labeled", "edited", "assigned"])
def test_an_unreviewable_action_is_acknowledged_but_not_handled(action: str) -> None:
    """None, not an error: authentic but irrelevant is a 200, so GitHub stops retrying."""
    body = _payload(action=action)
    assert parse_event(_headers(body), body, secret=SECRET) is None


def test_a_non_pull_request_event_is_not_handled() -> None:
    body = _payload()
    assert parse_event(_headers(body, event="push"), body, secret=SECRET) is None


def test_a_bad_signature_raises() -> None:
    body = _payload()
    with pytest.raises(WebhookError, match="signature verification failed"):
        parse_event(_headers(body, signature="sha256=" + "0" * 64), body, secret=SECRET)


def test_a_payload_without_identity_raises() -> None:
    body = json.dumps({"action": "opened", "pull_request": {}, "repository": {}}).encode()
    with pytest.raises(WebhookError, match="no repository"):
        parse_event(_headers(body), body, secret=SECRET)


def test_a_non_json_body_raises() -> None:
    body = b"not json at all"
    with pytest.raises(WebhookError, match="not JSON"):
        parse_event(_headers(body), body, secret=SECRET)


def test_an_oversized_body_is_refused_before_parsing() -> None:
    body = b"x" * (MAX_BODY_BYTES + 1)
    with pytest.raises(WebhookError, match="too large"):
        parse_event(_headers(body), body, secret=SECRET)


# --------------------------------------------------------------------------- #
# replay
# --------------------------------------------------------------------------- #
def test_a_replayed_delivery_is_refused() -> None:
    """Without this, a captured request triggers the agent as often as an attacker likes."""
    log = DeliveryLog()
    body = _payload()
    assert parse_event(_headers(body, delivery="d-42"), body, secret=SECRET, deliveries=log) is not None
    with pytest.raises(WebhookError, match="duplicate delivery"):
        parse_event(_headers(body, delivery="d-42"), body, secret=SECRET, deliveries=log)


def test_a_different_delivery_id_is_accepted() -> None:
    log = DeliveryLog()
    body = _payload()
    assert parse_event(_headers(body, delivery="d-1"), body, secret=SECRET, deliveries=log) is not None
    assert parse_event(_headers(body, delivery="d-2"), body, secret=SECRET, deliveries=log) is not None


def test_a_missing_delivery_id_is_refused() -> None:
    """No id means no replay protection, so it must not be accepted."""
    log = DeliveryLog()
    body = _payload()
    headers = _headers(body)
    del headers["x-github-delivery"]
    with pytest.raises(WebhookError, match="duplicate delivery"):
        parse_event(headers, body, secret=SECRET, deliveries=log)


def test_the_delivery_log_is_bounded() -> None:
    """A webhook endpoint runs for weeks; an unbounded set is a memory leak with a security excuse."""
    log = DeliveryLog(capacity=3)
    for i in range(10):
        log.seen(f"d-{i}")
    assert len(log) == 3
    # the OLDEST were dropped, which is the documented trade
    assert log.seen("d-9") is True
    assert log.seen("d-0") is False


# --------------------------------------------------------------------------- #
# the HTTP surface
# --------------------------------------------------------------------------- #
def test_the_http_app_refuses_a_bad_signature() -> None:
    """Driven in one process: a separate server would be correct but slow, and this project has already
    learned that a spawned server proves less than an in-process one."""
    from fastapi.testclient import TestClient

    handled: list[object] = []
    app = create_webhook_app(secret=SECRET, on_event=handled.append)
    client = TestClient(app)

    body = _payload()
    response = client.post(
        "/webhook", content=body, headers={**_headers(body), "x-hub-signature-256": "sha256=" + "0" * 64}
    )
    assert response.status_code == 401
    assert response.json()["ok"] is False
    assert handled == [], "an unauthenticated request must not reach the handler"


def test_the_http_app_accepts_a_valid_request() -> None:
    from fastapi.testclient import TestClient

    handled: list[object] = []
    app = create_webhook_app(secret=SECRET, on_event=handled.append)
    client = TestClient(app)

    body = _payload()
    response = client.post("/webhook", content=body, headers=_headers(body))
    assert response.status_code == 200
    assert response.json()["handled"] is True
    assert len(handled) == 1


def test_the_http_app_answers_200_for_an_irrelevant_event() -> None:
    """A 4xx would make GitHub retry an event that will never be handled."""
    from fastapi.testclient import TestClient

    handled: list[object] = []
    client = TestClient(create_webhook_app(secret=SECRET, on_event=handled.append))
    body = _payload(action="closed")
    response = client.post("/webhook", content=body, headers=_headers(body))
    assert response.status_code == 200
    assert response.json()["handled"] is False
    assert handled == []


def test_the_http_app_with_no_secret_refuses_everything() -> None:
    from fastapi.testclient import TestClient

    handled: list[object] = []
    client = TestClient(create_webhook_app(secret="", on_event=handled.append))
    body = _payload()
    response = client.post("/webhook", content=body, headers=_headers(body, secret=""))
    assert response.status_code == 401
    assert handled == []


def test_healthz_reports_whether_the_endpoint_is_ARMED() -> None:
    """ "Alive" and "armed" are different, and an endpoint that reports ready while refusing every
    request would be misleading."""
    from fastapi.testclient import TestClient

    armed = TestClient(create_webhook_app(secret=SECRET, on_event=lambda e: None)).get("/healthz")
    disarmed = TestClient(create_webhook_app(secret="", on_event=lambda e: None)).get("/healthz")
    assert armed.json()["armed"] is True
    assert disarmed.json()["armed"] is False


def test_the_http_app_supports_an_async_handler() -> None:
    from fastapi.testclient import TestClient

    handled: list[object] = []

    async def on_event(event: object) -> None:
        handled.append(event)

    client = TestClient(create_webhook_app(secret=SECRET, on_event=on_event))
    body = _payload()
    assert client.post("/webhook", content=body, headers=_headers(body)).status_code == 200
    assert len(handled) == 1


def test_a_secret_is_never_echoed_in_a_response() -> None:
    """A response body is the easiest place to leak the thing that authenticates everything."""
    from fastapi.testclient import TestClient

    client = TestClient(create_webhook_app(secret=SECRET, on_event=lambda e: None))
    body = _payload()
    for headers in (_headers(body), {**_headers(body), "x-hub-signature-256": "sha256=" + "1" * 64}):
        text = client.post("/webhook", content=body, headers=headers).text
        assert SECRET not in text
        assert hashlib.sha256(SECRET.encode()).hexdigest() not in text
