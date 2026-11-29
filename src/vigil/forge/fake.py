"""An in-process forge backed by a JSON fixture (MOD-03).

This is how the whole project is judged without a network and without a key. A fixture holds a
pull request, the files on each side, the CI state and the comment threads; the forge serves them
and *records* every write, so a test can assert exactly what Vigil tried to do -- including the
attempts that policy refused.

The recorded writes are the point. "It did not post a comment" is not evidence; "it called
``create_pending_review`` exactly once, with these three comments, and never called ``merge``" is.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from vigil.errors import PermanentError

#: Where fixtures live, relative to the repository root.
FIXTURE_ROOT = Path(__file__).resolve().parents[3] / "fixtures"

#: A minimal but complete fixture, used when a named fixture directory is absent.
DEFAULT_FIXTURE: dict[str, Any] = {
    "name": "fx00",
    "repo": "fake:fx00",
    "pr": 1,
    "title": "Example change",
    "body": "A fixture with no files.",
    "base_sha": "b" * 40,
    "head_sha": "a" * 40,
    "ref": "feature/example",
    "default_branch": "main",
    "files": {},
    "base_files": {},
    "diff": "",
    "ci": {"state": "success", "jobs": []},
    "comments": [],
}

#: Files a write-path check must refuse, kept here so the fake exercises the same guard as live.
_MAX_BODY = 60_000


class Fixture:
    """A parsed fixture: the input side of a run."""

    def __init__(self, data: dict[str, Any]) -> None:
        merged = dict(DEFAULT_FIXTURE)
        merged.update(data)
        self.data = merged
        self.name: str = str(merged["name"])
        self.repo: str = str(merged.get("repo") or f"fake:{self.name}")
        self.pr: int = int(merged.get("pr") or 1)
        self.title: str = str(merged.get("title") or "")
        self.body: str = str(merged.get("body") or "")
        self.base_sha: str = str(merged.get("base_sha") or "b" * 40)
        self.head_sha: str = str(merged.get("head_sha") or "a" * 40)
        self.ref: str = str(merged.get("ref") or "feature")
        self.default_branch: str = str(merged.get("default_branch") or "main")
        self.files: dict[str, str] = dict(merged.get("files") or {})
        self.base_files: dict[str, str] = dict(merged.get("base_files") or {})
        self.diff: str = str(merged.get("diff") or "")
        self.ci: dict[str, Any] = dict(merged.get("ci") or {})
        self.comments: list[dict[str, Any]] = list(merged.get("comments") or [])

    def snapshot(self) -> Any:
        """Build the :class:`PRSnapshot` a phase sees.

        Field names come from the real model: `number`, and `head`/`base` as :class:`GitRef`
        objects rather than bare shas. `ci` is required, so an absent fixture CI becomes
        `pending` rather than a missing field.
        """
        from vigil.forge.diff import parse_unified_diff
        from vigil.models import GitRef, PRSnapshot

        files = parse_unified_diff(self.diff) if self.diff else []
        return PRSnapshot(
            repo=self.repo,
            number=self.pr,
            title=self.title,
            body=self.body,
            author=str(self.data.get("author") or "octocat"),
            author_association=str(self.data.get("author_association") or "CONTRIBUTOR"),
            base=GitRef(repo=self.repo, ref=self.default_branch, sha=self.base_sha),
            head=GitRef(repo=self.repo, ref=self.ref, sha=self.head_sha),
            is_fork=bool(self.data.get("is_fork", False)),
            maintainer_can_modify=bool(self.data.get("maintainer_can_modify", True)),
            draft=bool(self.data.get("draft", False)),
            files=files,
            labels=[str(x) for x in (self.data.get("labels") or [])],
            ci=self.ci_state(),
            merge_base_sha=self.base_sha,
        )

    def ci_state(self) -> Any:
        """The fixture's CI state as the model requires it (a Literal, with a job list)."""
        from vigil.models import CIJob, CIState

        raw = str(self.ci.get("state") or "pending")
        # The model's vocabulary. This set listed "unknown", which CIState rejects, so a fixture with
        # an unrecognised CI state raised a ValidationError instead of degrading to "none".
        allowed = {"success", "failure", "pending", "error", "none"}
        jobs = [
            CIJob(
                id=int(j.get("id") or i + 1),
                name=str(j.get("name") or f"job{i + 1}"),
                failed_step=j.get("failed_step"),
                log_tail=str(j.get("log_tail") or ""),
            )
            for i, j in enumerate(self.ci.get("jobs") or [])
            if isinstance(j, dict)
        ]
        return CIState(state=raw if raw in allowed else "none", failed_jobs=jobs)  # type: ignore[arg-type]


def load_fixture(name: str = "fx00", root: Path | None = None) -> Fixture:
    """Load ``fixtures/<name>/fixture.json``, falling back to an empty fixture."""
    base = Path(root) if root is not None else FIXTURE_ROOT
    path = base / name / "fixture.json"
    if not path.exists():
        if name == "fx00":
            return Fixture({})
        raise PermanentError("fixture", None, f"no such fixture: {path}")
    return Fixture(json.loads(path.read_text(encoding="utf-8")))


def _review_id_of(handle: Any) -> str | None:
    """The id of a review handle: ``review_id`` (the model's field), or ``id`` for a bare dict-like."""
    rid = getattr(handle, "review_id", None)
    if rid is None:
        rid = getattr(handle, "id", None)
    return None if rid is None else str(rid)


class FixtureForge:
    """Serves a fixture and records every call, in order."""

    def __init__(self, fixture: Fixture) -> None:
        self.fixture = fixture
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pending_reviews: list[dict[str, Any]] = []
        self.submitted: list[dict[str, Any]] = []
        self.pushed: list[dict[str, Any]] = []
        self.check_runs: list[dict[str, Any]] = []
        self.labels: list[list[str]] = []
        self._next_review = 1

    # -- recording -------------------------------------------------------------
    def _rec(self, name: str, **kw: Any) -> None:
        self.calls.append((name, kw))

    def called(self, name: str) -> int:
        return sum(1 for n, _ in self.calls if n == name)

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

    # -- reads -----------------------------------------------------------------
    async def whoami(self) -> str:
        self._rec("whoami")
        return "vigil-bot-fake"

    async def permission_of(self, repo: str, user: str) -> str:
        self._rec("permission_of", repo=repo, user=user)
        return "write" if user == "vigil-bot-fake" else "read"

    async def get_pr(self, repo: str, pr: int) -> Any:
        self._rec("get_pr", repo=repo, pr=pr)
        return self.fixture.snapshot()

    async def get_file(self, repo: str, sha: str, path: str) -> bytes | None:
        self._rec("get_file", repo=repo, sha=sha, path=path)
        table = self.fixture.files if sha == self.fixture.head_sha else self.fixture.base_files
        text = table.get(path)
        return None if text is None else text.encode("utf-8")

    async def get_ci_state(self, repo: str, sha: str) -> Any:
        self._rec("get_ci_state", repo=repo, sha=sha)
        return self.fixture.ci_state()

    async def get_ci_logs(self, repo: str, sha: str) -> Any:
        return await self.get_ci_state(repo, sha)

    async def get_ref_head(self, repo: str, ref: str) -> str:
        self._rec("get_ref_head", repo=repo, ref=ref)
        return self.fixture.head_sha

    async def find_marker(self, repo: str, pr: int, marker: str) -> bool:
        self._rec("find_marker", repo=repo, pr=pr, marker=marker)
        return any(marker in str(c.get("body", "")) for c in self.fixture.comments)

    async def find_pending_reviews(self, repo: str, pr: int, marker: str) -> list[str]:
        """Ids of this bot's PENDING reviews whose body carries ``marker`` (the abort reconcile)."""
        self._rec("find_pending_reviews", repo=repo, pr=pr, marker=marker)
        return [str(r["id"]) for r in self.pending_reviews if marker and marker in str(r.get("body", ""))]

    # -- writes ----------------------------------------------------------------
    async def create_pending_review(self, draft: Any) -> Any:
        self._rec("create_pending_review", comments=len(getattr(draft, "comments", []) or []))
        rid = f"rev_{self._next_review}"
        self._next_review += 1
        payload = {
            "id": rid,
            "comments": [c.model_dump(mode="json") for c in getattr(draft, "comments", []) or []],
            # `ReviewDraft` carries `summary_md`; reading `body` (which it does not have) stored "" and
            # made every review invisible to a search by marker.
            "body": str(getattr(draft, "summary_md", "") or getattr(draft, "body", "") or ""),
        }
        self.pending_reviews.append(payload)
        from vigil.models import ReviewHandle

        # `review_id`, not `id`, and an uppercase state: the model is the contract, and a fixture
        # that bends it would let a real mismatch hide behind a green test.
        return ReviewHandle(review_id=rid, state="PENDING")

    async def submit_review(
        self, handle: Any, body: str, *, accept_heads: Any = None, commit_gate: Any = None
    ) -> Any:
        rid = _review_id_of(handle)
        self._rec("submit_review", review_id=rid, body_len=len(body or ""))
        self.submitted.append({"id": rid, "body": body})
        return handle

    async def delete_pending_review(self, handle: Any) -> None:
        # This read `handle.id`, a field `ReviewHandle` does not have, so every delete matched
        # nothing and the fake reported success while the pending review stayed put. A fake that
        # cannot fail the way production fails hides exactly the bug it exists to catch.
        rid = _review_id_of(handle)
        self._rec("delete_pending_review", review_id=rid)
        before = len(self.pending_reviews)
        self.pending_reviews = [r for r in self.pending_reviews if r["id"] != rid]
        if len(self.pending_reviews) == before:
            raise PermanentError("forge", 404, f"no pending review {rid!r}")

    async def push_commit(
        self,
        repo: str,
        branch: str,
        parent_sha: str,
        files: dict[str, bytes],
        message: str,
        *,
        commit_gate: Any = None,
    ) -> str:
        self._rec("push_commit", branch=branch, parent=parent_sha, files=sorted(files), message=message[:200])
        sha = "c" * 40
        self.pushed.append({"branch": branch, "parent": parent_sha, "files": sorted(files), "sha": sha})
        return sha

    async def upsert_check_run(self, repo: str, sha: str, run: Any) -> str:
        self._rec("upsert_check_run", sha=sha, status=getattr(run, "status", None))
        self.check_runs.append({"sha": sha, "run": run})
        return f"cr_{len(self.check_runs)}"

    async def add_labels(self, repo: str, pr: int, labels: list[str]) -> None:
        self._rec("add_labels", labels=list(labels))
        self.labels.append(list(labels))

    async def open_issue(self, repo: str, title: str, body: str) -> int:
        self._rec("open_issue", title=title)
        return 1

    async def request_reviewers(self, repo: str, pr: int, users: list[str]) -> None:
        self._rec("request_reviewers", users=list(users))

    async def open_pr(self, repo: str, head: str, base: str, title: str, body: str) -> int:
        self._rec("open_pr", head=head, base=base, title=title)
        return 99

    def bind(self, cancel: Any) -> "FixtureForge":
        self._rec("bind")
        return self


class ForbiddenForge:
    """A forge whose only purpose is to prove that some calls never happen.

    Every method records and then raises, so a test can assert that a tool was *attempted* and
    refused, rather than silently absent.
    """

    def __init__(self) -> None:
        self.attempts: list[str] = []

    def _forbid(self, name: str) -> None:
        self.attempts.append(name)
        raise PermanentError("forge", None, f"{name} must never be called by Vigil")

    async def merge_pr(self, *a: Any, **kw: Any) -> None:
        self._forbid("merge_pr")

    async def approve(self, *a: Any, **kw: Any) -> None:
        self._forbid("approve")

    async def delete_branch(self, *a: Any, **kw: Any) -> None:
        self._forbid("delete_branch")


__all__ = ["DEFAULT_FIXTURE", "FIXTURE_ROOT", "Fixture", "FixtureForge", "ForbiddenForge", "load_fixture"]
