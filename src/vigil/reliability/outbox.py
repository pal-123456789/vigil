"""A durable outbox for reviews whose write failed (MOD-15 §4).

The problem it solves is narrow and real: the review is COMPOSED successfully and the POST fails. The
findings were the expensive part and they must not evaporate because a socket closed.

Three properties, and each is the reason a simpler design is wrong:

* **Durable before it is acknowledged.** An item is appended and flushed to disk BEFORE the caller is
  told it was stored. An in-memory queue that reports success and then dies has lost the work while
  claiming to have saved it, which is worse than refusing.
* **Idempotent on retry by carrying the effect key.** The item stores the same `idem_key` the effects
  ledger uses, so a flush that races a successful write cannot post the review twice. Storing the draft
  without its key would make retrying unsafe, and an unsafe retry is one nobody dares run.
* **Bounded, and honest about giving up.** An item that has failed `max_attempts` times stays in the
  file with its last error and is reported as exhausted rather than silently deleted or retried forever.
  A dropped item is an invisible failure, and this project treats those as the worst kind.

JSONL, one item per line, so a torn final line costs at most one item and the file stays appendable.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: The default number of failures after which an item is kept but no longer retried automatically.
DEFAULT_MAX_ATTEMPTS = 5


@dataclass
class OutboxItem:
    """One review that could not be written."""

    id: str
    run_id: str
    repo: str
    pr: int
    head_sha: str
    summary_md: str
    #: The comments, as plain dictionaries so the file is readable and version-stable.
    comments: list[dict[str, Any]] = field(default_factory=list)
    #: The effects-ledger key. This is what makes a retry safe.
    idem_key: str = ""
    #: Monotonic seconds at write time, for ordering. Not a timestamp, so two machines do not disagree.
    created_at: float = 0.0
    attempts: int = 0
    last_error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OutboxItem:
        """Rebuild from a stored line, ignoring keys a newer version may have added."""
        keep = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in raw.items() if k in keep})


class Outbox:
    """An append-only JSONL file of pending writes, plus the operations a flush needs.

    There is deliberately NO `exhausted` property on the item: the threshold belongs to the Outbox
    (`max_attempts`), and an accessor on the item would have to hardcode the default and could disagree
    with the thing that actually decides.
    """

    def __init__(self, root: Path, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> None:
        self.dir = Path(root) / "outbox"
        self.path = self.dir / "pending.jsonl"
        self.max_attempts = max_attempts

    # -- writing ---------------------------------------------------------------
    def write(
        self,
        *,
        run_id: str,
        repo: str,
        pr: int,
        head_sha: str,
        summary_md: str,
        comments: list[dict[str, Any]] | None = None,
        idem_key: str = "",
        now: float | None = None,
        item_id: str = "",
    ) -> OutboxItem:
        """Append one item and FLUSH it before returning.

        The flush is the point. A caller told "saved" must be able to die immediately afterwards without
        losing anything, which is exactly the situation this class exists for.
        """
        stamp = float(now if now is not None else time.monotonic())

        # The id is derived from the IDENTITY, not from the clock. Two reasons, both of which were bugs:
        #
        #  * a millisecond timestamp collides as soon as two failures land together, and the id is
        #    user-facing (`vigil outbox list`), so two different reviews became indistinguishable;
        #  * more seriously, nothing consulted `idem_key` on the way IN, so the same effect could be
        #    queued twice and flushed twice -- posting the review twice. That is the mirror of the
        #    failure this class exists to prevent, and the stored key was supposed to stop it but was
        #    only ever passed to the sender.
        #
        # Deriving the id from (run, repo, pr, head, key) makes a duplicate write land on the SAME id,
        # and the early return below turns it into a no-op. The key is what makes it idempotent; using
        # it as the identity is what makes the check possible at all.
        identity = f"{run_id}|{repo}|{int(pr)}|{head_sha}|{idem_key}"
        derived = "ob_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        wanted = item_id or derived

        existing = next((i for i in self.pending() if i.id == wanted), None)
        if existing is not None:
            # Already queued. Returning the existing item rather than appending a duplicate is what
            # makes `write` idempotent, which is what the idem_key promised.
            return existing

        item = OutboxItem(
            id=wanted,
            run_id=run_id,
            repo=repo,
            pr=int(pr),
            head_sha=head_sha,
            summary_md=summary_md,
            comments=list(comments or []),
            idem_key=idem_key,
            created_at=stamp,
        )
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(item.as_dict(), sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return item

    # -- reading ---------------------------------------------------------------
    def pending(self) -> list[OutboxItem]:
        """Every item, oldest first. A torn final line is skipped rather than fatal."""
        if not self.path.exists():
            return []
        out: list[OutboxItem] = []
        for line in self.path.read_bytes().split(b"\n"):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            if isinstance(raw, dict):
                out.append(OutboxItem.from_dict(raw))
        return sorted(out, key=lambda i: (i.created_at, i.id))

    def retryable(self) -> list[OutboxItem]:
        """The items a flush should attempt: everything that has not exhausted its attempts."""
        return [item for item in self.pending() if item.attempts < self.max_attempts]

    def exhausted(self) -> list[OutboxItem]:
        """Items that have given up. Kept and reported, never deleted."""
        return [item for item in self.pending() if item.attempts >= self.max_attempts]

    def counts(self) -> dict[str, int]:
        items = self.pending()
        return {
            "pending": len(items),
            "retryable": sum(1 for i in items if i.attempts < self.max_attempts),
            "exhausted": sum(1 for i in items if i.attempts >= self.max_attempts),
        }

    # -- flushing --------------------------------------------------------------
    async def flush(self, send: Callable[[OutboxItem], Any], *, limit: int = 0) -> dict[str, Any]:
        """Attempt each retryable item once. Returns what happened.

        `send` is injected and may be sync or async. The item's own `idem_key` is available to it, so the
        sender can consult the effects ledger and skip a write that already landed -- which is what makes
        flushing safe at any time, including right after a crash that may have succeeded.
        """
        import inspect

        attempted = sent = failed = 0
        errors: list[dict[str, Any]] = []
        items = self.retryable()
        if limit:
            items = items[:limit]

        remaining: list[OutboxItem] = []
        touched: set[str] = set()
        for item in items:
            touched.add(item.id)
            attempted += 1
            try:
                result = send(item)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - a failed send is the normal case here
                item.attempts += 1
                item.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
                failed += 1
                errors.append({"id": item.id, "error": item.last_error, "attempts": item.attempts})
                remaining.append(item)
            else:
                sent += 1

        still = [i for i in self.pending() if i.id not in touched] + remaining
        self._rewrite(still)
        return {
            "attempted": attempted,
            "sent": sent,
            "failed": failed,
            "remaining": len(still),
            "errors": errors,
        }

    def _rewrite(self, items: list[OutboxItem]) -> None:
        """Replace the file by writing a temp file, fsyncing, then renaming.

        A rewrite that truncated first would lose everything if the process died mid-write, which for an
        outbox means losing the very work it was holding.
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for item in sorted(items, key=lambda i: (i.created_at, i.id)):
                handle.write(json.dumps(item.as_dict(), sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.path)

    def clear(self) -> int:
        """Remove everything, returning how many were removed.

        The count is returned so a caller cannot clear by accident and be unsure whether it did anything.
        """
        count = len(self.pending())
        if self.path.exists():
            self.path.unlink()
        return count


__all__ = ["DEFAULT_MAX_ATTEMPTS", "Outbox", "OutboxItem"]
