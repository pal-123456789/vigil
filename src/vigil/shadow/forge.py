"""A forge that records what would have happened and does none of it.

Shadow mode's value is that it is SAFE, and safety here means the write cannot occur even if a phase
tries. So the mechanism is not a boolean the dispatcher checks -- it is a different object. `create_pending_review`
does not post; it appends to a list and returns a handle that says it is a shadow.

This is the same shape as the project's other containment choices: remove the capability rather than
guard it, because a guard can be refactored away and a missing method cannot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ShadowRecord:
    """One write that WOULD have happened."""

    action: str
    target: str
    detail: str = ""
    #: The exact payload, so the dry run can be reviewed rather than summarised.
    payload: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "target": self.target, "detail": self.detail, "payload": self.payload}


class ShadowForge:
    """Satisfies the forge interface for READS, and records every write instead of performing it.

    Reads are delegated to the real forge, because a shadow run that could not read would not render
    an accurate review -- and the whole point is to see the review you would get.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.records: list[ShadowRecord] = []

    # -- writes: recorded, never performed ------------------------------------
    async def create_pending_review(self, draft: Any) -> Any:
        comments = list(getattr(draft, "comments", []) or [])
        self.records.append(
            ShadowRecord(
                action="create_pending_review",
                target=f"{getattr(draft, 'repo', '?')}#{getattr(draft, 'pr', '?')}",
                detail=f"{len(comments)} comment(s)",
                payload={
                    "commit_id": str(getattr(draft, "commit_id", "")),
                    "summary_md": str(getattr(draft, "summary_md", "")),
                    "comments": [
                        {
                            "path": str(getattr(c, "path", "")),
                            "line": int(getattr(c, "line", 0) or 0),
                            "body": str(getattr(c, "body", "")),
                        }
                        for c in comments
                    ],
                },
            )
        )
        from vigil.models import ReviewHandle

        return ReviewHandle(
            review_id="SHADOW_0",
            state="PENDING",
            repo=getattr(draft, "repo", ""),
            pr=int(getattr(draft, "pr", 0) or 0),
        )

    async def submit_review(self, handle: Any, body: str, **kwargs: Any) -> Any:
        self.records.append(
            ShadowRecord(
                action="submit_review",
                target=str(getattr(handle, "review_id", "?")),
                detail=f"body {len(body)} chars",
                payload={"body": body},
            )
        )
        return handle

    async def delete_pending_review(self, handle: Any) -> None:
        self.records.append(
            ShadowRecord(action="delete_pending_review", target=str(getattr(handle, "review_id", "?")))
        )

    async def push_commit(self, *args: Any, **kwargs: Any) -> Any:
        # The plan forbids pushing at all; shadow mode must not imply it is available.
        self.records.append(
            ShadowRecord(action="push_commit", target="refused", detail="shadow mode never pushes")
        )
        return None

    # The other writes of the forge protocol. They were NOT intercepted: `__getattr__` delegated every
    # name not defined above, so `upsert_check_run` (bound by build_run for the commit status),
    # `add_labels`, `open_issue`, `request_reviewers` and `open_pr` reached the REAL forge in a mode
    # documented as "writes nothing". Harmless against a fixture; a publish against GitHub.
    async def upsert_check_run(self, repo: str, sha: str, run: Any) -> str:
        self.records.append(
            ShadowRecord(
                action="upsert_check_run",
                target=f"{repo}@{str(sha)[:12]}",
                detail=str(getattr(run, "state", "") or getattr(run, "status", "")),
                payload={"description": str(getattr(run, "description", ""))},
            )
        )
        return "SHADOW_CHECK"

    async def add_labels(self, repo: str, pr: int, labels: list[str]) -> None:
        self.records.append(
            ShadowRecord(action="add_labels", target=f"{repo}#{pr}", payload={"labels": list(labels)})
        )

    async def request_reviewers(self, repo: str, pr: int, users: list[str]) -> None:
        self.records.append(
            ShadowRecord(action="request_reviewers", target=f"{repo}#{pr}", payload={"users": list(users)})
        )

    async def open_issue(self, repo: str, title: str, body: str) -> int:
        self.records.append(ShadowRecord(action="open_issue", target=repo, detail=title[:120]))
        return 0

    async def open_pr(self, repo: str, head: str, base: str, title: str, body: str) -> int:
        self.records.append(ShadowRecord(action="open_pr", target=repo, detail=f"{head} -> {base}"))
        return 0

    def bind(self, cancel: Any) -> "ShadowForge":
        """Bind the READS to the cancel token; the shadow itself stays the object a phase holds."""
        binder = getattr(self.inner, "bind", None)
        if callable(binder):
            self.inner = binder(cancel)
        return self

    # -- reads: delegated, by NAME ---------------------------------------------
    #: The only attributes that reach the real forge. Everything else fails closed (AttributeError),
    #: so a write added to the forge protocol later cannot leak through a shadow run by default.
    READS = frozenset(
        {
            "whoami",
            "permission_of",
            "get_pr",
            "get_file",
            "get_ci_logs",
            "get_ci_state",
            "get_ref_head",
            "find_marker",
            "find_pending_reviews",
            "list_open_prs",
            "fixture",
        }
    )

    def __getattr__(self, name: str) -> Any:
        """Delegate a READ to the real forge; refuse every other name.

        `__getattr__` only fires for names not defined on this class, so the writes above are always
        intercepted. The allowlist is what makes an UNKNOWN name safe: it is not delegated.
        """
        if name in ShadowForge.READS:
            return getattr(self.inner, name)
        raise AttributeError(f"ShadowForge does not delegate {name!r}: only reads reach the real forge")

    def summary(self) -> dict[str, Any]:
        """What would have been written, for the report and the trace."""
        return {
            "shadow": True,
            "writes_attempted": len(self.records),
            "by_action": _count(self.records),
            "records": [r.as_dict() for r in self.records],
        }


def _count(records: list[ShadowRecord]) -> dict[str, int]:
    out: dict[str, int] = {}
    for record in records:
        out[record.action] = out.get(record.action, 0) + 1
    return out


def shadow_workspace(root: Path) -> Path:
    """Where a shadow run writes its rendered output. Nothing else is touched."""
    path = Path(root) / "shadow"
    path.mkdir(parents=True, exist_ok=True)
    return path


__all__ = ["ShadowForge", "ShadowRecord", "shadow_workspace"]
