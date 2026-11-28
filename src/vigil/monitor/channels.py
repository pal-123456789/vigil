"""The out-of-band kill channels (MOD-14 §5.6).

A killer may not have an HTTP connection, or the run may be wedged in a way that makes one useless.
Two file-based channels cover that:

* ``~/.vigil/STOP``             -- a latch: every run stops, and every later run stops too.
* ``~/.vigil/kill/<run_id>``    -- one run stops.

These are polled, not watched, because a poll has no failure mode where an event is missed and the
agent keeps running. The cost is up to one poll interval of latency, which is the honest trade: a
run that dies within 200 ms of `touch ~/.vigil/STOP` is a run a human can actually stop.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vigil.cancel import CancelRegistry

#: The latch file that stops everything, including runs that start later.
STOP_NAME = "STOP"
#: Per-run kill requests.
KILL_DIR = "kill"


def stop_path(home: Path) -> Path:
    return Path(home) / STOP_NAME


def kill_path(home: Path, run_id: str) -> Path:
    """The per-run kill file. The run id is validated so it cannot escape the directory."""
    if not run_id or any(ch in run_id for ch in ("/", "\\", "\x00", ".")):
        raise ValueError("invalid run id")
    return Path(home) / KILL_DIR / run_id


def request_kill(home: Path, run_id: str | None = None, *, latch: bool = False, reason: str = "") -> Path:
    """Ask for a stop by writing a file. Returns the path written.

    Writing a file needs no protocol, no port and no permission beyond the filesystem, which is
    exactly why this channel exists as well as the HTTP one.
    """
    base = Path(home)
    if latch:
        p = stop_path(base)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(reason or "operator stop", encoding="utf-8")
        return p
    if run_id is None:
        raise ValueError("either a run id or latch=True is required")
    p = kill_path(base, run_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(reason or "operator stop", encoding="utf-8")
    return p


def clear_latch(home: Path) -> bool:
    """Remove the STOP latch. Returns True when one was removed."""
    p = stop_path(home)
    if p.exists():
        p.unlink()
        return True
    return False


class ChannelPoller:
    """Polls the kill files and fires the registry. Cheap enough to run every 200 ms."""

    def __init__(
        self,
        *,
        home: Path,
        cancels: "CancelRegistry",
        reason_clip: int = 200,
    ) -> None:
        self.home = Path(home)
        self.cancels = cancels
        self.reason_clip = reason_clip
        self.polls = 0
        self.fired: list[tuple[str, str]] = []

    def poll(self, running: list[str]) -> list[tuple[str, str]]:
        """One pass. Returns ``[(run_id, channel)]`` for what it fired, so the caller can record it.

        A latch stops every running run AND marks the registry root, so a run that starts after the
        latch still stops.
        """
        self.polls += 1
        fired: list[tuple[str, str]] = []
        latch = stop_path(self.home)
        if latch.exists():
            reason = self._read(latch) or "kill latch"
            self.cancels.root.fire(reason, "kill_file")
            for run_id in self.cancels.fire_all(reason, "kill_file"):
                fired.append((run_id, "kill_file"))
            return fired
        for run_id in running:
            try:
                path = kill_path(self.home, run_id)
            except ValueError:
                continue
            if not path.exists():
                continue
            reason = self._read(path) or "kill file"
            row = self.cancels.fire(run_id, reason, "kill_file")
            if row == "fired":
                fired.append((run_id, "kill_file"))
        self.fired.extend(fired)
        return fired

    def _read(self, path: Path) -> str:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return ""
        cleaned = "".join(ch for ch in text if ch.isprintable()).strip()
        return cleaned[: self.reason_clip]


__all__ = [
    "KILL_DIR",
    "STOP_NAME",
    "ChannelPoller",
    "clear_latch",
    "kill_path",
    "request_kill",
    "stop_path",
]
