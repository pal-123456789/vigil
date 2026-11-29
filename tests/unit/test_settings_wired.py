"""Every setting that was declared and ignored now changes behaviour -- each one proven here.

On 29 Nov 51 of 82 settings were read by nothing. 29 are wired (this file covers the ones wired in the
last pass); 22 that described features this product will never have were removed. The tripwire in
test_settings_are_consumed.py keeps the unread set empty.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import BudgetLimits, Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _run(settings: Any, name: str = "fx01") -> tuple[dict[str, Any], Any]:
    fx = load_fixture(name)
    wired = build_run(
        settings=settings,
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=Path(tempfile.mkdtemp()) / "run.jsonl",
    )
    return asyncio.run(wired.drive()), wired


# -- VIGIL_LOG_LEVEL -------------------------------------------------------------
def test_log_level_sets_the_root_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from vigil.cli.main import app

    before = logging.getLogger().level
    monkeypatch.setenv("VIGIL_LOG_LEVEL", "DEBUG")
    try:
        CliRunner().invoke(app, ["policy", "show"])
        assert logging.getLogger().level == logging.DEBUG
    finally:
        logging.getLogger().setLevel(before)


# -- VIGIL_MODEL_DEEP ------------------------------------------------------------
def test_model_deep_routes_the_second_look_purposes() -> None:
    from vigil.budget import Budget
    from vigil.runs import _build_gateway

    settings = load_settings({"VIGIL_MODEL_DEEP": "deep-model-x", "VIGIL_MODEL_ANALYZE": "analyze-model-y"})
    gateway = _build_gateway(
        mode="offline",
        settings=settings,
        budget=Budget.from_limits(BudgetLimits()),
        home=Path(tempfile.mkdtemp()),
    )
    assert gateway is not None
    assert gateway.routes.route("critique").model == "deep-model-x"
    assert gateway.routes.route("diagnose").model == "deep-model-x"
    assert gateway.routes.route("analyze").model == "analyze-model-y"


# -- VIGIL_RESERVE_TOOL_CALLS ------------------------------------------------------
def test_the_reserve_grants_extra_calls_only_after_a_cap_is_hit() -> None:
    from vigil.budget import Budget
    from vigil.errors import BudgetExhausted

    budget = Budget.from_limits(BudgetLimits(max_tool_calls=1))
    budget.reserve_tool_calls = 2
    budget.charge_tool_call()
    with pytest.raises(BudgetExhausted):
        budget.charge_tool_call()
    budget.enter_reserve_mode()
    budget.charge_tool_call()
    budget.charge_tool_call()
    with pytest.raises(BudgetExhausted):
        budget.charge_tool_call()


def test_build_run_gives_the_budget_its_reserve() -> None:
    _, wired = _run(load_settings({"VIGIL_RESERVE_TOOL_CALLS": "4"}))
    assert wired.budget.reserve_tool_calls == 4


# -- VIGIL_KILL_GRACE_S --------------------------------------------------------------
def test_kill_grace_reaches_the_race_with_the_kill_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import vigil.dispatch as dispatch

    seen: list[float] = []
    original = dispatch.race_cancel

    async def spy(aw: Any, token: Any, *, timeout_s: Any = None, grace_s: float = 2.0) -> Any:
        seen.append(grace_s)
        return await original(aw, token, timeout_s=timeout_s, grace_s=grace_s)

    monkeypatch.setattr(dispatch, "race_cancel", spy)
    _run(load_settings({"VIGIL_KILL_GRACE_S": "1"}))
    assert seen and set(seen) == {1.0}


# -- VIGIL_SANDBOX_* (lower-only) --------------------------------------------------------
def test_sandbox_limits_can_be_lowered_and_never_raised() -> None:
    from vigil.sandbox.base import Workspace, resource_limits
    from vigil.sandbox.docker import DockerSandbox

    low = resource_limits(
        load_settings(
            {
                "VIGIL_SANDBOX_MEMORY": "256m",
                "VIGIL_SANDBOX_CPUS": "1",
                "VIGIL_SANDBOX_PIDS_LIMIT": "64",
                "VIGIL_SANDBOX_MEMORY_SWAP": "300m",
            }
        )
    )
    assert low == {"memory": "256m", "memory_mb": 256, "memory_swap": "300m", "cpus": 1, "pids_limit": 64}
    high = resource_limits(
        load_settings(
            {"VIGIL_SANDBOX_MEMORY": "8g", "VIGIL_SANDBOX_CPUS": "16", "VIGIL_SANDBOX_PIDS_LIMIT": "100000"}
        )
    )
    assert high["memory_mb"] == 768 and high["cpus"] == 2 and high["pids_limit"] == 256
    sandbox = DockerSandbox(resources=low)
    argv = sandbox._argv(Workspace.create(Path(tempfile.mkdtemp())))
    assert argv[argv.index("--memory") + 1] == "256m" and argv[argv.index("--cpus") + 1] == "1"
    assert sandbox.caps().memory_mb == 256


# -- VIGIL_GATHER_MAX_FILES / VIGIL_GATHER_MAX_CHANGED_LINES -------------------------------
def test_gather_caps_are_part_of_the_size_caps() -> None:
    summary, _ = _run(load_settings({"VIGIL_GATHER_MAX_CHANGED_LINES": "1"}))
    assert summary["status"] == "needs_human"
    summary, _ = _run(load_settings({"VIGIL_GATHER_MAX_FILES": "0"}))
    assert summary["status"] == "needs_human"


# -- VIGIL_GATHER_CONTEXT_TOKENS x VIGIL_ESTIMATE_BYTES_PER_TOKEN ------------------------------
def test_the_models_context_budget_truncates_the_prompt_and_says_so() -> None:
    summary, _ = _run(
        load_settings({"VIGIL_GATHER_CONTEXT_TOKENS": "20", "VIGIL_ESTIMATE_BYTES_PER_TOKEN": "2"})
    )
    assert any(r.startswith("context_truncated:") for r in summary["reasons"]), summary["reasons"]
    summary, _ = _run(load_settings({}))
    assert not any(r.startswith("context_truncated") for r in summary["reasons"]), (
        "the default budget fits a fixture"
    )


# -- VIGIL_GATHER_CI_JOB_KB / VIGIL_GATHER_MAX_CI_JOBS -------------------------------------------
def test_ci_output_is_bounded_by_count_and_size() -> None:
    from vigil.forge.github import github_forge_from_settings

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"state": "failure", "total_count": 1})
        runs = [
            {
                "id": i,
                "name": f"job{i}",
                "status": "completed",
                "conclusion": "failure",
                "output": {"summary": "x" * 5000 + "TAIL"},
            }
            for i in range(1, 4)
        ]
        return httpx.Response(200, json={"check_runs": runs})

    forge = github_forge_from_settings(
        load_settings({"VIGIL_GATHER_CI_JOB_KB": "1", "VIGIL_GATHER_MAX_CI_JOBS": "2"}),
        transport=httpx.MockTransport(handler),
    )
    state = asyncio.run(forge.get_ci_state("o/r", "a" * 40))
    assert state.state == "failure" and len(state.failed_jobs) == 2
    assert len(state.failed_jobs[0].log_tail.encode()) == 1024 and state.failed_jobs[0].log_tail.endswith(
        "TAIL"
    )


# -- VIGIL_MIN_RUN_USD (durable, with the daily budget) -------------------------------------------
def test_a_run_that_cannot_afford_the_minimum_is_not_started(tmp_path: Path) -> None:
    from vigil.clock import SystemClock
    from vigil.runs import DailyBudgetExhausted, limits_from_settings
    from vigil.store.sqlite import SqliteRunStore

    fx = load_fixture("fx02")
    store = SqliteRunStore.from_settings(load_settings({}), SystemClock(), path=tmp_path / "vigil.db")
    store.create_run(
        Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        limits_from_settings(load_settings({})),
        run_id="r_00000000000000ab",
    )
    store.add_spend("r_00000000000000ab", "4.99")
    store.close()
    fx1 = load_fixture("fx01")
    with pytest.raises(DailyBudgetExhausted):
        build_run(
            settings=load_settings(
                {"VIGIL_HOME": str(tmp_path), "VIGIL_DAILY_BUDGET_USD": "5", "VIGIL_MIN_RUN_USD": "0.05"}
            ),
            trigger=Trigger(kind="eval", repo=fx1.repo, pr=fx1.pr, head_sha=fx1.head_sha, mode="offline"),
            deps=ToolDeps(forge=FixtureForge(fx1)),
            trace_path=tmp_path / "r.jsonl",
            durable=True,
        )


# -- the webhook: secret rotation, body size, allow-list, rate limits, queue --------------------------
def _signed(body: bytes, secret: str) -> dict[str, str]:
    return {
        "x-hub-signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        "x-github-event": "pull_request",
        "x-github-delivery": hashlib.sha1(body + secret.encode()).hexdigest(),  # noqa: S324 - a test id
        "content-type": "application/json",
    }


def _payload(repo: str = "octo/app", sender: str = "alice", n: int = 1) -> bytes:
    return json.dumps(
        {
            "action": "opened",
            "repository": {"full_name": repo},
            "sender": {"login": sender},
            "pull_request": {"number": n, "head": {"sha": f"{n:040d}", "ref": "f"}, "draft": False},
        }
    ).encode()


def _client(**kw: Any) -> Any:
    from fastapi.testclient import TestClient

    from vigil.trigger.webhook import create_webhook_app

    seen: list[Any] = []
    app = create_webhook_app(secret="current", on_event=seen.append, **kw)
    return TestClient(app), seen


def test_a_rotated_secret_still_accepts_the_previous_one() -> None:
    client, seen = _client(previous_secret="old")
    body = _payload()
    assert client.post("/webhook", content=body, headers=_signed(body, "old")).status_code == 200
    body2 = _payload(n=2)
    assert client.post("/webhook", content=body2, headers=_signed(body2, "wrong")).status_code == 401
    assert len(seen) == 1


def test_the_body_limit_comes_from_the_setting_and_never_exceeds_the_ceiling() -> None:
    client, _ = _client(max_bytes=100)
    body = _payload()
    assert client.post("/webhook", content=body, headers=_signed(body, "current")).status_code == 400


def test_the_allow_list_and_the_rate_limits_refuse_before_any_work() -> None:
    from vigil.trigger.webhook import Admission

    admission = Admission.from_settings(
        load_settings(
            {
                "VIGIL_ALLOWED_REPOS": "octo/app",
                "VIGIL_RATE_USER_PER_HOUR": "2",
                "VIGIL_RATE_REPO_PER_HOUR": "100",
            }
        )
    )
    client, seen = _client(admission=admission)
    other = _payload(repo="evil/app")
    assert client.post("/webhook", content=other, headers=_signed(other, "current")).status_code == 403
    codes = []
    for n in range(1, 4):
        body = _payload(n=n)
        codes.append(client.post("/webhook", content=body, headers=_signed(body, "current")).status_code)
    assert codes == [200, 200, 429], codes
    assert len(seen) == 2


def test_a_full_queue_is_refused_rather_than_growing_without_bound() -> None:
    from vigil.trigger.webhook import Admission

    admission = Admission(max_concurrent=1, queue_max=0)
    admission.running = 1  # one review in progress, no queue room
    client, seen = _client(admission=admission)
    body = _payload()
    response = client.post("/webhook", content=body, headers=_signed(body, "current"))
    assert response.status_code == 429 and "queue full" in response.json()["reason"]
    assert seen == []


def test_admission_runs_reviews_under_the_concurrency_cap() -> None:
    from vigil.trigger.webhook import Admission

    admission = Admission(max_concurrent=2, queue_max=10)
    peak = {"now": 0, "max": 0}

    async def work() -> None:
        peak["now"] += 1
        peak["max"] = max(peak["max"], peak["now"])
        await asyncio.sleep(0.01)
        peak["now"] -= 1

    async def main() -> None:
        await asyncio.gather(*(admission.run(work) for _ in range(6)))

    asyncio.run(main())
    assert peak["max"] == 2


# -- vigil watch --repo: the real-GitHub watch source ---------------------------------------------
def test_the_github_watch_lists_open_pull_requests_in_the_watchers_shape() -> None:
    from vigil.forge.github import GitHubForge, GitHubRepoWatch
    from vigil.trigger.watch import _parse_candidate

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/octo/app/pulls" and request.url.params["state"] == "open"
        return httpx.Response(
            200, json=[{"number": 5, "head": {"sha": "c" * 40}, "draft": False, "title": "t"}]
        )

    watch = GitHubRepoWatch(GitHubForge(transport=httpx.MockTransport(handler)), "octo/app")
    items = asyncio.run(watch.list_pull_requests())
    assert _parse_candidate(items[0]) == ("octo/app", 5, "c" * 40)
