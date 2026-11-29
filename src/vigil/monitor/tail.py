"""Follow trace files and publish them to the bus (MOD-13 §5.7, F6).

The problem this solves is a process boundary. `RunContext` publishes to an `EventBus`, but the bus
lives in the process that owns it: run `vigil run` in one terminal and `vigil monitor` in another and
they share nothing. The events do reach disk, because the trace is written first and is the real
record -- so the monitor follows the FILE.

Three details make that robust:

* **Byte offsets, not line counts.** A trace is appended to, so remembering how far we read is
  enough, and a re-read of the same bytes is impossible.
* **A partial line is left alone.** A writer may be mid-append; the tailer keeps the incomplete
  remainder and joins it to whatever arrives next. Publishing half a JSON line would put a broken
  event on the dashboard.
* **Dedupe by (run_id, seq).** Even if a file is re-read, a chained event is published once. A
  viewer that shows the same event twice looks broken.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vigil.events import Event
    from vigil.monitor.bus import EventBus

#: Trace files this tailer will follow.
TRACE_SUFFIXES = (".jsonl",)


@dataclass
class TailedFile:
    """How far one trace file has been read."""

    path: Path
    offset: int = 0
    #: The bytes after the last newline, waiting for the rest of the line.
    remainder: bytes = b""
    #: (st_mtime_ns, st_size) when we last looked. A replacement file of exactly the same size leaves
    #: the offset on a line boundary, so it is indistinguishable from "no new bytes" by size alone and
    #: the new run was never shown. The modification time sees it.
    stamp: tuple[int, int] = (0, 0)
    #: The run this file last carried. Remembered because `_forget_for` re-read the file to learn it,
    #: and the trigger is a TRUNCATION -- so when the tailer polls while the file is empty (a plain
    #: open("w") window, or a writer truncating a file whose every line was torn) there was nothing to
    #: parse, the run was never forgotten, and the refilled events were then suppressed as duplicates
    #: and never shown.
    run_id: str = ""
    events: int = 0
    errors: int = 0


@dataclass
class TailStats:
    """For the dashboard footer and for tests."""

    files: int = 0
    published: int = 0
    duplicate: int = 0
    malformed: int = 0
    seen: int = field(default=0)


class TraceTailer:
    """Polls a trace directory and publishes new events to a bus."""

    def __init__(
        self,
        *,
        bus: "EventBus",
        traces_dir: Path | str,
        on_run: Any = None,
    ) -> None:
        self.bus = bus
        self.traces = Path(traces_dir)
        self._files: dict[Path, TailedFile] = {}
        #: (run_id, seq) of everything already published, so a re-read cannot duplicate.
        self._published: set[tuple[str, int]] = set()
        self._on_run = on_run
        self.stats = TailStats()
        #: Bound on the dedupe set and how many runs it remembers. See `_prune_published`.
        self.max_published = 100_000
        self.max_runs = 32
        #: What the tailer has learned about each run it has read, so `/runs` can list runs this
        #: process did not start. Without it the event stream is live but the run list is empty,
        #: which reads as "nothing is happening" beside a stream full of activity.
        self.seen_runs: dict[str, dict[str, Any]] = {}
        #: What the tailer has learned about each run it has read, so `/runs` can list runs this
        #: process did not start. Without it the event stream is live but the run list is empty,
        #: which reads as "nothing is happening" beside a stream full of activity.
        self.seen_runs: dict[str, dict[str, Any]] = {}

    # -- one pass --------------------------------------------------------------
    def poll(self) -> int:
        """Read whatever is new. Returns how many events were published this pass."""
        published = 0
        for path in self._candidates():
            state = self._files.get(path)
            if state is None:
                state = TailedFile(path=path, offset=self._first_offset(path))
                self._files[path] = state
            published += self._read_new(state)
        self.stats.files = len(self._files)
        return published

    @staticmethod
    def _first_offset(path: Path) -> int:
        """Where to start reading a file we have not seen: the beginning.

        Not the end. Starting at the end would skip a run that finished before the monitor
        looked, which is exactly the run a viewer most wants to see.
        """
        return 0

    def _candidates(self) -> list[Path]:
        """Every trace file under the directory. A missing directory is not an error."""
        if not self.traces.exists():
            return []
        out: list[Path] = []
        for path in self.traces.rglob("*"):
            if path.is_file() and path.suffix in TRACE_SUFFIXES:
                out.append(path)
        # Sorted so a test is deterministic and the dashboard fills in a stable order.
        return sorted(out)

    def _read_new(self, state: TailedFile) -> int:
        """Read from the remembered offset to the end of the file."""
        try:
            st = state.path.stat()
            size = st.st_size
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return 0
        # Same size, no new bytes by the offset, but the file CHANGED: a replacement of identical
        # length. Size alone cannot see that -- the offset lands on a line boundary -- so a new
        # run whose file happens to be byte-for-byte the same length was never shown. The
        # modification time sees it.
        same_size_replaced = bool(state.stamp and stamp != state.stamp and size == state.offset)
        state.stamp = stamp
        shrunk = size < state.offset
        if shrunk or same_size_replaced or not self._offset_is_line_start(state.path, state.offset):
            # The file was truncated, replaced, or REWRITTEN IN PLACE -- which is what `TraceWriter`
            # does when it repairs a torn tail and appends. `size < offset` alone missed that case,
            # because the repaired file is LARGER: the tailer then read from the middle of an event,
            # lost it and counted one malformed.
            #
            # The test is whether our offset still sits at a LINE BOUNDARY. An ordinary append keeps
            # it; a rewrite does not. That is precise, unlike comparing the first bytes, which change
            # whenever an incomplete first line is finally completed.
            # Forget the old run's sequences ONLY when the file now carries a DIFFERENT run. A
            # shrink normally means "a new run reused the path", and its early events -- which reuse
            # low sequence numbers -- would otherwise be suppressed as duplicates of the previous
            # run's. But it can also be the SAME run being rewritten, and then forgetting republishes
            # events the viewer has already seen: a run of four events appeared on the bus as
            # [0,1,2,3,0,1]. The remembered run id decides, and it survives an empty file, so the
            # truncate-to-zero window no longer suppresses the refill either.
            previous = state.run_id
            current = self._run_id_of(state.path)
            if shrunk and previous and current and current != previous:
                self._forget_for(state.path)
            if current:
                state.run_id = current
            state.offset = 0
            state.remainder = b""
        if size == state.offset:
            return 0

        try:
            with state.path.open("rb") as handle:
                handle.seek(state.offset)
                chunk = handle.read()
        except OSError:
            return 0
        state.offset += len(chunk)

        data = state.remainder + chunk
        lines = data.split(b"\n")
        # The last element is either empty (the chunk ended on a newline) or an incomplete line.
        state.remainder = lines.pop() if lines else b""

        published = 0
        for raw in lines:
            if not raw.strip():
                continue
            if self._publish_line(raw, state):
                published += 1
        self.stats.published += published
        return published

    @staticmethod
    def _run_id_of(path: Path) -> str:
        """The run id in a file's first line, or "" when it cannot be read.

        An empty file during a truncation window returns "" rather than raising, which is why the
        caller keeps the last known id instead of trusting this one blindly.
        """
        try:
            first = path.read_bytes().split(b"\n", 1)[0]
            return str(json.loads(first).get("run_id") or "")
        except Exception:  # noqa: BLE001 - an empty or torn file has nothing to say
            return ""

    def _forget_for(self, path: Path) -> None:
        """Drop dedupe memory for one file's run, read from its first line if it still has one."""
        try:
            first = path.read_bytes().split(b"\n", 1)[0]
            run_id = str(json.loads(first).get("run_id") or "")
        except Exception:  # noqa: BLE001 - a file we cannot parse has nothing to forget
            return
        if not run_id:
            return
        self._published = {k for k in self._published if k[0] != run_id}

    @staticmethod
    def _offset_is_line_start(path: Path, offset: int) -> bool:
        """True when ``offset`` sits just after a newline -- or at the beginning.

        This is what distinguishes "the file was appended to" from "the file was rewritten": after a
        repair the byte before our offset is whatever the truncation left, not a newline.
        """
        if offset <= 0:
            return True
        try:
            with path.open("rb") as handle:
                handle.seek(offset - 1)
                return handle.read(1) == b"\n"
        except OSError:
            return True

    def _publish_line(self, raw: bytes, state: TailedFile) -> bool:
        """Turn one JSON line into an Event and publish it once."""
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            state.errors += 1
            self.stats.malformed += 1
            return False
        if not isinstance(payload, dict):
            state.errors += 1
            self.stats.malformed += 1
            return False

        run_id = str(payload.get("run_id") or "")
        raw_seq = payload.get("seq")
        seq = int(raw_seq) if isinstance(raw_seq, int) else -1
        key = (run_id, seq)
        if seq >= 0 and key in self._published:
            self.stats.duplicate += 1
            return False

        # The file holds exactly the event envelope, so it validates as one. Validating also means a
        # corrupt line is rejected here rather than drawn as a broken row.
        from vigil.events import Event

        try:
            event: "Event" = Event.model_validate(payload)
        except Exception:  # noqa: BLE001 - a line that is not an event is not fatal
            state.errors += 1
            self.stats.malformed += 1
            return False

        if seq >= 0:
            self._published.add(key)
            self._prune_published()
        info = self.seen_runs.setdefault(
            run_id, {"run_id": run_id, "phase": "", "status": "running", "seq": -1, "events": 0, "ts": ""}
        )
        info["events"] += 1
        info["seq"] = max(int(info["seq"]), seq)
        info["ts"] = str(payload.get("ts") or info["ts"])
        phase = str(payload.get("phase") or "")
        if phase:
            info["phase"] = phase
        kind = str(payload.get("kind") or "")
        data = payload.get("data") or {}
        if kind == "run_start" and isinstance(data, dict):
            # The run's identity, from the trigger it recorded: the dashboard listed every trace-only run
            # as `#0` with no repository because nothing read it.
            trigger = data.get("trigger") or {}
            if isinstance(trigger, dict):
                info["repo"] = str(trigger.get("repo") or "")
                info["pr"] = int(trigger.get("pr") or 0)
            info["mode"] = str(data.get("mode") or "")
        elif kind == "run_end" and isinstance(data, dict):
            info["status"] = str(data.get("status") or "done")
            info["review_state"] = str(data.get("review_state") or "")
        elif kind == "seal" and isinstance(data, dict):
            info["sealed"] = True
            info["key_kind"] = str(data.get("key_kind") or "none")
        elif kind in ("kill_requested", "cancelled"):
            info["killed"] = True
        self.stats.seen += 1
        state.events += 1
        self.bus.publish(event)
        if self._on_run is not None:
            try:
                self._on_run(event)
            except Exception:  # noqa: BLE001 - a callback must not break the tail
                pass
        return True

    def _prune_published(self) -> None:
        """Drop dedupe memory for runs that are no longer interesting.

        A server runs for days, and one `(run_id, seq)` tuple per event forever is a leak. The
        newest runs are kept -- a viewer can only follow so many -- plus anything the ring still
        holds, so an event that could be re-read stays suppressed.
        """
        if len(self._published) <= self.max_published:
            return
        ordered = sorted(set(self.bus.known_runs()) | set(self.seen_runs))
        alive = set(ordered[-self.max_runs :]) if ordered else set()
        self._published = {k for k in self._published if k[0] in alive}

    def runs(self) -> list[dict[str, Any]]:
        """The runs this tailer has read, newest activity first."""
        return sorted(self.seen_runs.values(), key=lambda r: str(r.get("ts", "")), reverse=True)

    # -- lifecycle -------------------------------------------------------------
    def reset(self) -> None:
        """Forget every offset, so a replay re-reads from the start."""
        self._files.clear()
        self._published.clear()

    def close(self) -> None:
        self._files.clear()


__all__ = ["TRACE_SUFFIXES", "TailStats", "TailedFile", "TraceTailer"]
