"""The registry of runs that are currently executing (MOD-01 §6.2).

The kill routes need one thing: for a given run id, the token to fire. This is where that mapping
lives. It is deliberately small and holds no authority of its own -- firing still goes through
`CancelRegistry`, so a route cannot invent a kill that the run's own gates do not honour.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ActiveRun:
    """One running run, as the dashboard sees it."""

    run_id: str
    phase: str = "INIT"
    status: str = "running"
    started_ts: str = ""
    repo: str = ""
    pr: int = 0
    mode: str = "offline"
    token: Any = None
    #: Free-form for the view: cost so far, findings so far, and so on.
    extra: dict[str, Any] = field(default_factory=dict)

    def view(self) -> dict[str, Any]:
        """A JSON-safe summary. Never includes the token."""
        return {
            "run_id": self.run_id,
            "phase": self.phase,
            "status": self.status,
            "started_ts": self.started_ts,
            "repo": self.repo,
            "pr": self.pr,
            "mode": self.mode,
            # Iterate a snapshot: the server calls view() on a request thread while the run's own
            # thread adds progress keys through RunManager.update(). Iterating the live dict raised
            # "dictionary changed size during iteration" and failed the whole /runs listing.
            # dict(...) copies in one C call, so it cannot interleave with an insert.
            **{k: v for k, v in dict(self.extra).items() if k != "token"},
        }


#: The fields `update()` may patch. An explicit list rather than `hasattr(run, key)`: that is also
#: true for the `view` method, `extra` and dunders like `__class__`, so a progress key with one of
#: those names replaced the method (every later view() then raised) or the extra dict. Those keys now
#: go to `extra`, like any other unknown key.
_PATCHABLE = frozenset({"phase", "status", "started_ts", "repo", "pr", "mode"})


class RunManager:
    """Tracks the runs in flight so a route can find one by id."""

    def __init__(self, cancels: Any = None) -> None:
        self._runs: dict[str, ActiveRun] = {}
        self._lock = threading.RLock()
        self.cancels = cancels

    def register(
        self,
        run_id: str,
        *,
        token: Any = None,
        phase: str = "INIT",
        repo: str = "",
        pr: int = 0,
        mode: str = "offline",
        started_ts: str = "",
    ) -> ActiveRun:
        with self._lock:
            run = ActiveRun(
                run_id=run_id,
                phase=phase,
                token=token,
                repo=repo,
                pr=pr,
                mode=mode,
                started_ts=started_ts,
            )
            self._runs[run_id] = run
            return run

    def update(self, run_id: str, **fields: Any) -> None:
        """Patch a run's visible state. Silently ignores an unknown run."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return
            for key, value in fields.items():
                if key == "token":
                    run.token = value
                elif key in _PATCHABLE:
                    setattr(run, key, value)
                else:
                    run.extra[key] = value

    def finish(self, run_id: str, status: str = "done") -> None:
        with self._lock:
            run = self._runs.get(run_id)
            if run is not None:
                run.status = status

    def get(self, run_id: str) -> ActiveRun | None:
        with self._lock:
            return self._runs.get(run_id)

    def active(self) -> list[ActiveRun]:
        with self._lock:
            return [r for r in self._runs.values() if r.status == "running"]

    def all(self) -> list[ActiveRun]:
        with self._lock:
            return list(self._runs.values())

    def running_ids(self) -> list[str]:
        return [r.run_id for r in self.active()]

    def fire(self, run_id: str, reason: str, channel: str, actor: str | None = None) -> str:
        """Fire the kill for one run through the registry that owns the semantics.

        Returns the registry's own verdict (`fired`, `duplicate`, `finishing`, `not_running`,
        `unknown`) rather than inventing one, so the route's answer is the truth a caller acts on.
        """
        if self.cancels is None:
            return "unknown"
        return str(self.cancels.fire(run_id, reason, channel, actor))

    def fire_all(self, reason: str, channel: str, actor: str | None = None) -> list[str]:
        if self.cancels is None:
            return []
        return list(self.cancels.fire_all(reason, channel, actor))


__all__ = ["ActiveRun", "RunManager"]
