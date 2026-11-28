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

    # -- reads: delegated ------------------------------------------------------
    def __getattr__(self, name: str) -> Any:
        """Delegate everything not explicitly shadowed to the real forge.

        `__getattr__` only fires for names not found on the instance, so every write above is
        intercepted and every read falls through.
        """
        return getattr(self.inner, name)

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
