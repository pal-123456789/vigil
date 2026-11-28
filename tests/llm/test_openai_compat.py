"""The live provider: ``llm/openai_compat.py`` had no test at all (handoff §5, "five modules").

It is also the file a live run depends on, so each test below is a behaviour that, if wrong, shows up as a
failed or unkillable live run rather than as a failed test: network errors that bypassed the retry loop,
an in-flight call that a kill could not abort, and a parser that crashed on a field a provider sent as null.

No test touches the network: every request goes through an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from vigil.cancel import CancelToken
from vigil.errors import Cancelled, PermanentError, RateLimited, TransientError
from vigil.llm.gateway import LLMGateway, RouteTable
from vigil.llm.openai_compat import (
    FINISH_REASON_MAP,
    OpenAICompatProvider,
    base_url,
    build_provider,
    load_key,
)
from vigil.llm.types import LLMRequest, Message
from vigil.reliability.retry import RetryPolicy, is_retryable

POLICY = RetryPolicy(attempts=1, base_delay_s=0.0001, max_delay_s=0.0002)


def _provider(handler: Callable[[httpx.Request], Any], **kw: Any) -> OpenAICompatProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatProvider(
        api_key="test-key-not-real", url="https://provider.invalid/api/v1", client=client, **kw
    )


def _ok_payload(**over: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "chatcmpl-1",
        "model": "glm-5.3-flash",
        "choices": [{"message": {"content": '{"findings":[]}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40},
    }
    payload.update(over)
    return payload


def _req(**kw: Any) -> LLMRequest:
    return LLMRequest(
        purpose="analyze",
        model="glm-5.3-flash",
        messages=[Message(role="user", content="review this")],
        schema_id="analyze.v1",
        max_tokens=1000,
        **kw,
    )


def _run(provider: OpenAICompatProvider, req: LLMRequest | None = None) -> Any:
    return asyncio.run(provider.complete(req or _req()))


# --------------------------------------------------------------------------- #
# request shape                                                               #
# --------------------------------------------------------------------------- #
def test_the_request_is_a_chat_completion_with_the_bearer_key_and_never_asks_for_reasoning() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_payload())

    _run(_provider(handler))

    assert seen["url"] == "https://provider.invalid/api/v1/chat/completions"
    assert seen["auth"] == "Bearer test-key-not-real"
    body = seen["body"]
    assert body["model"] == "glm-5.3-flash"
    assert body["messages"] == [{"role": "user", "content": "review this"}]
    assert body["max_tokens"] == 1000
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["name"] == "analyze_v1"
    assert "reasoning" not in json.dumps(body).lower()


def test_a_request_with_no_key_is_refused_before_any_network_call() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_ok_payload())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(api_key="", url="https://provider.invalid", client=client)
    assert provider.configured is False

    with pytest.raises(PermanentError):
        _run(provider)
    assert called is False


# --------------------------------------------------------------------------- #
# response parsing                                                            #
# --------------------------------------------------------------------------- #
def test_a_normal_answer_is_parsed_with_tokens_model_and_a_placeholder_cost() -> None:
    resp = _run(_provider(lambda r: httpx.Response(200, json=_ok_payload()), price_per_1k=0.01))

    assert resp.text == '{"findings":[]}'
    assert resp.stop_reason == "stop"
    assert (resp.tokens_in, resp.tokens_out) == (100, 40)
    assert resp.model == "glm-5.3-flash" and resp.provider == "adaption"
    assert resp.request_id == "chatcmpl-1"
    assert resp.cost_usd == pytest.approx(0.0014)  # 140 tokens at the placeholder price: the cap still binds
    assert resp.cache_read == 0 and resp.cache_write == 0


def test_reasoning_content_is_never_returned_or_stored() -> None:
    planted = "PLANTED-CHAIN-OF-THOUGHT-do-not-leak"
    payload = _ok_payload(
        choices=[
            {
                "message": {"content": '{"findings":[]}', "reasoning_content": planted},
                "finish_reason": "stop",
            }
        ]
    )
    resp = _run(_provider(lambda r: httpx.Response(200, json=payload)))

    assert planted not in repr(resp)
    assert planted not in json.dumps(getattr(resp, "raw", {}))
    assert resp.text == '{"findings":[]}'


@pytest.mark.parametrize(
    ("finish", "expected"),
    [
        ("stop", "stop"),
        ("length", "max_tokens"),
        ("content_filter", "refusal"),
        ("tool_calls", "tool_calls"),
        ("function_call", "tool_calls"),
        ("something_new", "unknown"),
        (None, "unknown"),
    ],
)
def test_finish_reason_is_mapped_and_an_unknown_value_never_looks_like_success(
    finish: str | None, expected: str
) -> None:
    payload = _ok_payload(choices=[{"message": {"content": "x"}, "finish_reason": finish}])
    assert _run(_provider(lambda r: httpx.Response(200, json=payload))).stop_reason == expected
    assert set(FINISH_REASON_MAP.values()) >= {"stop", "max_tokens", "refusal", "tool_calls"}


def test_a_null_usage_detail_does_not_crash_the_parser() -> None:
    """Providers send ``"prompt_tokens_details": null``; ``None.get`` used to raise AttributeError."""
    payload = _ok_payload(usage={"prompt_tokens": 5, "completion_tokens": 2, "prompt_tokens_details": None})
    resp = _run(_provider(lambda r: httpx.Response(200, json=payload)))
    assert (resp.tokens_in, resp.tokens_out, resp.cache_read) == (5, 2, 0)


def test_no_choices_or_null_content_yields_empty_text_not_a_crash() -> None:
    for payload in (
        _ok_payload(choices=[]),
        _ok_payload(choices=[{"message": {"content": None}, "finish_reason": "length"}]),
    ):
        resp = _run(_provider(lambda r, p=payload: httpx.Response(200, json=p)))
        assert resp.text == ""


def test_content_sent_as_a_list_of_parts_is_joined_not_printed_as_a_python_repr() -> None:
    parts = [{"type": "text", "text": '{"findings":'}, {"type": "text", "text": "[]}"}]
    payload = _ok_payload(choices=[{"message": {"content": parts}, "finish_reason": "stop"}])
    assert _run(_provider(lambda r: httpx.Response(200, json=payload))).text == '{"findings":[]}'


def test_a_non_json_body_is_transient_not_a_crash() -> None:
    with pytest.raises(TransientError):
        _run(_provider(lambda r: httpx.Response(200, content=b"<html>gateway error</html>")))


# --------------------------------------------------------------------------- #
# errors: every one must land in the project's taxonomy, or the retry loop is bypassed
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [408, 500, 502, 503, 504])
def test_server_side_statuses_are_transient_and_retryable(status: int) -> None:
    with pytest.raises(TransientError) as info:
        _run(_provider(lambda r: httpx.Response(status)))
    assert is_retryable(info.value, POLICY)


def test_429_is_rate_limited_and_carries_retry_after() -> None:
    with pytest.raises(RateLimited) as info:
        _run(_provider(lambda r: httpx.Response(429, headers={"retry-after": "7"})))
    assert is_retryable(info.value, POLICY)
    assert getattr(info.value, "retry_after_s", None) == 7.0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_client_errors_are_permanent_and_never_retried(status: int) -> None:
    with pytest.raises(PermanentError) as info:
        _run(_provider(lambda r: httpx.Response(status)))
    assert not is_retryable(info.value, POLICY)


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("slow model"),
        httpx.ConnectTimeout("no route"),
        httpx.ConnectError("refused"),
        httpx.ReadError("reset"),
        httpx.RemoteProtocolError("dropped"),
    ],
)
def test_a_network_failure_is_a_retryable_transient_error_not_a_raw_httpx_exception(
    exc: httpx.HTTPError,
) -> None:
    """A real reasoning model takes tens of seconds: a ReadTimeout is the expected failure, and it used to
    escape as a raw ``httpx`` exception that the retry loop and the circuit breaker could not classify."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    with pytest.raises(TransientError) as info:
        _run(_provider(handler))
    assert is_retryable(info.value, POLICY)


def test_the_key_never_appears_in_an_error_message() -> None:
    with pytest.raises(PermanentError) as info:
        _run(_provider(lambda r: httpx.Response(401)))
    assert "test-key-not-real" not in str(info.value)


# --------------------------------------------------------------------------- #
# the kill switch reaches an in-flight model call                              #
# --------------------------------------------------------------------------- #
def test_a_kill_aborts_an_in_flight_model_call_instead_of_waiting_for_the_answer() -> None:
    """The Best Kill Switch claim: 'pending tool calls are cancelled, not finished'. A model call is the
    longest pending call a run ever makes. Before the fix the provider ignored its ``cancel`` argument and the
    gateway only checked the token between attempts, so a kill waited for the HTTP response (up to the 120 s
    timeout). The transport here would take 30 s to answer."""

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json=_ok_payload())

    async def scenario() -> float:
        token = CancelToken()
        provider = _provider(slow)
        gateway = LLMGateway(provider=provider, caps=provider.caps, routes=RouteTable(), retry_policy=POLICY)
        asyncio.get_running_loop().call_later(0.15, lambda: token.fire("kill during analysis", "dashboard"))
        started = time.monotonic()
        try:
            await asyncio.wait_for(gateway.call(_req(), cancel=token), timeout=5.0)
        except Cancelled:
            return time.monotonic() - started
        except TimeoutError:
            pytest.fail("the kill did not reach the in-flight model call: it was still waiting after 5 s")
        pytest.fail("the call returned instead of being cancelled")
        return 0.0

    elapsed = asyncio.run(scenario())
    assert elapsed < 1.5, f"kill took {elapsed:.2f}s to stop the model call"


def test_a_kill_that_lands_before_the_call_never_sends_the_request() -> None:
    sent = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent = True
        return httpx.Response(200, json=_ok_payload())

    async def scenario() -> None:
        token = CancelToken()
        token.fire("already stopped", "cli")
        provider = _provider(handler)
        gateway = LLMGateway(provider=provider, caps=provider.caps, routes=RouteTable(), retry_policy=POLICY)
        with pytest.raises(Cancelled):
            await gateway.call(_req(), cancel=token)

    asyncio.run(scenario())
    assert sent is False


# --------------------------------------------------------------------------- #
# configuration                                                               #
# --------------------------------------------------------------------------- #
def test_base_url_defaults_to_the_production_host_and_strips_a_trailing_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    assert base_url() == "https://api.prod.adaptionlabs.ai/api/v1"
    assert base_url("https://x.example/v1/") == "https://x.example/v1"
    monkeypatch.setenv("ADAPTION_BASE_URL", "https://env.example/api/")
    assert base_url() == "https://env.example/api"


def test_load_key_prefers_the_environment_then_a_mode_600_file_and_refuses_a_loose_one(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    keyfile = tmp_path / "adaption.key"
    assert load_key(keyfile) is None  # no file, no env: the keyless judge path

    keyfile.write_text("file-key\n")
    keyfile.chmod(0o644)
    with pytest.raises(PermissionError):
        load_key(keyfile)

    keyfile.chmod(0o600)
    assert load_key(keyfile) == "file-key"
    monkeypatch.setenv("ADAPTION_API_KEY", "env-key")
    assert load_key(keyfile) == "env-key"


def test_build_provider_modes_never_make_a_hidden_live_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("vigil.llm.openai_compat.load_key", lambda path=None: None)

    _, caps, cassette = build_provider(mode="offline")
    assert caps.is_live is False and cassette is None

    _, caps, _ = build_provider(mode="replay", cassette="c")
    assert caps.is_live is False

    with pytest.raises(PermanentError):  # live without a key fails loudly instead of degrading silently
        build_provider(mode="live")
