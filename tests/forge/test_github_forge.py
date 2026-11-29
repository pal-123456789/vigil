"""The live GitHub forge, driven end to end against an in-memory GitHub (httpx.MockTransport).

No network and no token: the transport answers with GitHub's documented REST shapes, records every
request, and the REAL pipeline runs on top. The assertions are about what reached "GitHub": the review
is created PENDING (no event), submitted as COMMENT only, statuses go to the `vigil` context, a kill
deletes the pending review, a shadow run sends nothing but GETs, and no request ever touches a merge,
approve or push endpoint.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from vigil.config import load_settings
from vigil.errors import HeadMoved, PermanentError, RateLimited, TransientError
from vigil.forge.fake import load_fixture
from vigil.forge.github import GitHubForge
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps

REPO = "octo/app"
PR = 7
TOKEN = "ghp_TESTTOKENNOTREAL0000000000000000000000"


class FakeGitHub:
    """A minimal GitHub: one pull request, its diff, CI, reviews, statuses. Records every request."""

    def __init__(self, *, diff: str, head: str = "a" * 40, base: str = "b" * 40, fork: bool = False) -> None:
        self.diff, self.head, self.base = diff, head, base
        self.head_repo = "someone/app" if fork else REPO
        self.requests: list[httpx.Request] = []
        self.reviews: dict[int, dict[str, Any]] = {}
        self.statuses: list[dict[str, Any]] = []
        self.files: dict[tuple[str, str], bytes] = {}
        self.fail: dict[str, httpx.Response] = {}
        self._next = 100

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        for key, resp in self.fail.items():
            if key in path:
                return resp
        pr_path = f"/repos/{REPO}/pulls/{PR}"
        if method == "GET" and path == pr_path:
            if "diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=self.diff)
            return httpx.Response(
                200,
                json={
                    "number": PR,
                    "title": "Add user lookup",
                    "body": "please review",
                    "draft": False,
                    "user": {"login": "contributor"},
                    "author_association": "CONTRIBUTOR",
                    "base": {"ref": "main", "sha": self.base, "repo": {"full_name": REPO}},
                    "head": {"ref": "feature", "sha": self.head, "repo": {"full_name": self.head_repo}},
                    "labels": [{"name": "needs-review"}],
                    "maintainer_can_modify": True,
                },
            )
        if method == "GET" and path.endswith("/status"):
            return httpx.Response(200, json={"state": "success", "total_count": 1})
        if method == "GET" and path.endswith("/check-runs"):
            return httpx.Response(
                200,
                json={
                    "check_runs": [{"id": 1, "name": "tests", "status": "completed", "conclusion": "success"}]
                },
            )
        if method == "GET" and "/contents/" in path:
            name = path.split("/contents/", 1)[1]
            blob = self.files.get((request.url.params.get("ref", ""), name))
            return (
                httpx.Response(200, content=blob)
                if blob is not None
                else httpx.Response(404, json={"message": "Not Found"})
            )
        if method == "POST" and path == f"{pr_path}/reviews":
            body = json.loads(request.content)
            assert "event" not in body, "a staged review must be created PENDING (no event)"
            self._next += 1
            self.reviews[self._next] = {
                "id": self._next,
                "state": "PENDING",
                "body": body["body"],
                "comments": body["comments"],
            }
            return httpx.Response(200, json={"id": self._next, "node_id": "N", "html_url": "https://x"})
        if method == "GET" and path == f"{pr_path}/reviews":
            return httpx.Response(200, json=list(self.reviews.values()))
        if method == "POST" and path.startswith(f"{pr_path}/reviews/") and path.endswith("/events"):
            rid = int(path.split("/")[-2])
            event = json.loads(request.content)["event"]
            self.reviews[rid].update(state={"COMMENT": "COMMENTED"}.get(event, event), event=event)
            return httpx.Response(200, json={"id": rid, "state": "COMMENTED"})
        if method == "DELETE" and path.startswith(f"{pr_path}/reviews/"):
            self.reviews.pop(int(path.split("/")[-1]), None)
            return httpx.Response(200, json={})
        if method == "POST" and path.startswith(f"/repos/{REPO}/statuses/"):
            self.statuses.append(json.loads(request.content))
            return httpx.Response(201, json={"id": len(self.statuses)})
        if method == "GET" and "/git/ref/heads/" in path:
            return httpx.Response(200, json={"object": {"sha": self.head}})
        if method == "GET" and path.endswith("/comments"):
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": f"no route {method} {path}"})

    def writes(self) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests if r.method != "GET"]


def _forge(server: FakeGitHub, token: str | None = TOKEN) -> GitHubForge:
    return GitHubForge(token=token, transport=httpx.MockTransport(server))


def _run(forge: Any, server: FakeGitHub, **kw: Any) -> tuple[dict[str, Any], Any, list[dict[str, Any]]]:
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="cli", repo=REPO, pr=PR, head_sha=server.head, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=path,
        **kw,
    )
    summary = asyncio.run(wired.drive())
    events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return summary, wired, events


def _server(**kw: Any) -> FakeGitHub:
    return FakeGitHub(diff=load_fixture("fx03").diff, **kw)


def test_a_real_pull_request_is_reviewed_through_the_rest_api() -> None:
    server = _server()
    summary, wired, _ = _run(_forge(server), server)
    assert summary["status"] == "done", summary
    assert wired.ctx.state.findings, "the analyzers must find the defect in the real diff"
    (review,) = server.reviews.values()
    assert review["event"] == "COMMENT" and review["comments"], review
    assert "<!-- vigil:run=" in review["body"], "the review carries the run's marker"
    assert server.statuses and server.statuses[-1]["context"] == "vigil"
    assert server.statuses[-1]["state"] == "success"


def test_no_request_ever_touches_a_merge_approve_or_push_endpoint() -> None:
    server = _server()
    _run(_forge(server), server)
    for write in server.writes():
        assert not any(word in write for word in ("/merge", "/git/refs", "/git/commits", "/dismissals")), (
            write
        )
    events = [json.loads(r.content).get("event") for r in server.requests if r.url.path.endswith("/events")]
    assert events == ["COMMENT"], "the only review event Vigil can send"


def test_the_token_is_sent_only_as_a_header_and_never_leaks_into_the_trace() -> None:
    server = _server()
    _, wired, _ = _run(_forge(server), server)
    assert all(r.headers.get("authorization") == f"Bearer {TOKEN}" for r in server.requests)
    assert TOKEN not in Path(wired.trace_path).read_text(encoding="utf-8")


def test_a_shadow_run_without_a_token_sends_only_reads() -> None:
    from vigil.shadow.forge import ShadowForge

    server = _server()
    shadow = ShadowForge(_forge(server, token=None))
    summary, _, _ = _run(shadow, server)
    assert summary["status"] == "done"
    assert server.writes() == [], f"shadow mode wrote to GitHub: {server.writes()}"
    assert all("authorization" not in r.headers for r in server.requests)
    assert shadow.summary()["by_action"].get("create_pending_review") == 1


def test_the_base_branch_config_is_read_at_the_base_sha() -> None:
    server = _server()
    server.files[(server.base, ".vigil.toml")] = b"[review]\nmax_comments = 0\n"
    server.files[(server.head, ".vigil.toml")] = b"[review]\nmax_comments = 25\n"
    _run(_forge(server), server)
    (review,) = server.reviews.values()
    assert review["comments"] == [], "the BASE file (cap 0) binds; the PR's own copy is never read"


def test_a_kill_after_staging_deletes_the_pending_review_on_github() -> None:
    server = _server()

    class _Kill(GitHubForge):
        token: Any = None

        async def create_pending_review(self, draft: Any) -> Any:
            handle = await super().create_pending_review(draft)
            self.token.fire("operator pressed KILL", "cli", actor="test")
            return handle

    forge = _Kill(token=TOKEN, transport=httpx.MockTransport(server))
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="cli", repo=REPO, pr=PR, head_sha=server.head, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=path,
    )
    forge.token = wired.cancel
    summary = asyncio.run(wired.drive())
    assert summary["status"] == "aborted"
    assert server.reviews == {}, "the pending review must be deleted on GitHub"
    assert any(w.startswith("DELETE ") for w in server.writes())


def test_submit_refuses_when_the_head_moved_past_the_reviewed_sha() -> None:
    server = _server()
    forge = _forge(server)
    from vigil.models import ReviewHandle

    handle = ReviewHandle(review_id="101", state="PENDING", repo=REPO, pr=PR)
    server.reviews[101] = {"id": 101, "state": "PENDING", "body": "", "comments": []}
    with pytest.raises(HeadMoved):
        asyncio.run(forge.submit_review(handle, "b", accept_heads=["c" * 40]))
    assert "event" not in server.reviews[101], "nothing may be submitted for a stale head"


def test_a_forks_head_is_looked_up_in_the_fork() -> None:
    server = _server(fork=True)
    forge = _forge(server)
    snapshot = asyncio.run(forge.get_pr(REPO, PR))
    assert snapshot.is_fork and snapshot.head.repo == "someone/app"
    asyncio.run(forge.get_ref_head(REPO, "feature"))
    assert server.requests[-1].url.path == "/repos/someone/app/git/ref/heads/feature"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(404, json={"message": "Not Found"}), PermanentError),
        (httpx.Response(422, json={"message": "Validation Failed"}), PermanentError),
        (httpx.Response(502, text="bad gateway"), TransientError),
        (httpx.Response(429, headers={"retry-after": "7"}), RateLimited),
        (httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}), RateLimited),
    ],
)
def test_errors_are_classified_once_and_never_carry_the_token(response: httpx.Response, error: type) -> None:
    server = _server()
    server.fail[f"/pulls/{PR}"] = response
    with pytest.raises(error) as caught:
        asyncio.run(_forge(server).get_pr(REPO, PR))
    assert TOKEN not in str(caught.value)


def test_a_transport_failure_is_transient() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TransientError):
        asyncio.run(GitHubForge(token=TOKEN, transport=httpx.MockTransport(boom)).whoami())


def test_push_and_open_pr_exist_only_to_refuse() -> None:
    forge = GitHubForge(token=TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(PermanentError, match="never pushes"):
        asyncio.run(forge.push_commit("x"))
    with pytest.raises(PermanentError, match="never opens"):
        asyncio.run(forge.open_pr("x"))
    assert not hasattr(forge, "merge_pr") and not hasattr(forge, "approve")
