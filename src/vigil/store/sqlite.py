"""The single-writer SQLite run store (MOD-01 §4.3, §5.6, §5.7).

One database for every run at ``$VIGIL_HOME/vigil.db``. It holds exactly what a run
needs to *resume and dedupe*: the run row, its checkpoints, the two-phase effects
ledger, the cross-process control inbox and the daily spend counter. History lives in
the trace JSONL (MOD-12); two stores of the same history can disagree, one cannot.

Durability and locking follow §5.7 literally:

* one connection per store, owned by the thread that opened it
  (``check_same_thread=True``); other processes open their own,
* ``autocommit=True`` so the store owns ``BEGIN IMMEDIATE`` / ``COMMIT``: the write
  lock is taken up front, which is the only form that waits on ``busy_timeout``
  instead of failing a deferred read-then-write upgrade (SQLite ``lang_transaction``),
* ``journal_mode=WAL`` (asserted, not hoped for), ``synchronous=NORMAL`` — ``FULL``
  when ``durability='power'`` — ``foreign_keys=ON`` and ``busy_timeout`` from settings,
* every multi-write operation is **one** ``BEGIN IMMEDIATE`` transaction; a lock that
  cannot be taken inside the busy timeout surfaces as ``StoreBusy``.

Money is integer micro-USD everywhere (never a float). Timestamps are the ISO strings
of the injected ``Clock``; this module never reads the wall clock itself. Because a
store call is sync and short, it cannot be interrupted by asyncio cancellation — a
write is atomic with respect to a kill for free (§5.7).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from vigil.errors import InvariantViolation, StoreBusy, StoreTooNew, VigilError
from vigil.protocols import Clock
from vigil.store.schema import LATEST_VERSION, MIGRATIONS, user_version
from vigil.util.canon import canon, canon_str, sha256_hex
from vigil.util.ids import is_run_id, new_run_id

if TYPE_CHECKING:  # structural only, keeps the store importable without pydantic models
    from vigil.config import Settings
    from vigil.models import BudgetLimits, Trigger

__all__ = [
    "CONTROL_ACTIONS",
    "DEFAULT_BUSY_MS",
    "DEFAULT_LEASE_S",
    "Checkpoint",
    "CheckpointTampered",
    "ControlRow",
    "EffectConflict",
    "EffectState",
    "RunExists",
    "RunNotFound",
    "RunRecord",
    "SqliteRunStore",
    "day_of",
    "iso_to_ms",
    "micros_to_usd",
    "open_store",
    "usd_to_micros",
]

#: Default ``busy_timeout`` in ms (MOD-01 §9 ``VIGIL_DB_BUSY_MS``).
DEFAULT_BUSY_MS = 5_000

#: Default lease length in seconds (MOD-01 §9 ``VIGIL_LEASE_S``); the watchdog renews
#: every ``lease_renew_s`` (2 s), so 10 s tolerates four missed heartbeats.
DEFAULT_LEASE_S = 10.0

#: Actions the v1 ``control`` channel carries. §4.3 constrains ``kind`` to ``'kill'``;
#: approvals are MOD-10's own tables (`approval_requests` / `approval_grants`).
CONTROL_ACTIONS: frozenset[str] = frozenset({"kill"})

#: Write-lock attempts a single call makes before raising ``StoreBusy``. The waiting is
#: done by SQLite's busy handler; one attempt is what the caller paid for.
_WRITE_ATTEMPTS = 1

_MICROS_PER_USD = Decimal(1_000_000)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_RUN_STATUSES: frozenset[str] = frozenset(
    {"running", "completed", "needs_human", "degraded", "aborted", "failed"}
)
_TERMINAL_STATUSES: frozenset[str] = _RUN_STATUSES - {"running"}
_PHASES: frozenset[str] = frozenset(
    {"INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY", "ACT", "SUMMARIZE", "ESCALATE", "DONE", "ABORTED"}
)
_EFFECT_STATUSES: frozenset[str] = frozenset({"pending", "done", "failed"})
_FORGES: frozenset[str] = frozenset({"fake", "github"})
_MODES: frozenset[str] = frozenset({"replay", "live", "offline"})

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OWNER_RE = re.compile(r"^(\d+)@(.+)$")


# --------------------------------------------------------------------------- #
# errors                                                                      #
# --------------------------------------------------------------------------- #
class RunNotFound(VigilError):
    """No ``runs`` row for that run id."""

    def __init__(self, run_id: str) -> None:
        super().__init__(f"unknown run {run_id}")
        self.run_id = run_id


class RunExists(InvariantViolation):
    """A ``runs`` insert collided with the run id or the dedupe index (§4.3)."""

    def __init__(self, run_id: str, detail: str = "") -> None:
        super().__init__("store.runs", f"run {run_id} already exists" + (f": {detail}" if detail else ""))
        self.run_id = run_id


class EffectConflict(InvariantViolation):
    """The ledger refused to move a row out of a state it must not leave."""

    def __init__(self, idem_key: str, status: str) -> None:
        super().__init__(
            "store.effect",
            f"idem_key {idem_key[:12]}... is {status}; refusing to overwrite the ledger row",
        )
        self.idem_key = idem_key
        self.status = status


class CheckpointTampered(InvariantViolation):
    """A checkpoint's stored ``state_json`` does not hash to its ``state_digest``.

    Raised instead of returning the state: a resume that silently accepts a mangled
    checkpoint is exactly the failure the digest exists to catch (§5.6).
    """

    def __init__(
        self, run_id: str, seq: int, expected: str, actual: str, *, anchor: str = "state_json"
    ) -> None:
        super().__init__(
            "store.checkpoint",
            f"checkpoint {run_id} seq {seq}: digest {expected[:12]} != {anchor} {actual[:12]}",
        )
        self.run_id = run_id
        self.seq = seq
        self.expected = expected
        self.actual = actual
        self.anchor = anchor


# --------------------------------------------------------------------------- #
# money (integer micro-USD)                                                   #
# --------------------------------------------------------------------------- #
def usd_to_micros(usd: Decimal | str | int) -> int:
    """Exact micro-USD for *usd*. ``float`` is refused: it is the drift bug this avoids.

    ``Decimal("0.123456")`` -> ``123456``; the conversion is exact for the six decimal
    places money has everywhere else in Vigil.
    """
    if isinstance(usd, bool) or not isinstance(usd, (Decimal, int, str)):
        raise TypeError(f"money must be Decimal|int|str, never {type(usd).__name__}")
    if isinstance(usd, Decimal):
        value = usd
    else:
        try:
            value = Decimal(usd)
        except ArithmeticError as exc:
            raise ValueError(f"not a decimal amount: {usd!r}") from exc
    if not value.is_finite():
        raise ValueError(f"money must be finite, got {usd!r}")
    micros = (value * _MICROS_PER_USD).to_integral_value(rounding=ROUND_HALF_UP)
    if micros < 0:
        raise ValueError(f"money must be >= 0, got {usd!r}")
    return int(micros)


def micros_to_usd(micros: int) -> Decimal:
    """``123456`` -> ``Decimal("0.123456")``, exactly (no float in the round trip)."""
    return Decimal(int(micros)).scaleb(-6)


# --------------------------------------------------------------------------- #
# timestamps (the clock's ISO strings, never the wall clock)                  #
# --------------------------------------------------------------------------- #
def iso_to_ms(stamp: str) -> int:
    """Epoch milliseconds for a UTC RFC 3339 timestamp such as ``2026-11-27T00:00:00.000Z``."""
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"timestamp must carry an offset: {stamp!r}")
    delta = moment.astimezone(UTC) - _EPOCH
    return delta.days * 86_400_000 + delta.seconds * 1_000 + delta.microseconds // 1_000


def day_of(stamp: str) -> str:
    """The ``YYYY-MM-DD`` day of an ISO date or timestamp (the ``spend_daily`` key)."""
    day = stamp.strip()[:10]
    if not _DAY_RE.match(day):
        raise ValueError(f"expected an ISO date or timestamp, got {stamp!r}")
    return day


# --------------------------------------------------------------------------- #
# rows                                                                        #
# --------------------------------------------------------------------------- #
class EffectState(str):
    """One ``effects`` row, carrying its own status as the string value.

    The declared protocol is ``effect_state(idem_key) -> str | None``, so the object
    *is* the status (``effect_state(k) == "done"`` holds) while the whole row is
    reachable as attributes (``.status``, ``.result``, ``.reason``, ``.attempts``, ...).
    """

    __slots__ = (
        "args_digest",
        "attempts",
        "call_id",
        "created_ts",
        "done_ts",
        "idem_key",
        "reason",
        "remote_ref",
        "result",
        "result_json",
        "run_id",
        "status",
        "tool",
    )

    def __new__(
        cls,
        *,
        idem_key: str,
        run_id: str,
        call_id: str,
        tool: str,
        args_digest: str,
        status: str,
        result_json: str | None,
        result: Any,
        remote_ref: str | None,
        attempts: int,
        reason: str | None,
        created_ts: str,
        done_ts: str | None,
    ) -> EffectState:
        row = super().__new__(cls, status)
        row.idem_key = idem_key
        row.run_id = run_id
        row.call_id = call_id
        row.tool = tool
        row.args_digest = args_digest
        row.status = status
        row.result_json = result_json
        row.result = result
        row.remote_ref = remote_ref
        row.attempts = attempts
        row.reason = reason
        row.created_ts = created_ts
        row.done_ts = done_ts
        return row

    def __repr__(self) -> str:
        return f"EffectState(status={self.status!r}, tool={self.tool!r}, idem_key={self.idem_key!r})"

    @property
    def is_done(self) -> bool:
        return self.status == "done"

    def to_dict(self) -> dict[str, Any]:
        return {
            "idem_key": self.idem_key,
            "run_id": self.run_id,
            "call_id": self.call_id,
            "tool": self.tool,
            "args_digest": self.args_digest,
            "status": self.status,
            "result_json": self.result_json,
            "result": self.result,
            "remote_ref": self.remote_ref,
            "attempts": self.attempts,
            "reason": self.reason,
            "created_ts": self.created_ts,
            "done_ts": self.done_ts,
        }


@dataclass(frozen=True, slots=True)
class ControlRow:
    """One consumed (or peeked) ``control`` row. ``action`` is §4.3's ``kind``."""

    id: int
    run_id: str
    kind: str
    channel: str
    reason: str
    actor: str | None
    created_ts: str
    consumed_ts: str | None

    @property
    def action(self) -> str:
        return self.kind


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A verified checkpoint: ``state`` is the parsed canonical JSON it was written from."""

    run_id: str
    seq: int
    attempt: int
    phase: str
    next_phase: str
    outcome: str
    state: dict[str, Any]
    state_json: str
    state_digest: str
    budget_json: str
    trace_seq: int
    trace_head: str
    created_ts: str

    def state_bytes(self) -> bytes:
        """The canonical bytes the digest was taken over (byte-identical replay's input)."""
        return self.state_json.encode("utf-8")


@dataclass(frozen=True, slots=True)
class RunRecord:
    """The ``runs`` row plus the two derivations resume needs (§5.6)."""

    run_id: str
    repo: str
    pr: int
    head_sha: str | None
    mode: str
    forge: str
    status: str
    phase: str
    attempt: int
    trace_path: str
    trace_seq: int
    trace_head: str | None
    cost_micros: int
    dedupe_key: str | None
    reasons: tuple[str, ...]
    owner_pid: int | None
    owner_host: str | None
    lease_until_ms: int | None
    created_ts: str
    updated_ts: str
    ended_ts: str | None
    trigger_json: str
    limits_json: str

    def lease_live(self, now_ms: int) -> bool:
        """§5.6: ``rec.lease_live(now_ms())`` — another process is still working on this run."""
        return self.lease_until_ms is not None and self.lease_until_ms > now_ms

    @property
    def owner(self) -> str | None:
        return owner_token(self.owner_pid, self.owner_host)

    @property
    def cost_usd(self) -> Decimal:
        return micros_to_usd(self.cost_micros)

    @property
    def terminal(self) -> bool:
        return self.status in _TERMINAL_STATUSES


# --------------------------------------------------------------------------- #
# row <-> object helpers                                                      #
# --------------------------------------------------------------------------- #
def owner_parts(owner: str | int) -> tuple[int | None, str]:
    """Split an owner token into the ``(owner_pid, owner_host)`` pair §4.3 stores.

    ``"4242@host"`` and ``"4242"`` carry a pid; anything else is kept verbatim as the
    host part, so a second owner is always distinguishable from the first.
    """
    if isinstance(owner, bool):
        raise TypeError("lease owner must be a pid or a non-empty str")
    if isinstance(owner, int):
        if owner <= 0:
            raise ValueError(f"lease owner pid must be > 0, got {owner}")
        return owner, ""
    if not isinstance(owner, str) or not owner:
        raise TypeError("lease owner must be a pid or a non-empty str")
    match = _OWNER_RE.match(owner)
    if match is not None:
        return int(match.group(1)), match.group(2)
    if owner.isdigit():
        return int(owner), ""
    return None, owner


def owner_token(pid: int | None, host: str | None) -> str | None:
    """Inverse of :func:`owner_parts` for a stored pair."""
    if pid is None:
        return host or None
    return f"{pid}@{host}" if host else str(pid)


def _owner_pair(row: sqlite3.Row) -> tuple[int | None, str]:
    pid = row["owner_pid"]
    return (int(pid) if pid is not None else None), str(row["owner_host"] or "")


def _as_status(status: str) -> str:
    if status not in _RUN_STATUSES:
        raise ValueError(f"unknown run status {status!r}; expected one of {sorted(_RUN_STATUSES)}")
    return status


def _as_phase(phase: str) -> str:
    if phase not in _PHASES:
        raise ValueError(f"unknown phase {phase!r}; expected one of {sorted(_PHASES)}")
    return phase


def _require_idem_key(idem_key: str) -> str:
    if not isinstance(idem_key, str) or len(idem_key) != 64:
        raise ValueError("idem_key must be a 64-character digest")
    return idem_key


def _require_day(day: str) -> str:
    if not isinstance(day, str) or not _DAY_RE.match(day):
        raise ValueError(f"day must be YYYY-MM-DD, got {day!r}")
    return day


def _ttl_ms(ttl_s: float) -> int:
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)):
        raise TypeError(f"ttl_s must be a number, got {type(ttl_s).__name__}")
    if ttl_s < 0:
        raise ValueError(f"ttl_s must be >= 0, got {ttl_s}")
    return round(float(ttl_s) * 1_000)


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _json_str_list(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise InvariantViolation("store.runs", f"reasons_json is not JSON: {exc}") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise InvariantViolation("store.runs", "reasons_json must be a JSON array of strings")
    return tuple(parsed)


def _run_from_row(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        run_id=str(row["run_id"]),
        repo=str(row["repo"]),
        pr=int(row["pr"]),
        head_sha=row["head_sha"],
        mode=str(row["mode"]),
        forge=str(row["forge"]),
        status=str(row["status"]),
        phase=str(row["phase"]),
        attempt=int(row["attempt"]),
        trace_path=str(row["trace_path"]),
        trace_seq=int(row["trace_seq"]),
        trace_head=row["trace_head"],
        cost_micros=int(row["cost_micros"]),
        dedupe_key=row["dedupe_key"],
        reasons=_json_str_list(row["reasons_json"]),
        owner_pid=int(row["owner_pid"]) if row["owner_pid"] is not None else None,
        owner_host=row["owner_host"],
        lease_until_ms=int(row["lease_until_ms"]) if row["lease_until_ms"] is not None else None,
        created_ts=str(row["created_ts"]),
        updated_ts=str(row["updated_ts"]),
        ended_ts=row["ended_ts"],
        trigger_json=str(row["trigger_json"]),
        limits_json=str(row["limits_json"]),
    )


def _checkpoint_from_row(row: sqlite3.Row) -> Checkpoint:
    state_json = str(row["state_json"])
    digest = sha256_hex(state_json.encode("utf-8"))
    stored = str(row["state_digest"])
    if digest != stored:
        raise CheckpointTampered(str(row["run_id"]), int(row["seq"]), stored, digest)
    try:
        parsed = json.loads(state_json)
    except ValueError as exc:
        raise InvariantViolation("store.checkpoint", f"state_json is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InvariantViolation("store.checkpoint", "state_json must be a JSON object")
    return Checkpoint(
        run_id=str(row["run_id"]),
        seq=int(row["seq"]),
        attempt=int(row["attempt"]),
        phase=str(row["phase"]),
        next_phase=str(row["next_phase"]),
        outcome=str(row["outcome"]),
        state=parsed,
        state_json=state_json,
        state_digest=stored,
        budget_json=str(row["budget_json"]),
        trace_seq=int(row["trace_seq"]),
        trace_head=str(row["trace_head"]),
        created_ts=str(row["created_ts"]),
    )


def _effect_from_row(row: sqlite3.Row) -> EffectState:
    raw = row["result_json"]
    result: Any = None
    if raw is not None:
        try:
            result = json.loads(str(raw))
        except ValueError as exc:
            raise InvariantViolation("store.effect", f"result_json is not JSON: {exc}") from exc
    return EffectState(
        idem_key=str(row["idem_key"]),
        run_id=str(row["run_id"]),
        call_id=str(row["call_id"]),
        tool=str(row["tool"]),
        args_digest=str(row["args_digest"]),
        status=str(row["status"]),
        result_json=None if raw is None else str(raw),
        result=result,
        remote_ref=row["remote_ref"],
        attempts=int(row["attempts"]),
        reason=row["reason"],
        created_ts=str(row["created_ts"]),
        done_ts=row["done_ts"],
    )


def _control_from_row(row: sqlite3.Row) -> ControlRow:
    return ControlRow(
        id=int(row["id"]),
        run_id=str(row["run_id"]),
        kind=str(row["kind"]),
        channel=str(row["channel"]),
        reason=str(row["reason"]),
        actor=row["actor"],
        created_ts=str(row["created_ts"]),
        consumed_ts=row["consumed_ts"],
    )


# --------------------------------------------------------------------------- #
# the store                                                                   #
# --------------------------------------------------------------------------- #
class SqliteRunStore:
    """``RunStore`` (MOD-00 §5, MOD-01 §4.3/§5.6/§5.7) over one SQLite file.

    Shows every method the protocol declares plus the surface resume, the fleet view
    and the budget guard need: ``create_run``, ``load``, ``save_checkpoint`` /
    ``load_checkpoint``, ``acquire_lease`` / ``renew_lease`` / ``release_lease`` /
    ``lease_is_live``, ``bump_attempt``, ``list_runs`` / ``runs_for`` / ``stale_runs``.
    """

    def __init__(
        self,
        path: str | Path,
        clock: Clock,
        *,
        busy_ms: int = DEFAULT_BUSY_MS,
        durability: Literal["process", "power"] = "process",
        lease_s: float = DEFAULT_LEASE_S,
        migrate: bool = True,
    ) -> None:
        if durability not in ("process", "power"):
            raise ValueError(f"durability must be 'process' or 'power', got {durability!r}")
        self._path = Path(path)
        self._clock = clock
        self._busy_ms = int(busy_ms)
        self._durability = durability
        self._lease_s = float(lease_s)
        self._in_tx = False
        self._closed = False
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._cx = sqlite3.connect(
            self._path,
            timeout=self._busy_ms / 1_000.0,
            autocommit=True,
            check_same_thread=True,
        )
        self._cx.row_factory = sqlite3.Row
        try:
            self._apply_pragmas()
            found = user_version(self._cx)
            if found > LATEST_VERSION:
                raise StoreTooNew(found, LATEST_VERSION)
            self._version = self.migrate() if migrate else found
        except BaseException:
            self._cx.close()
            self._closed = True
            raise

    @classmethod
    def from_settings(
        cls, settings: Settings, clock: Clock, *, path: str | Path | None = None
    ) -> SqliteRunStore:
        """Open ``$VIGIL_HOME/vigil.db`` with the store knobs from ``Settings`` (§9)."""
        db_path = Path(path) if path is not None else Path(settings.home) / "vigil.db"
        return cls(
            db_path,
            clock,
            busy_ms=int(settings.db_busy_ms),
            durability=settings.durability,
            lease_s=float(settings.lease_s),
        )

    # ------------------------------------------------------------------ #
    # lifecycle                                                           #
    # ------------------------------------------------------------------ #
    @property
    def path(self) -> Path:
        return self._path

    @property
    def schema_version(self) -> int:
        """``PRAGMA user_version`` of the open database."""
        return self._version

    def _apply_pragmas(self) -> None:
        """Per-connection pragmas, outside any transaction (§4.3)."""
        mode = self._cx.execute("PRAGMA journal_mode=WAL").fetchone()
        got = str(mode[0]).lower() if mode is not None else ""
        if got != "wal":
            raise InvariantViolation("store.wal", f"journal_mode is {got!r}; the store requires WAL")
        synchronous = "NORMAL" if self._durability == "process" else "FULL"
        self._cx.execute(f"PRAGMA synchronous={synchronous}")
        self._cx.execute("PRAGMA foreign_keys=ON")
        self._cx.execute(f"PRAGMA busy_timeout={int(self._busy_ms)}")

    def migrate(self) -> int:
        """Bring the schema to :data:`SCHEMA_VERSION`; idempotent, atomic per step.

        A database written by a newer build raises ``StoreTooNew`` — never a downgrade.
        The DDL and the ``user_version`` bump share one ``BEGIN IMMEDIATE`` transaction,
        so a crash mid-migration cannot leave a half-applied version (§5.7).
        """
        self._check_open()
        current = user_version(self._cx)
        if current > LATEST_VERSION:
            raise StoreTooNew(current, LATEST_VERSION)
        for version, statements in MIGRATIONS:
            if version <= current:
                continue
            with self._tx() as cx:
                for statement in statements:
                    cx.execute(statement)
                cx.execute(f"PRAGMA user_version={int(version)}")
            current = version
        self._version = current
        return current

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._cx.close()

    def __enter__(self) -> SqliteRunStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # plumbing                                                            #
    # ------------------------------------------------------------------ #
    def _check_open(self) -> None:
        if self._closed:
            raise InvariantViolation("store.closed", f"store {self._path} is closed")

    def _now(self) -> str:
        """The clock's current ISO timestamp — the only time source this module uses."""
        return self._clock.now_iso()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        """One ``BEGIN IMMEDIATE`` transaction per write path (§5.7).

        ``IMMEDIATE`` takes the write lock up front: a deferred transaction that reads
        and then writes cannot be upgraded while another connection writes, and the busy
        handler cannot rescue that. Not re-entrant — callers compose inside one block.
        """
        self._check_open()
        if self._in_tx:
            raise InvariantViolation("store.tx", "nested transaction")
        cx = self._cx
        try:
            cx.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                raise StoreBusy(_WRITE_ATTEMPTS) from exc
            raise
        self._in_tx = True
        try:
            yield cx
        except BaseException:
            try:
                cx.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - the tx was already aborted
                pass
            raise
        else:
            try:
                cx.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                try:
                    cx.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover - defensive
                    pass
                if _is_lock_error(exc):
                    raise StoreBusy(_WRITE_ATTEMPTS) from exc
                raise
        finally:
            self._in_tx = False

    def _rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        self._check_open()
        try:
            return self._cx.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                raise StoreBusy(_WRITE_ATTEMPTS) from exc
            raise

    def _trace_dir(self) -> Path:
        return self._path.parent / "traces"

    def _today(self) -> str:
        return day_of(self._now())

    # ------------------------------------------------------------------ #
    # runs                                                                #
    # ------------------------------------------------------------------ #
    def create_run(
        self,
        trigger: Trigger,
        limits: BudgetLimits,
        *,
        trace_path: str | Path | None = None,
        forge: str = "fake",
        attempt: int = 1,
        run_id: str | None = None,
        dedupe_key: str | None = None,
        dedupe: bool = True,
    ) -> str:
        """Insert the ``runs`` row and return the run id (MOD-00 §5 ``create_run``).

        ``dedupe_key`` defaults to the webhook delivery id, else
        ``sha256(canon(repo, pr, head_sha, mode))`` (§4.3); ``dedupe=False`` leaves it
        NULL, which is how a forced re-run of the same head is allowed to exist.
        """
        if forge not in _FORGES:
            raise ValueError(f"unknown forge {forge!r}; expected one of {sorted(_FORGES)}")
        if trigger.mode not in _MODES:
            raise ValueError(f"unknown mode {trigger.mode!r}; expected one of {sorted(_MODES)}")
        if int(trigger.pr) < 1:
            raise ValueError(f"pr must be >= 1, got {trigger.pr}")
        if int(attempt) < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")
        rid = run_id if run_id is not None else new_run_id(iso_to_ms(self._now()))
        if not is_run_id(rid):
            raise ValueError(f"malformed run id {rid!r}")
        if not dedupe:
            key: str | None = None
        elif dedupe_key is not None:
            key = dedupe_key
        elif trigger.delivery_id:
            key = trigger.delivery_id
        else:
            key = sha256_hex(canon([trigger.repo, int(trigger.pr), trigger.head_sha, trigger.mode]))
        trace = str(trace_path) if trace_path is not None else str(self._trace_dir() / f"{rid}.jsonl")
        now = self._now()
        try:
            with self._tx() as cx:
                cx.execute(
                    "INSERT INTO runs (run_id, repo, pr, head_sha, trigger_json, mode, forge, limits_json, "
                    "status, phase, reasons_json, trace_path, trace_seq, trace_head, cost_micros, dedupe_key, "
                    "attempt, owner_pid, owner_host, lease_until_ms, created_ts, updated_ts, ended_ts) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', 'INIT', '[]', ?, -1, NULL, 0, ?, ?, "
                    "NULL, NULL, NULL, ?, ?, NULL)",
                    (
                        rid,
                        str(trigger.repo),
                        int(trigger.pr),
                        trigger.head_sha,
                        canon_str(trigger),
                        str(trigger.mode),
                        forge,
                        canon_str(limits),
                        trace,
                        key,
                        int(attempt),
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise RunExists(rid, str(exc)) from exc
        return rid

    def load(self, run_id: str) -> RunRecord:
        """The run row (§5.6 ``rec = store.load(run_id)``). Raises ``RunNotFound``."""
        rows = self._rows(
            "SELECT run_id, repo, pr, head_sha, trigger_json, mode, forge, limits_json, status, phase, "
            "reasons_json, trace_path, trace_seq, trace_head, cost_micros, dedupe_key, attempt, owner_pid, "
            "owner_host, lease_until_ms, created_ts, updated_ts, ended_ts FROM runs WHERE run_id = ?",
            (run_id,),
        )
        if not rows:
            raise RunNotFound(run_id)
        return _run_from_row(rows[0])

    def set_status(
        self,
        run_id: str,
        status: str,
        reason: str | None = None,
        *,
        reasons: Iterable[str] = (),
        phase: str | None = None,
        trace_head: str | None = None,
        trace_seq: int | None = None,
        cost_micros: int | None = None,
        attempt: int | None = None,
        ended_ts: str | None = None,
        owner_pid: int | None = None,
        owner_host: str | None = None,
        lease_until_ms: int | None = None,
    ) -> str:
        """Move the run to *status* in one transaction and return the new status.

        ``reason`` and ``reasons`` are merged into ``reasons_json`` in order and without
        duplicates, so calling this twice with the same reasons is idempotent (§5.8 I3).
        A terminal status stamps ``ended_ts`` and drops the lease: a finished run is not
        owned by anyone.
        """
        new_status = _as_status(status)
        terminal = new_status in _TERMINAL_STATUSES
        now = self._now()
        with self._tx() as cx:
            rows = cx.execute(
                "SELECT status, phase, reasons_json, trace_seq, trace_head, cost_micros, attempt, "
                "owner_pid, owner_host, lease_until_ms, ended_ts FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            if not rows:
                raise RunNotFound(run_id)
            current = rows[0]
            collected = list(_json_str_list(current["reasons_json"]))
            for extra in (reason, *reasons):
                if extra is None:
                    continue
                if not isinstance(extra, str):
                    raise TypeError(f"status reasons must be str, got {type(extra).__name__}")
                if extra and extra not in collected:
                    collected.append(extra)
            final_phase = _as_phase(phase) if phase is not None else str(current["phase"])
            final_cost = int(cost_micros) if cost_micros is not None else int(current["cost_micros"])
            if final_cost < 0:
                raise ValueError(f"cost_micros must be >= 0, got {final_cost}")
            if terminal:
                final_pid, final_host, final_lease = None, None, None
                final_ended = ended_ts if ended_ts is not None else now
            else:
                final_pid = owner_pid if owner_pid is not None else current["owner_pid"]
                final_host = owner_host if owner_host is not None else current["owner_host"]
                final_lease = int(lease_until_ms) if lease_until_ms is not None else current["lease_until_ms"]
                final_ended = ended_ts if ended_ts is not None else current["ended_ts"]
            cx.execute(
                "UPDATE runs SET status = ?, phase = ?, reasons_json = ?, trace_head = ?, trace_seq = ?, "
                "cost_micros = ?, attempt = ?, owner_pid = ?, owner_host = ?, lease_until_ms = ?, "
                "ended_ts = ?, updated_ts = ? WHERE run_id = ?",
                (
                    new_status,
                    final_phase,
                    canon_str(collected),
                    str(trace_head) if trace_head is not None else current["trace_head"],
                    int(trace_seq) if trace_seq is not None else int(current["trace_seq"]),
                    final_cost,
                    int(attempt) if attempt is not None else int(current["attempt"]),
                    final_pid,
                    final_host,
                    final_lease,
                    final_ended,
                    now,
                    run_id,
                ),
            )
        return new_status

    def bump_attempt(
        self,
        run_id: str,
        *,
        owner: str | int | None = None,
        ttl_s: float | None = None,
    ) -> int:
        """``store.bump_attempt(run_id, pid, lease)`` (§5.6): next attempt, fresh lease."""
        now = self._now()
        now_ms = iso_to_ms(now)
        with self._tx() as cx:
            rows = cx.execute(
                "SELECT attempt, owner_pid, owner_host, lease_until_ms FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            if not rows:
                raise RunNotFound(run_id)
            current = rows[0]
            attempt = int(current["attempt"]) + 1
            pid, host = owner_parts(owner) if owner is not None else (None, None)
            if owner is not None:
                lease: int | None = now_ms + _ttl_ms(self._lease_s if ttl_s is None else ttl_s)
            else:
                lease = current["lease_until_ms"]
                pid, host = current["owner_pid"], current["owner_host"]
            cx.execute(
                "UPDATE runs SET attempt = ?, status = 'running', ended_ts = NULL, owner_pid = ?, "
                "owner_host = ?, lease_until_ms = ?, updated_ts = ? WHERE run_id = ?",
                (attempt, pid, host, lease, now, run_id),
            )
        return attempt

    def list_runs(
        self, *, status: str | None = None, repo: str | None = None, limit: int = 100
    ) -> list[RunRecord]:
        """Fleet view, newest first. ``None`` filters match everything."""
        rows = self._rows(
            "SELECT run_id, repo, pr, head_sha, trigger_json, mode, forge, limits_json, status, phase, "
            "reasons_json, trace_path, trace_seq, trace_head, cost_micros, dedupe_key, attempt, owner_pid, "
            "owner_host, lease_until_ms, created_ts, updated_ts, ended_ts FROM runs "
            "WHERE (? IS NULL OR status = ?) AND (? IS NULL OR repo = ?) "
            "ORDER BY updated_ts DESC, run_id DESC LIMIT ?",
            (status, status, repo, repo, int(limit)),
        )
        return [_run_from_row(row) for row in rows]

    def runs_for(self, repo: str, pr: int, head_sha: str | None = None) -> list[RunRecord]:
        """Runs for one pull request, optionally pinned to a head (§12 register)."""
        rows = self._rows(
            "SELECT run_id, repo, pr, head_sha, trigger_json, mode, forge, limits_json, status, phase, "
            "reasons_json, trace_path, trace_seq, trace_head, cost_micros, dedupe_key, attempt, owner_pid, "
            "owner_host, lease_until_ms, created_ts, updated_ts, ended_ts FROM runs "
            "WHERE repo = ? AND pr = ? AND (? IS NULL OR head_sha = ?) ORDER BY created_ts DESC, run_id DESC",
            (repo, int(pr), head_sha, head_sha),
        )
        return [_run_from_row(row) for row in rows]

    def stale_runs(self, *, now_ms: int | None = None, limit: int = 50) -> list[RunRecord]:
        """``runs --stale`` (§5.7): ``status='running'`` with an expired lease."""
        if now_ms is None:
            now_ms = iso_to_ms(self._now())
        rows = self._rows(
            "SELECT run_id, repo, pr, head_sha, trigger_json, mode, forge, limits_json, status, phase, "
            "reasons_json, trace_path, trace_seq, trace_head, cost_micros, dedupe_key, attempt, owner_pid, "
            "owner_host, lease_until_ms, created_ts, updated_ts, ended_ts FROM runs "
            "WHERE status = 'running' AND lease_until_ms IS NOT NULL AND lease_until_ms < ? "
            "ORDER BY lease_until_ms ASC LIMIT ?",
            (int(now_ms), int(limit)),
        )
        return [_run_from_row(row) for row in rows]

    # ------------------------------------------------------------------ #
    # checkpoints                                                         #
    # ------------------------------------------------------------------ #
    def save_checkpoint(
        self,
        run_id: str,
        *,
        phase: str,
        next_phase: str,
        state: Any,
        trace_seq: int,
        trace_head: str,
        outcome: str = "",
        budget: Any = None,
        attempt: int | None = None,
    ) -> str:
        """Write the next checkpoint for *run_id* and return its state digest.

        ``state`` is canonicalised with ``vigil.util.canon.canon`` (profile
        ``vigil-canon/2``) and the digest is the SHA-256 **of those bytes**, so the same
        state always yields the same digest — which is what makes byte-identical replay
        and tamper-evident resume possible (§5.6). ``seq`` is assigned inside the
        transaction as ``MAX(seq) + 1``; the trace ``seq`` is per run and continues
        across attempts, so ``(run_id, seq)`` stays unique.

        The run row is advanced in the same transaction: ``phase`` becomes
        ``next_phase`` (the point a resume would continue from), the trace cursor moves to
        ``trace_seq`` / ``trace_head`` and never backwards, and the checkpoint's attempt
        becomes the run's attempt.
        """
        state_bytes = canon(state)
        digest = sha256_hex(state_bytes)
        state_json = state_bytes.decode("utf-8")
        budget_json = canon_str(budget) if budget is not None else "{}"
        _as_phase(phase)
        _as_phase(next_phase)
        if not isinstance(trace_seq, int) or isinstance(trace_seq, bool) or trace_seq < 0:
            raise ValueError(f"trace_seq must be an int >= 0, got {trace_seq!r}")
        if not isinstance(trace_head, str) or not trace_head:
            raise ValueError("trace_head must be the non-empty trace hash at trace_seq")
        now = self._now()
        with self._tx() as cx:
            runs = cx.execute("SELECT attempt, trace_seq FROM runs WHERE run_id = ?", (run_id,)).fetchall()
            if not runs:
                raise RunNotFound(run_id)
            run = runs[0]
            att = int(attempt) if attempt is not None else int(run["attempt"])
            seq_row = cx.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 AS next_seq FROM checkpoints WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            seq = int(seq_row["next_seq"])
            cx.execute(
                "INSERT INTO checkpoints (run_id, seq, phase, next_phase, outcome, state_json, "
                "state_digest, budget_json, trace_seq, trace_head, created_ts, attempt) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    seq,
                    phase,
                    next_phase,
                    outcome,
                    state_json,
                    digest,
                    budget_json,
                    int(trace_seq),
                    trace_head,
                    now,
                    att,
                ),
            )
            cx.execute(
                "UPDATE runs SET phase = ?, attempt = ?, trace_seq = ?, trace_head = ?, updated_ts = ? "
                "WHERE run_id = ?",
                (
                    next_phase,
                    att,
                    max(int(trace_seq), int(run["trace_seq"])),
                    trace_head,
                    now,
                    run_id,
                ),
            )
        return digest

    def load_checkpoint(
        self,
        run_id: str,
        attempt: int | None = None,
        *,
        expect_digest: str | None = None,
    ) -> Checkpoint | None:
        """The newest verified checkpoint for *run_id* (and *attempt*, if given).

        Raises ``CheckpointTampered`` when the stored ``state_json`` no longer hashes to
        ``state_digest``, or when ``expect_digest`` (the ``phase_exit.state_digest`` the
        trace recorded, §5.6) disagrees with the row. Returns ``None`` when there is no
        checkpoint yet.
        """
        if attempt is None:
            rows = self._rows(
                "SELECT run_id, seq, phase, next_phase, outcome, state_json, state_digest, budget_json, "
                "trace_seq, trace_head, created_ts, attempt FROM checkpoints WHERE run_id = ? "
                "ORDER BY seq DESC LIMIT 1",
                (run_id,),
            )
        else:
            rows = self._rows(
                "SELECT run_id, seq, phase, next_phase, outcome, state_json, state_digest, budget_json, "
                "trace_seq, trace_head, created_ts, attempt FROM checkpoints WHERE run_id = ? AND attempt = ? "
                "ORDER BY seq DESC LIMIT 1",
                (run_id, int(attempt)),
            )
        if not rows:
            return None
        checkpoint = _checkpoint_from_row(rows[0])
        if expect_digest is not None and checkpoint.state_digest != expect_digest:
            raise CheckpointTampered(
                checkpoint.run_id,
                checkpoint.seq,
                expect_digest,
                checkpoint.state_digest,
                anchor="trace phase_exit.state_digest",
            )
        return checkpoint

    def load_checkpoint_seq(self, run_id: str, seq: int) -> Checkpoint | None:
        """An exact checkpoint by ``seq`` (verified like :meth:`load_checkpoint`)."""
        rows = self._rows(
            "SELECT run_id, seq, phase, next_phase, outcome, state_json, state_digest, budget_json, "
            "trace_seq, trace_head, created_ts, attempt FROM checkpoints WHERE run_id = ? AND seq = ?",
            (run_id, int(seq)),
        )
        return _checkpoint_from_row(rows[0]) if rows else None

    def list_checkpoints(self, run_id: str) -> list[Checkpoint]:
        """Every checkpoint of a run, oldest first, each digest-verified."""
        rows = self._rows(
            "SELECT run_id, seq, phase, next_phase, outcome, state_json, state_digest, budget_json, "
            "trace_seq, trace_head, created_ts, attempt FROM checkpoints WHERE run_id = ? ORDER BY seq ASC",
            (run_id,),
        )
        return [_checkpoint_from_row(row) for row in rows]

    # ------------------------------------------------------------------ #
    # effects ledger                                                      #
    # ------------------------------------------------------------------ #
    def begin_effect(
        self,
        idem_key: str,
        *,
        run_id: str,
        call_id: str = "",
        tool: str = "",
        args_digest: str = "",
        remote_ref: str | None = None,
    ) -> str:
        """Two-phase write: mark the effect ``pending``. Returns the new status.

        A key already ``pending`` or ``done`` raises ``EffectConflict``: skipping a
        completed activity and reusing its payload (Temporal-style, §5.6) is the
        caller's job, and silently reopening the row would erase that record. A
        ``failed`` key may be re-attempted — that is how ``reason='absent'`` reconciliation
        allows the call to run again; ``attempts`` counts the tries.
        """
        _require_idem_key(idem_key)
        now = self._now()
        with self._tx() as cx:
            rows = cx.execute("SELECT status FROM effects WHERE idem_key = ?", (idem_key,)).fetchall()
            if not rows:
                try:
                    cx.execute(
                        "INSERT INTO effects (idem_key, run_id, call_id, tool, args_digest, status, "
                        "result_json, remote_ref, attempts, reason, created_ts, done_ts) "
                        "VALUES (?, ?, ?, ?, ?, 'pending', NULL, ?, 1, NULL, ?, NULL)",
                        (idem_key, run_id, call_id, tool, args_digest, remote_ref, now),
                    )
                except sqlite3.IntegrityError as exc:
                    raise RunNotFound(run_id) from exc
                return "pending"
            status = str(rows[0]["status"])
            if status != "failed":
                raise EffectConflict(idem_key, status)
            cx.execute(
                "UPDATE effects SET status = 'pending', call_id = ?, tool = ?, args_digest = ?, "
                "remote_ref = ?, result_json = NULL, reason = NULL, done_ts = NULL, attempts = attempts + 1 "
                "WHERE idem_key = ?",
                (call_id, tool, args_digest, remote_ref, idem_key),
            )
            return "pending"

    def record_effect(
        self,
        idem_key: str,
        *,
        result: Any = None,
        remote_ref: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Mark the effect ``done`` with its (already redacted) payload.

        Re-recording the identical payload is a no-op, so a reconciled resume cannot
        diverge; a *different* payload for a ``done`` key raises ``EffectConflict``
        rather than quietly rewriting history.
        """
        _require_idem_key(idem_key)
        payload = canon_str(result) if result is not None else None
        now = self._now()
        with self._tx() as cx:
            rows = cx.execute(
                "SELECT status, result_json, run_id FROM effects WHERE idem_key = ?", (idem_key,)
            ).fetchall()
            if not rows:
                raise InvariantViolation(
                    "store.effect", f"record_effect for unknown idem_key {idem_key[:12]}..."
                )
            row = rows[0]
            if run_id is not None and str(row["run_id"]) != run_id:
                raise InvariantViolation(
                    "store.effect",
                    f"idem_key {idem_key[:12]}... belongs to run {row['run_id']}, not {run_id}",
                )
            if str(row["status"]) == "done":
                if row["result_json"] == payload:
                    return
                raise EffectConflict(idem_key, "done")
            cx.execute(
                "UPDATE effects SET status = 'done', result_json = ?, remote_ref = COALESCE(?, remote_ref), "
                "reason = NULL, done_ts = ? WHERE idem_key = ?",
                (payload, remote_ref, now, idem_key),
            )

    def fail_effect(
        self,
        idem_key: str,
        reason: str,
        *,
        remote_ref: str | None = None,
    ) -> None:
        """Mark the effect ``failed`` with a reason (§5.6 uses ``absent`` / ``*_unknown``)."""
        _require_idem_key(idem_key)
        if not isinstance(reason, str) or not reason:
            raise ValueError("fail_effect requires a non-empty reason")
        now = self._now()
        with self._tx() as cx:
            rows = cx.execute("SELECT status FROM effects WHERE idem_key = ?", (idem_key,)).fetchall()
            if not rows:
                raise InvariantViolation(
                    "store.effect", f"fail_effect for unknown idem_key {idem_key[:12]}..."
                )
            status = str(rows[0]["status"])
            if status == "done":
                raise EffectConflict(idem_key, "done")
            cx.execute(
                "UPDATE effects SET status = 'failed', reason = ?, remote_ref = COALESCE(?, remote_ref), "
                "done_ts = ? WHERE idem_key = ?",
                (reason, remote_ref, now, idem_key),
            )

    def effect_state(self, idem_key: str) -> EffectState | None:
        """The ledger row (``str`` status with the row attached) or ``None``."""
        if not isinstance(idem_key, str):
            raise TypeError(f"idem_key must be str, got {type(idem_key).__name__}")
        rows = self._rows(
            "SELECT idem_key, run_id, call_id, tool, args_digest, status, result_json, remote_ref, "
            "attempts, reason, created_ts, done_ts FROM effects WHERE idem_key = ?",
            (idem_key,),
        )
        return _effect_from_row(rows[0]) if rows else None

    def list_effects(self, run_id: str, *, status: str | None = None) -> list[EffectState]:
        """Effects of a run, oldest first — §5.6 filters this for in-doubt reconciliation."""
        if status is not None and status not in _EFFECT_STATUSES:
            raise ValueError(f"unknown effect status {status!r}")
        rows = self._rows(
            "SELECT idem_key, run_id, call_id, tool, args_digest, status, result_json, remote_ref, "
            "attempts, reason, created_ts, done_ts FROM effects "
            "WHERE run_id = ? AND (? IS NULL OR status = ?) ORDER BY created_ts ASC, idem_key ASC",
            (run_id, status, status),
        )
        return [_effect_from_row(row) for row in rows]

    # ------------------------------------------------------------------ #
    # control inbox                                                       #
    # ------------------------------------------------------------------ #
    def post_control(
        self,
        run_id: str,
        action: str,
        channel: str,
        reason: str = "",
        *,
        actor: str | None = None,
    ) -> int:
        """Append a control row (append-only) and return its id.

        ``action`` is §4.3's ``kind``; v1 carries ``'kill'``. ``run_id='*'`` addresses
        every run, which is what the fleet-wide kill posts.
        """
        if action not in CONTROL_ACTIONS:
            raise ValueError(f"unknown control action {action!r}; v1 allows {sorted(CONTROL_ACTIONS)}")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("control run_id must be a run id or '*'")
        if not isinstance(channel, str) or not channel:
            raise ValueError("control channel must be a non-empty str")
        if not isinstance(reason, str) or len(reason) > 200:
            raise ValueError("control reason must be a str of at most 200 characters")
        now = self._now()
        with self._tx() as cx:
            cursor = cx.execute(
                "INSERT INTO control (run_id, kind, channel, reason, actor, created_ts, consumed_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (run_id, action, channel, reason, actor, now),
            )
            return int(cursor.lastrowid or 0)

    def poll_control(self, run_id: str) -> list[ControlRow]:
        """Consume and return the unconsumed control rows for *run_id* (or ``'*'``).

        The read and the ``consumed_ts`` stamp are one statement (``UPDATE ... RETURNING``)
        inside one ``BEGIN IMMEDIATE`` transaction, so two pollers — or one poller called
        twice — can never both see the same kill: a kill fires exactly once (§4.3).
        """
        now = self._now()
        with self._tx() as cx:
            rows = cx.execute(
                "UPDATE control SET consumed_ts = ? "
                "WHERE consumed_ts IS NULL AND (run_id = ? OR run_id = '*') "
                "RETURNING id, run_id, kind, channel, reason, actor, created_ts, consumed_ts",
                (now, run_id),
            ).fetchall()
        return [_control_from_row(row) for row in rows]

    # ------------------------------------------------------------------ #
    # daily budget                                                        #
    # ------------------------------------------------------------------ #
    def charge_daily(self, day: str, usd: Decimal | str | int) -> None:
        """Add *usd* to the UTC day's spend, in integer micro-USD (§4.3 ``spend_daily``)."""
        key = _require_day(day)
        micros = usd_to_micros(usd)
        with self._tx() as cx:
            cx.execute(
                "INSERT INTO spend_daily (day, cost_micros) VALUES (?, ?) "
                "ON CONFLICT(day) DO UPDATE SET cost_micros = cost_micros + excluded.cost_micros",
                (key, micros),
            )

    def add_spend(self, run_id: str, usd: Decimal | str | int, *, day: str | None = None) -> Decimal:
        """Charge *usd* to one run and to the day in a single transaction (register name).

        Returns the run's new total. The two ledgers move together or not at all, so the
        per-run cost and the daily cap cannot disagree.
        """
        micros = usd_to_micros(usd)
        key = _require_day(day) if day is not None else day_of(self._now())
        now = self._now()
        with self._tx() as cx:
            cursor = cx.execute(
                "UPDATE runs SET cost_micros = cost_micros + ?, updated_ts = ? WHERE run_id = ?",
                (micros, now, run_id),
            )
            if cursor.rowcount == 0:
                raise RunNotFound(run_id)
            cx.execute(
                "INSERT INTO spend_daily (day, cost_micros) VALUES (?, ?) "
                "ON CONFLICT(day) DO UPDATE SET cost_micros = cost_micros + excluded.cost_micros",
                (key, micros),
            )
            total = cx.execute("SELECT cost_micros FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return micros_to_usd(int(total["cost_micros"]))

    def spend_today(self, day: str | None = None) -> Decimal:
        """The day's total spend (defaults to the clock's UTC day)."""
        key = _require_day(day) if day is not None else day_of(self._now())
        rows = self._rows("SELECT cost_micros FROM spend_daily WHERE day = ?", (key,))
        return micros_to_usd(int(rows[0]["cost_micros"])) if rows else Decimal(0)

    def cost_since(self, ts: str) -> Decimal:
        """Spend from *ts*'s UTC day onward, as an exact ``Decimal``.

        ``spend_daily`` is the cross-run accumulator §4.3 defines ("UTC day -> micro-USD,
        across all runs"), so this window is day-granular: the daily cap it guards is a
        day-based rule.
        """
        day = day_of(ts)
        rows = self._rows(
            "SELECT COALESCE(SUM(cost_micros), 0) AS micros FROM spend_daily WHERE day >= ?", (day,)
        )
        return micros_to_usd(int(rows[0]["micros"]))

    # ------------------------------------------------------------------ #
    # lease                                                               #
    # ------------------------------------------------------------------ #
    def acquire_lease(self, run_id: str, owner: str | int, ttl_s: float | None = None) -> bool:
        """Take the run's lease, or ``False`` while another owner holds a live one.

        ``owner`` is a pid (``4242``), a ``pid@host`` token or any non-empty string; it is
        split into §4.3's ``owner_pid`` / ``owner_host`` pair. Re-acquiring your own live
        lease refreshes it.
        """
        pid, host = owner_parts(owner)
        ttl_ms = _ttl_ms(self._lease_s if ttl_s is None else ttl_s)
        now = self._now()
        now_ms = iso_to_ms(now)
        with self._tx() as cx:
            rows = cx.execute(
                "SELECT owner_pid, owner_host, lease_until_ms FROM runs WHERE run_id = ?", (run_id,)
            ).fetchall()
            if not rows:
                raise RunNotFound(run_id)
            row = rows[0]
            held = row["lease_until_ms"] is not None and int(row["lease_until_ms"]) > now_ms
            if held and _owner_pair(row) != (pid, host):
                return False
            cx.execute(
                "UPDATE runs SET owner_pid = ?, owner_host = ?, lease_until_ms = ? WHERE run_id = ?",
                (pid, host, now_ms + ttl_ms, run_id),
            )
            return True

    def renew_lease(self, run_id: str, owner: str | int | None = None, ttl_s: float | None = None) -> bool:
        """Extend a **live** lease and return ``True``; ``False`` means the run was lost.

        An expired lease is never revived (§5.7: "expired + status=running => crashed");
        the watchdog learns it lost the run instead of stealing it back. A renewal does
        not move ``updated_ts`` — a heartbeat is not a state change.
        """
        ttl_ms = _ttl_ms(self._lease_s if ttl_s is None else ttl_s)
        now = self._now()
        now_ms = iso_to_ms(now)
        with self._tx() as cx:
            rows = cx.execute(
                "SELECT owner_pid, owner_host, lease_until_ms FROM runs WHERE run_id = ?", (run_id,)
            ).fetchall()
            if not rows:
                raise RunNotFound(run_id)
            row = rows[0]
            lease = row["lease_until_ms"]
            if lease is None or int(lease) <= now_ms:
                return False
            if owner is not None and _owner_pair(row) != owner_parts(owner):
                return False
            cx.execute("UPDATE runs SET lease_until_ms = ? WHERE run_id = ?", (now_ms + ttl_ms, run_id))
            return True

    def release_lease(self, run_id: str, owner: str | int | None = None) -> bool:
        """Drop the lease. With *owner* given, only that owner may drop it."""
        with self._tx() as cx:
            rows = cx.execute(
                "SELECT owner_pid, owner_host, lease_until_ms FROM runs WHERE run_id = ?", (run_id,)
            ).fetchall()
            if not rows:
                raise RunNotFound(run_id)
            row = rows[0]
            if row["lease_until_ms"] is None and row["owner_pid"] is None and row["owner_host"] is None:
                return False
            if owner is not None and _owner_pair(row) != owner_parts(owner):
                return False
            cx.execute(
                "UPDATE runs SET owner_pid = NULL, owner_host = NULL, lease_until_ms = NULL WHERE run_id = ?",
                (run_id,),
            )
            return True

    def lease_is_live(self, run_id: str) -> bool:
        """True while some owner's lease has not expired."""
        rows = self._rows("SELECT lease_until_ms FROM runs WHERE run_id = ?", (run_id,))
        if not rows:
            raise RunNotFound(run_id)
        lease = rows[0]["lease_until_ms"]
        return lease is not None and int(lease) > iso_to_ms(self._now())

    def lease_holder(self, run_id: str) -> str | None:
        """The owner token of the live lease, or ``None``."""
        rows = self._rows(
            "SELECT owner_pid, owner_host, lease_until_ms FROM runs WHERE run_id = ?", (run_id,)
        )
        if not rows:
            raise RunNotFound(run_id)
        row = rows[0]
        lease = row["lease_until_ms"]
        if lease is None or int(lease) <= iso_to_ms(self._now()):
            return None
        return owner_token(*_owner_pair(row))


def open_store(
    path: str | Path,
    clock: Clock,
    *,
    busy_ms: int = DEFAULT_BUSY_MS,
    durability: Literal["process", "power"] = "process",
    lease_s: float = DEFAULT_LEASE_S,
) -> SqliteRunStore:
    """Open (and migrate) a store at *path* — MOD-01 §4.1's ``open_store``."""
    return SqliteRunStore(path, clock, busy_ms=busy_ms, durability=durability, lease_s=lease_s)
