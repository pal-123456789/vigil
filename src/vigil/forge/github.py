"""The live GitHub forge: the REST API behind the same protocol the fixture forge implements.

Everything a run needs, and nothing it must never do:

* READS -- the pull request (metadata + the unified diff), a file at a sha (``.vigil.toml`` at the
  BASE), the head's CI roll-up, the bot's identity, a user's permission, markers and pending reviews.
* The REVIEW TRANSACTION -- create a PENDING review (a review without ``event`` stays pending and is
  visible to nobody but its author), submit it as ``COMMENT`` (the only event this class can send:
  never ``APPROVE``, never ``REQUEST_CHANGES``), or delete it (the compensation).
* The commit status (``vigil`` context) and the small conveniences (labels, reviewers, an issue).

What is ABSENT, by construction rather than by guard: there is no method that merges, approves,
dismisses, pushes or opens a pull request. ``push_commit`` and ``open_pr`` exist only to refuse, so a
caller that reaches for them gets a ``PermanentError`` naming the rule instead of an AttributeError.

Errors are classified once, here, into the project's vocabulary: 401/403/404/409/422 are
``PermanentError`` (another attempt cannot change the answer), a 403 or 429 that GitHub marks as rate
limiting is ``RateLimited`` with the reset time, 5xx and transport failures are ``TransientError``.
The token is read from settings, sent only in the Authorization header, and never logged, traced or
put in an exception message.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from vigil.errors import HeadMoved, PermanentError, RateLimited, TransientError

#: The API root. GitHub Enterprise can point elsewhere with ``GITHUB_API_URL``.
DEFAULT_API = "https://api.github.com"
#: The commit-status context Vigil publishes under.
STATUS_CONTEXT = "vigil"
#: The only review event this client can send.
REVIEW_EVENT = "COMMENT"
#: Pagination guard: enough for any reviewable PR, bounded so a hostile repository cannot loop us.
MAX_PAGES = 10

_STATE_MAP = {"success": "success", "failure": "failure", "error": "error", "pending": "pending"}


class GitHubForge:
    """A ``ForgeClient`` over the GitHub REST API (v2022-11-28)."""

    name = "github"

    def __init__(
        self,
        *,
        token: str | None = None,
        api_url: str = DEFAULT_API,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        user_agent: str = "vigil-review-agent",
        ci_job_kb: int = 6,
        max_ci_jobs: int = 3,
    ) -> None:
        self._token = token or None
        #: VIGIL_GATHER_CI_JOB_KB / VIGIL_GATHER_MAX_CI_JOBS: how much of each failed check's output, and how
        #: many failed checks, reach the run. CI output is untrusted text: it is bounded before anything reads it.
        self.ci_job_bytes = max(256, int(ci_job_kb) * 1024)
        self.max_ci_jobs = max(0, int(max_ci_jobs))
        self.api_url = api_url.rstrip("/")
        self.timeout_s = timeout_s
        self._transport = transport
        self._ua = user_agent
        self._cancel: Any = None
        #: (repo, ref) -> the repository that ref lives in (a fork's head lives in the fork).
        self._head_repo: dict[tuple[str, str], str] = {}
        #: repo#pr of each review created, so submit/delete can address it.
        self._review_pr: dict[str, tuple[str, int]] = {}

    # -- plumbing --------------------------------------------------------------
    @property
    def authenticated(self) -> bool:
        return bool(self._token)

    def bind(self, cancel: Any) -> "GitHubForge":
        self._cancel = cancel
        return self

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": self._ua}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
        allow_404: bool = False,
    ) -> httpx.Response | None:
        if self._cancel is not None and callable(getattr(self._cancel, "check", None)):
            self._cancel.check()
        try:
            async with httpx.AsyncClient(
                base_url=self.api_url, timeout=self.timeout_s, transport=self._transport
            ) as client:
                resp = await client.request(
                    method, path, json=json, params=params, headers=self._headers(accept)
                )
        except httpx.TimeoutException as exc:
            raise TransientError("forge", None, f"github timed out ({type(exc).__name__})") from exc
        except httpx.TransportError as exc:
            raise TransientError("forge", None, f"github unreachable ({type(exc).__name__})") from exc
        if resp.status_code == 404 and allow_404:
            return None
        self._raise_for_status(resp, f"{method} {path}")
        return resp

    @staticmethod
    def _raise_for_status(resp: httpx.Response, what: str) -> None:
        code = resp.status_code
        if code < 400:
            return
        remaining = resp.headers.get("x-ratelimit-remaining")
        if code == 429 or (code == 403 and remaining == "0"):
            reset = resp.headers.get("x-ratelimit-reset") or ""
            retry = resp.headers.get("retry-after") or ""
            wait: float | None = None
            if retry.isdigit():
                wait = float(retry)
            elif reset.isdigit():
                wait = max(0.0, float(reset) - time.time())
            raise RateLimited("forge", primary=True, retry_after_s=wait)
        if code >= 500:
            raise TransientError("forge", code, f"github {code} on {what}")
        # The body is GitHub's message, never ours: safe to keep a short prefix for diagnosis.
        detail = ""
        try:
            detail = str(resp.json().get("message", ""))[:120]
        except Exception:  # noqa: BLE001 - a non-JSON error body still has a status code
            detail = ""
        raise PermanentError("forge", code, f"github {code} on {what}: {detail}".rstrip(": "))

    async def _pages(self, path: str, params: dict[str, Any] | None = None) -> list[Any]:
        out: list[Any] = []
        query = dict(params or {})
        query.setdefault("per_page", 100)
        for page in range(1, MAX_PAGES + 1):
            query["page"] = page
            resp = await self._request("GET", path, params=query)
            assert resp is not None  # noqa: S101 - allow_404 is False
            batch = resp.json()
            if not isinstance(batch, list) or not batch:
                break
            out.extend(batch)
            if len(batch) < int(query["per_page"]):
                break
        return out

    @staticmethod
    def _split(repo: str) -> str:
        owner, _, name = repo.partition("/")
        if not owner or not name or "/" in name:
            raise PermanentError("forge", None, f"not an owner/name repository: {repo!r}")
        return f"/repos/{owner}/{name}"

    # -- reads -----------------------------------------------------------------
    async def whoami(self) -> str:
        resp = await self._request("GET", "/user")
        assert resp is not None  # noqa: S101
        return str(resp.json().get("login", ""))

    async def permission_of(self, repo: str, user: str) -> str:
        resp = await self._request(
            "GET", f"{self._split(repo)}/collaborators/{user}/permission", allow_404=True
        )
        return "none" if resp is None else str(resp.json().get("permission", "none"))

    async def get_pr(self, repo: str, pr: int) -> Any:
        from vigil.forge.diff import parse_unified_diff
        from vigil.models import GitRef, PRSnapshot

        base_path = self._split(repo)
        meta_resp = await self._request("GET", f"{base_path}/pulls/{int(pr)}")
        assert meta_resp is not None  # noqa: S101
        meta = meta_resp.json()
        diff_resp = await self._request(
            "GET", f"{base_path}/pulls/{int(pr)}", accept="application/vnd.github.diff"
        )
        assert diff_resp is not None  # noqa: S101
        files = parse_unified_diff(diff_resp.text)

        base, head = meta.get("base") or {}, meta.get("head") or {}
        head_repo = str(((head.get("repo") or {}).get("full_name")) or repo)
        self._head_repo[(repo, str(head.get("ref", "")))] = head_repo
        head_sha = str(head.get("sha", ""))
        return PRSnapshot(
            repo=repo,
            number=int(meta.get("number", pr)),
            title=str(meta.get("title") or ""),
            body=str(meta.get("body") or ""),
            author=str((meta.get("user") or {}).get("login", "")),
            author_association=str(meta.get("author_association") or "NONE"),
            base=GitRef(repo=repo, ref=str(base.get("ref", "")), sha=str(base.get("sha", ""))),
            head=GitRef(repo=head_repo, ref=str(head.get("ref", "")), sha=head_sha),
            is_fork=head_repo != repo,
            maintainer_can_modify=bool(meta.get("maintainer_can_modify", False)),
            draft=bool(meta.get("draft", False)),
            files=files,
            labels=[str(lbl.get("name", "")) for lbl in (meta.get("labels") or []) if isinstance(lbl, dict)],
            ci=await self.get_ci_state(repo, head_sha) if head_sha else _ci("none"),
            merge_base_sha=str(base.get("sha", "")),
        )

    async def get_file(self, repo: str, sha: str, path: str) -> bytes | None:
        resp = await self._request(
            "GET",
            f"{self._split(repo)}/contents/{path.lstrip('/')}",
            params={"ref": sha},
            accept="application/vnd.github.raw+json",
            allow_404=True,
        )
        return None if resp is None else resp.content

    async def get_ci_state(self, repo: str, sha: str) -> Any:
        """The combined commit status AND the check runs, rolled up to one state.

        Failure wins over pending wins over success; nothing at all is ``none``.
        """
        from vigil.models import CIJob

        base_path = self._split(repo)
        status_resp = await self._request("GET", f"{base_path}/commits/{sha}/status")
        assert status_resp is not None  # noqa: S101
        combined = status_resp.json()
        states: list[str] = []
        if int(combined.get("total_count", 0) or 0) > 0:
            states.append(_STATE_MAP.get(str(combined.get("state")), "pending"))
        runs_resp = await self._request(
            "GET", f"{base_path}/commits/{sha}/check-runs", params={"per_page": 100}
        )
        assert runs_resp is not None  # noqa: S101
        failed: list[Any] = []
        for i, run in enumerate((runs_resp.json() or {}).get("check_runs") or []):
            if run.get("status") != "completed":
                states.append("pending")
                continue
            conclusion = str(run.get("conclusion") or "")
            if conclusion in ("failure", "timed_out", "cancelled", "action_required"):
                states.append("failure")
                if len(failed) < self.max_ci_jobs:
                    summary = str((run.get("output") or {}).get("summary") or "").encode("utf-8")
                    failed.append(
                        CIJob(
                            id=int(run.get("id") or i + 1),
                            name=str(run.get("name") or f"check{i + 1}"),
                            failed_step=None,
                            log_tail=summary[-self.ci_job_bytes :].decode("utf-8", "ignore"),
                        )
                    )
            elif conclusion in ("success", "neutral", "skipped"):
                states.append("success")
        if "failure" in states or "error" in states:
            return _ci("failure" if "failure" in states else "error", failed)
        if "pending" in states:
            return _ci("pending", failed)
        return _ci("success" if states else "none", failed)

    async def get_ci_logs(self, repo: str, sha: str) -> Any:
        return await self.get_ci_state(repo, sha)

    async def get_ref_head(self, repo: str, ref: str) -> str:
        """The current sha of ``ref``, looked up in the repository the ref lives in (a fork's head)."""
        where = self._head_repo.get((repo, ref), repo)
        resp = await self._request("GET", f"{self._split(where)}/git/ref/heads/{ref}", allow_404=True)
        if resp is None:
            return ""
        return str(((resp.json() or {}).get("object") or {}).get("sha", ""))

    async def find_marker(self, repo: str, pr: int, marker: str) -> bool:
        comments = await self._pages(f"{self._split(repo)}/issues/{int(pr)}/comments")
        reviews = await self._pages(f"{self._split(repo)}/pulls/{int(pr)}/reviews")
        return any(marker in str(item.get("body") or "") for item in [*comments, *reviews])

    async def find_pending_reviews(self, repo: str, pr: int, marker: str) -> list[str]:
        """Ids of PENDING reviews on the PR whose body carries ``marker`` (the abort reconcile).

        GitHub only ever shows a pending review to its author, so this can only find the bot's own.
        """
        reviews = await self._pages(f"{self._split(repo)}/pulls/{int(pr)}/reviews")
        found = [
            str(r.get("id"))
            for r in reviews
            if str(r.get("state")) == "PENDING" and marker and marker in str(r.get("body") or "")
        ]
        for rid in found:
            self._review_pr[rid] = (repo, int(pr))
        return found

    async def list_open_prs(self, repo: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """The open pull requests, most recently updated first, in the shape the watcher reads."""
        items = await self._pages(
            f"{self._split(repo)}/pulls", {"state": "open", "sort": "updated", "direction": "desc"}
        )
        return [
            {
                "repository": {"full_name": repo},
                "number": int(item.get("number") or 0),
                "head": {"sha": str((item.get("head") or {}).get("sha", ""))},
                "draft": bool(item.get("draft", False)),
                "title": str(item.get("title") or ""),
            }
            for item in items[: max(0, int(limit))]
            if isinstance(item, dict)
        ]

    # -- the review transaction ------------------------------------------------
    async def create_pending_review(self, draft: Any) -> Any:
        from vigil.models import ReviewHandle

        repo, pr = str(draft.repo), int(draft.pr)
        payload: dict[str, Any] = {
            "commit_id": str(draft.commit_id),
            "body": str(getattr(draft, "summary_md", "") or ""),
            "comments": [
                {"path": c.path, "line": int(c.line), "side": str(c.side or "RIGHT"), "body": c.body}
                for c in (getattr(draft, "comments", None) or [])
            ],
        }
        # NO "event" key: GitHub then creates the review PENDING, visible only to its author. That is
        # what makes stage-then-submit reversible.
        resp = await self._request("POST", f"{self._split(repo)}/pulls/{pr}/reviews", json=payload)
        assert resp is not None  # noqa: S101
        body = resp.json()
        rid = str(body.get("id", ""))
        self._review_pr[rid] = (repo, pr)
        return ReviewHandle(
            review_id=rid,
            state="PENDING",
            repo=repo,
            pr=pr,
            node_id=str(body.get("node_id") or ""),
            html_url=str(body.get("html_url") or ""),
        )

    def _review_target(self, handle: Any) -> tuple[str, int, str]:
        rid = str(getattr(handle, "review_id", "") or getattr(handle, "id", "") or "")
        repo, pr = str(getattr(handle, "repo", "") or ""), int(getattr(handle, "pr", 0) or 0)
        if (not repo or not pr) and rid in self._review_pr:
            repo, pr = self._review_pr[rid]
        if not rid or not repo or not pr:
            raise PermanentError("forge", None, "a review handle needs its id, repository and pull request")
        return repo, pr, rid

    async def submit_review(
        self, handle: Any, body: str, *, accept_heads: Any = None, commit_gate: Any = None
    ) -> Any:
        """Submit as COMMENT. If ``accept_heads`` is given, refuse when the PR has moved past them."""
        from vigil.models import ReviewHandle

        repo, pr, rid = self._review_target(handle)
        heads = {str(h) for h in (accept_heads or []) if h}
        if heads:
            meta = await self._request("GET", f"{self._split(repo)}/pulls/{pr}")
            assert meta is not None  # noqa: S101
            live = str(((meta.json() or {}).get("head") or {}).get("sha", ""))
            if live and live not in heads:
                raise HeadMoved(expected=sorted(heads)[0], actual=live)
        await self._request(
            "POST",
            f"{self._split(repo)}/pulls/{pr}/reviews/{rid}/events",
            json={"event": REVIEW_EVENT, "body": body},
        )
        return ReviewHandle(review_id=rid, state="SUBMITTED", repo=repo, pr=pr)

    async def delete_pending_review(self, handle: Any) -> None:
        repo, pr, rid = self._review_target(handle)
        await self._request("DELETE", f"{self._split(repo)}/pulls/{pr}/reviews/{rid}")

    # -- the status and the conveniences --------------------------------------
    async def upsert_check_run(self, repo: str, sha: str, run: Any) -> str:
        state = str(getattr(run, "state", "") or "pending")
        if state not in ("pending", "success", "failure", "error"):
            state = "error"
        resp = await self._request(
            "POST",
            f"{self._split(repo)}/statuses/{sha}",
            json={
                "state": state,
                "description": str(getattr(run, "description", ""))[:140],
                "context": STATUS_CONTEXT,
            },
        )
        assert resp is not None  # noqa: S101
        return str((resp.json() or {}).get("id", ""))

    async def add_labels(self, repo: str, pr: int, labels: list[str]) -> None:
        await self._request(
            "POST", f"{self._split(repo)}/issues/{int(pr)}/labels", json={"labels": list(labels)}
        )

    async def request_reviewers(self, repo: str, pr: int, users: list[str]) -> None:
        await self._request(
            "POST",
            f"{self._split(repo)}/pulls/{int(pr)}/requested_reviewers",
            json={"reviewers": list(users)},
        )

    async def open_issue(self, repo: str, title: str, body: str) -> int:
        resp = await self._request("POST", f"{self._split(repo)}/issues", json={"title": title, "body": body})
        assert resp is not None  # noqa: S101
        return int((resp.json() or {}).get("number", 0))

    # -- refused by construction -------------------------------------------------
    async def push_commit(self, *args: Any, **kwargs: Any) -> str:
        raise PermanentError("forge", None, "Vigil never pushes: there is no push path to any repository")

    async def open_pr(self, *args: Any, **kwargs: Any) -> int:
        raise PermanentError("forge", None, "Vigil never opens pull requests")


class GitHubRepoWatch:
    """The watcher's one-method, read-only view of ONE repository on GitHub (``vigil watch --repo``)."""

    def __init__(self, forge: GitHubForge, repo: str) -> None:
        self.forge = forge
        self.repo = repo

    async def list_pull_requests(self) -> list[dict[str, Any]]:
        return await self.forge.list_open_prs(self.repo)


def _ci(state: str, failed: list[Any] | None = None) -> Any:
    from vigil.models import CIState

    return CIState(state=state, failed_jobs=list(failed or []))  # type: ignore[arg-type]


def github_forge_from_settings(
    settings: Any, *, transport: httpx.AsyncBaseTransport | None = None
) -> GitHubForge:
    """Build the client from Settings (``GITHUB_TOKEN``; ``GITHUB_API_URL`` for Enterprise)."""
    import os

    secret = getattr(settings, "github_token", None)
    token = secret.get_secret_value() if hasattr(secret, "get_secret_value") else (secret or None)
    api = os.environ.get("GITHUB_API_URL") or DEFAULT_API
    return GitHubForge(
        token=token or None,
        api_url=api,
        transport=transport,
        ci_job_kb=int(getattr(settings, "gather_ci_job_kb", 6) or 6),
        max_ci_jobs=int(getattr(settings, "gather_max_ci_jobs", 3) or 3),
    )


__all__ = [
    "DEFAULT_API",
    "REVIEW_EVENT",
    "STATUS_CONTEXT",
    "GitHubForge",
    "GitHubRepoWatch",
    "github_forge_from_settings",
]
