"""Unit tests for :mod:`vigil.store` — the SQLite ``RunStore``.

Contracts under test: MOD-01 §4.3 (DDL, exact columns, ``PRAGMA user_version``),
§5.6 (checkpoint digests, effects ledger, resume) and §5.7 (one ``BEGIN IMMEDIATE``
transaction per write path, WAL, migrations, lease), plus the ``RunStore`` protocol
declared in ``vigil/protocols.py``.

Every test drives a real file database under ``tmp_path`` with a ``FixedClock``, so
timestamps are the clock's strings and nothing here touches the wall clock.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from decimal import Decimal
from pathlib import Path

import pytest

from vigil.clock import FixedClock
from vigil.errors import InvariantViolation, StoreBusy, StoreTooNew
from vigil.models import BudgetLimits, Trigger
from vigil.protocols import RunStore
from vigil.store import (
    CheckpointTampered,
    EffectConflict,
    EffectState,
    RunExists,
    RunNotFound,
    SqliteRunStore,
    micros_to_usd,
    open_store,
    usd_to_micros,
)
from vigil.store.schema import SCHEMA_VERSION, TABLE_NAMES, user_version
from vigil.util.ids import new_run_id

#: 2023-11-14T22:13:20.000Z — any fixed instant will do; the point is that it is fixed.
START_MS = 1_700_000_000_000
HEAD_A = "a" * 40
TRACE_1 = "1" * 64
TRACE_2 = "2" * 64

STATE: dict[str, object] = {
    "phase": "PLAN",
    "attempt": 1,
    "visited": ["INIT", "PLAN"],
    "findings": [],
}


def store_at(
    directory: Path,
    *,
    busy_ms: int = 5_000,
    durability: str = "process",
    lease_s: float = 10.0,
) -> SqliteRunStore:
    return SqliteRunStore(
        directory / "vigil.db",
        FixedClock(START_MS),
        busy_ms=busy_ms,
        durability=durability,
        lease_s=lease_s,
    )


def make_run(
    store: SqliteRunStore,
    *,
    repo: str = "acme/widgets",
    pr: int = 7,
    head_sha: str | None = HEAD_A,
    mode: str = "replay",
    **kw: object,
) -> str:
    trigger = Trigger(kind="cli", repo=repo, pr=pr, head_sha=head_sha, mode=mode)
    return store.create_run(trigger, BudgetLimits(), **kw)  # type: ignore[arg-type]


def raw(db: Path) -> sqlite3.Connection:
    """A second connection, as another process would open (MOD-01 §5.7)."""
    return sqlite3.connect(db, timeout=0.0, autocommit=True)


# --------------------------------------------------------------------------- #
# schema & migrations                                                         #
# --------------------------------------------------------------------------- #
def test_migrate_from_empty_creates_the_v1_schema(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert store.schema_version == SCHEMA_VERSION
    store.close()
    cx = raw(tmp_path / "vigil.db")
    try:
        assert user_version(cx) == SCHEMA_VERSION
        tables = {row[0] for row in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {row[0] for row in cx.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    finally:
        cx.close()
    assert set(TABLE_NAMES) <= tables
    assert {"runs_dedupe", "runs_target", "runs_status", "effects_run", "control_open"} <= indexes


def test_migrate_twice_is_a_no_op(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    before = {row[0] for row in store.list_runs()}
    assert store.migrate() == SCHEMA_VERSION
    assert store.migrate() == SCHEMA_VERSION
    assert store.schema_version == SCHEMA_VERSION
    assert {row[0] for row in store.list_runs()} == before
    store.close()
    cx = raw(tmp_path / "vigil.db")
    try:
        assert user_version(cx) == SCHEMA_VERSION
    finally:
        cx.close()


def test_a_newer_database_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "vigil.db"
    store_at(tmp_path).close()
    cx = raw(db)
    try:
        cx.execute("PRAGMA user_version = 99")
    finally:
        cx.close()
    with pytest.raises(StoreTooNew) as info:
        SqliteRunStore(db, FixedClock(START_MS))
    assert info.value.found == 99
    assert info.value.known == SCHEMA_VERSION


def test_wal_is_actually_on(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.close()
    cx = raw(tmp_path / "vigil.db")
    try:
        assert str(cx.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    finally:
        cx.close()


def test_foreign_keys_are_enforced(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with pytest.raises(RunNotFound):
        store.begin_effect("e" * 64, run_id=new_run_id(0), tool="open_issue")


# --------------------------------------------------------------------------- #
# runs                                                                        #
# --------------------------------------------------------------------------- #
def test_create_run_mints_a_valid_id_and_dedupes(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    assert rid.startswith("r_") and len(rid) == 18
    record = store.load(rid)
    assert (record.repo, record.pr, record.head_sha) == ("acme/widgets", 7, HEAD_A)
    assert record.status == "running" and record.phase == "INIT"
    assert record.attempt == 1 and record.trace_seq == -1 and record.trace_head is None
    assert record.trace_path.endswith(f"{rid}.jsonl")
    assert record.dedupe_key is not None and len(record.dedupe_key) == 64
    with pytest.raises(RunExists):
        make_run(store)
    # dedupe=False is how RunManager admits a forced re-run of the same head
    assert make_run(store, dedupe=False) != rid


def test_timestamps_come_from_the_injected_clock(tmp_path: Path) -> None:
    store = SqliteRunStore(tmp_path / "vigil.db", FixedClock(0))
    rid = make_run(store)
    # one tick for the run id, the next for the row: FixedClock owns both
    assert store.load(rid).created_ts == "1970-01-01T00:00:00.001Z"
    assert store.load(rid).updated_ts == "1970-01-01T00:00:00.001Z"


def test_load_rejects_an_unknown_run(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with pytest.raises(RunNotFound):
        store.load(new_run_id(0))


def test_set_status_persists_across_reopen(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    assert (
        store.set_status(
            rid,
            "needs_human",
            "escalation",
            reasons=["budget"],
            phase="ESCALATE",
            trace_head=TRACE_2,
            trace_seq=12,
        )
        == "needs_human"
    )
    record = store.load(rid)
    assert record.status == "needs_human" and record.phase == "ESCALATE"
    assert record.reasons == ("escalation", "budget")
    assert record.ended_ts is not None and record.terminal
    assert record.trace_head == TRACE_2 and record.trace_seq == 12
    # merging the same reasons again is idempotent (§5.8 I3) and never duplicates them
    store.set_status(rid, "needs_human", "escalation", reasons=["budget"])
    store.close()
    reopened = store_at(tmp_path)
    again = reopened.load(rid)
    assert again.status == "needs_human"
    assert again.reasons == ("escalation", "budget")
    with pytest.raises(ValueError):
        reopened.set_status(rid, "not-a-status")


def test_terminal_status_drops_the_lease(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    assert store.acquire_lease(rid, "111@host-a") is True
    store.set_status(rid, "completed")
    record = store.load(rid)
    assert record.lease_until_ms is None and record.owner is None
    assert store.lease_is_live(rid) is False


def test_fleet_queries(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    a = make_run(store, repo="acme/a", pr=1)
    b = make_run(store, repo="acme/b", pr=2, head_sha="b" * 40)
    assert {r.run_id for r in store.list_runs()} == {a, b}
    assert [r.run_id for r in store.list_runs(repo="acme/a")] == [a]
    assert [r.run_id for r in store.runs_for("acme/b", 2)] == [b]
    assert store.runs_for("acme/b", 2, "b" * 40)[0].run_id == b
    assert store.runs_for("acme/b", 2, HEAD_A) == []
    assert [r.run_id for r in store.list_runs(status="running")] == [b, a]
    assert store.stale_runs() == []
    assert store.acquire_lease(a, "111@host-a", ttl_s=0) is True
    assert [r.run_id for r in store.stale_runs()] == [a]
    store.set_status(a, "aborted")
    assert store.list_runs(status="aborted")[0].run_id == a


def test_bump_attempt_takes_a_fresh_lease(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    store.set_status(rid, "failed", "boom")
    assert store.bump_attempt(rid, owner="222@host-b") == 2
    record = store.load(rid)
    assert record.attempt == 2 and record.status == "running" and record.ended_ts is None
    assert record.owner == "222@host-b" and record.lease_live(START_MS) is True


def test_open_store_helper(tmp_path: Path) -> None:
    store = open_store(tmp_path / "vigil.db", FixedClock(START_MS))
    assert store.schema_version == SCHEMA_VERSION
    store.close()


# --------------------------------------------------------------------------- #
# checkpoints                                                                 #
# --------------------------------------------------------------------------- #
def test_checkpoint_round_trip(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    digest = store.save_checkpoint(
        rid,
        phase="PLAN",
        next_phase="GATHER",
        state=STATE,
        trace_seq=4,
        trace_head=TRACE_1,
        outcome="next:GATHER",
        budget={"steps": 3, "cost_usd": 0.0},
    )
    assert len(digest) == 64
    checkpoint = store.load_checkpoint(rid, 1)
    assert checkpoint is not None
    assert checkpoint.seq == 0 and checkpoint.attempt == 1
    assert checkpoint.phase == "PLAN" and checkpoint.next_phase == "GATHER"
    assert checkpoint.outcome == "next:GATHER"
    assert checkpoint.state == STATE and checkpoint.state_digest == digest
    assert checkpoint.trace_seq == 4 and checkpoint.trace_head == TRACE_1
    assert checkpoint.state_bytes() == checkpoint.state_json.encode("utf-8")
    # the checkpoint moves the run row to the resume point and refreshes the trace cursor
    record = store.load(rid)
    assert record.phase == "GATHER" and record.trace_seq == 4 and record.trace_head == TRACE_1
    # the next checkpoint continues the per-run sequence
    store.save_checkpoint(
        rid, phase="GATHER", next_phase="ANALYZE", state={"phase": "GATHER"}, trace_seq=9, trace_head=TRACE_2
    )
    latest = store.load_checkpoint(rid)
    assert latest is not None and latest.seq == 1 and latest.next_phase == "ANALYZE"
    assert store.load_checkpoint_seq(rid, 0).state == STATE  # type: ignore[union-attr]
    assert [cp.seq for cp in store.list_checkpoints(rid)] == [0, 1]
    assert store.load_checkpoint(rid, 9) is None


def test_state_digest_is_stable_across_stores_and_key_order(tmp_path: Path) -> None:
    left = store_at(tmp_path / "left")
    right = store_at(tmp_path / "right")
    rid_left = make_run(left)
    rid_right = make_run(right)
    first = left.save_checkpoint(
        rid_left,
        phase="PLAN",
        next_phase="GATHER",
        state={"z": 1, "a": [1, 2], "m": {"b": None, "a": "x"}},
        trace_seq=1,
        trace_head=TRACE_1,
    )
    second = right.save_checkpoint(
        rid_right,
        phase="PLAN",
        next_phase="GATHER",
        state={"a": [1, 2], "m": {"a": "x", "b": None}, "z": 1},
        trace_seq=1,
        trace_head=TRACE_1,
    )
    assert first == second
    assert left.load_checkpoint(rid_left).state == right.load_checkpoint(rid_right).state  # type: ignore[union-attr]


def test_tampered_state_json_fails_digest_verification(tmp_path: Path) -> None:
    db = tmp_path / "vigil.db"
    store = store_at(tmp_path)
    rid = make_run(store)
    digest = store.save_checkpoint(
        rid, phase="PLAN", next_phase="GATHER", state=STATE, trace_seq=1, trace_head=TRACE_1
    )
    # the trace anchor check (§5.6) exposes a digest that is not the one the trace recorded
    with pytest.raises(CheckpointTampered) as anchor:
        store.load_checkpoint(rid, 1, expect_digest="0" * 64)
    assert anchor.value.anchor == "trace phase_exit.state_digest"
    assert anchor.value.actual == digest
    cx = raw(db)
    try:
        cx.execute(
            "UPDATE checkpoints SET state_json = ? WHERE run_id = ? AND seq = 0",
            ('{"phase":"DONE","fatal":false}', rid),
        )
    finally:
        cx.close()
    with pytest.raises(CheckpointTampered) as info:
        store.load_checkpoint(rid, 1)
    assert info.value.run_id == rid and info.value.seq == 0
    assert info.value.expected == digest
    with pytest.raises(CheckpointTampered):
        store.list_checkpoints(rid)


def test_checkpoint_rejects_bad_arguments(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    with pytest.raises(ValueError):
        store.save_checkpoint(
            rid, phase="NOPE", next_phase="GATHER", state=STATE, trace_seq=1, trace_head=TRACE_1
        )
    with pytest.raises(ValueError):
        store.save_checkpoint(
            rid, phase="PLAN", next_phase="GATHER", state=STATE, trace_seq=-1, trace_head=TRACE_1
        )
    with pytest.raises(ValueError):
        store.save_checkpoint(rid, phase="PLAN", next_phase="GATHER", state=STATE, trace_seq=1, trace_head="")
    with pytest.raises(RunNotFound):
        store.save_checkpoint(
            new_run_id(0), phase="PLAN", next_phase="GATHER", state=STATE, trace_seq=1, trace_head=TRACE_1
        )


# --------------------------------------------------------------------------- #
# effects ledger                                                              #
# --------------------------------------------------------------------------- #
def test_effect_lifecycle_pending_done_failed(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    key = "1" * 64
    other = "2" * 64
    assert store.effect_state(key) is None
    assert (
        store.begin_effect(key, run_id=rid, call_id="c_0001", tool="stage_review", args_digest="b" * 64)
        == "pending"
    )
    pending = store.effect_state(key)
    assert isinstance(pending, EffectState)
    assert pending == "pending" and pending.status == "pending"
    assert pending.tool == "stage_review" and pending.call_id == "c_0001"
    assert pending.result is None and pending.attempts == 1
    store.record_effect(key, result={"review_id": 42}, remote_ref="rev-42")
    done = store.effect_state(key)
    assert done == "done" and done.status == "done" and done.is_done
    assert done.result == {"review_id": 42} and done.result_json == '{"review_id":42}'
    assert done.remote_ref == "rev-42" and done.done_ts is not None
    assert store.begin_effect(other, run_id=rid, tool="open_issue") == "pending"
    store.fail_effect(other, "absent")
    failed = store.effect_state(other)
    assert failed == "failed" and failed.reason == "absent" and failed.attempts == 1
    assert [row.idem_key for row in store.list_effects(rid)] == [key, other]
    assert [row.idem_key for row in store.list_effects(rid, status="failed")] == [other]
    assert store.list_effects(rid, status="pending") == []


def test_begin_effect_never_overwrites_a_ledger_row(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    key = "3" * 64
    store.begin_effect(key, run_id=rid, tool="push_fix")
    with pytest.raises(EffectConflict):
        store.begin_effect(key, run_id=rid, tool="push_fix")
    store.record_effect(key, result={"sha": "cafe"})
    with pytest.raises(EffectConflict):
        store.begin_effect(key, run_id=rid, tool="push_fix")
    with pytest.raises(EffectConflict):
        store.fail_effect(key, "absent")
    with pytest.raises(EffectConflict):
        store.record_effect(key, result={"sha": "beef"})
    kept = store.effect_state(key)
    assert kept == "done" and kept.result == {"sha": "cafe"}
    # re-recording the identical payload is a no-op, not a conflict
    store.record_effect(key, result={"sha": "cafe"})
    assert store.effect_state(key).result == {"sha": "cafe"}


def test_a_failed_effect_may_be_reattempted(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    key = "4" * 64
    store.begin_effect(key, run_id=rid, tool="stage_review")
    store.fail_effect(key, "timeout_unknown")
    assert store.begin_effect(key, run_id=rid, tool="stage_review") == "pending"
    retried = store.effect_state(key)
    assert retried is not None and retried.status == "pending" and retried.attempts == 2
    assert retried.reason is None and retried.done_ts is None


def test_a_done_effect_survives_reopening_the_database(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    key = "5" * 64
    store.begin_effect(key, run_id=rid, tool="open_issue", args_digest="d" * 64)
    store.record_effect(key, result={"issue": 3}, remote_ref="#3")
    store.close()
    reopened = store_at(tmp_path)
    row = reopened.effect_state(key)
    assert row == "done" and row.status == "done"
    assert row.result == {"issue": 3} and row.remote_ref == "#3"
    assert row.run_id == rid and row.done_ts is not None
    with pytest.raises(EffectConflict):
        reopened.begin_effect(key, run_id=rid)


def test_effect_bookkeeping_is_validated(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    with pytest.raises(ValueError):
        store.begin_effect("short", run_id=rid)
    with pytest.raises(ValueError):
        store.fail_effect("6" * 64, "")
    with pytest.raises(InvariantViolation):
        store.record_effect("6" * 64, result={})
    store.begin_effect("6" * 64, run_id=rid, tool="t")
    with pytest.raises(InvariantViolation):
        store.record_effect("6" * 64, result={}, run_id=new_run_id(0))


# --------------------------------------------------------------------------- #
# control inbox                                                               #
# --------------------------------------------------------------------------- #
def test_control_rows_are_consumed_exactly_once(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    first = store.post_control(rid, "kill", "cli", "operator asked", actor="alice")
    second = store.post_control("*", "kill", "webui", "fleet stop")
    rows = store.poll_control(rid)
    assert sorted(row.id for row in rows) == [first, second]
    assert rows[0].action == "kill" and rows[0].channel == "cli" and rows[0].actor == "alice"
    assert all(row.consumed_ts is not None for row in rows)
    assert store.poll_control(rid) == []
    assert store.poll_control(new_run_id(0)) == []
    cx = raw(tmp_path / "vigil.db")
    try:
        assert cx.execute("SELECT COUNT(*) FROM control WHERE consumed_ts IS NULL").fetchone()[0] == 0
        assert cx.execute("SELECT COUNT(*) FROM control").fetchone()[0] == 2
    finally:
        cx.close()


def test_control_input_is_validated(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    with pytest.raises(ValueError):
        store.post_control(rid, "approve", "cli", "not in v1")
    with pytest.raises(ValueError):
        store.post_control(rid, "kill", "cli", "x" * 201)
    with pytest.raises(ValueError):
        store.post_control(rid, "kill", "")


def test_two_pollers_never_both_consume_a_kill(tmp_path: Path) -> None:
    db = tmp_path / "vigil.db"
    setup = store_at(tmp_path)
    rid = make_run(setup)
    posted = [setup.post_control(rid, "kill", "cli", f"reason {index}") for index in range(10)]
    setup.close()

    seen: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def poller() -> None:
        try:
            store = SqliteRunStore(db, FixedClock(START_MS), busy_ms=5_000)
            try:
                for _ in range(5):
                    rows = store.poll_control(rid)
                    with lock:
                        seen.extend(row.id for row in rows)
            finally:
                store.close()
        except BaseException as exc:  # reported to the main thread below
            errors.append(exc)

    threads = [threading.Thread(target=poller) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    # exactly once: every kill delivered, none of them twice (a kill must never fire twice)
    assert sorted(seen) == sorted(posted)


# --------------------------------------------------------------------------- #
# money                                                                       #
# --------------------------------------------------------------------------- #
def test_money_helpers_are_exact_and_refuse_floats() -> None:
    assert usd_to_micros(Decimal("0.123456")) == 123_456
    assert usd_to_micros("0.5") == 500_000
    assert micros_to_usd(123_456) == Decimal("0.123456")
    assert micros_to_usd(usd_to_micros(Decimal("1.000001"))) == Decimal("1.000001")
    for bad in (0.1, True):
        with pytest.raises(TypeError):
            usd_to_micros(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        usd_to_micros(Decimal("-0.01"))


def test_charge_daily_round_trips_and_accumulates(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    day = "2026-11-27"
    store.charge_daily(day, Decimal("0.123456"))
    assert store.cost_since(day) == Decimal("0.123456")
    assert store.cost_since(f"{day}T12:00:00.000Z") == Decimal("0.123456")
    assert store.spend_today(day) == Decimal("0.123456")
    assert store.cost_since("2026-11-28") == Decimal(0)
    store.charge_daily(day, Decimal("0.000001"))
    assert store.cost_since(day) == Decimal("0.123457")
    assert store.spend_today("2026-11-28") == Decimal(0)
    cx = raw(tmp_path / "vigil.db")
    try:
        stored = cx.execute("SELECT day, cost_micros FROM spend_daily").fetchall()
    finally:
        cx.close()
    assert stored == [(day, 123_457)]  # integer micro-USD, never a float
    assert isinstance(stored[0][1], int)


def test_no_float_drift_over_a_hundred_charges(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    day = "2026-11-27"
    for _ in range(100):
        store.charge_daily(day, Decimal("0.000001"))
    assert store.cost_since(day) == Decimal("0.0001")
    assert store.cost_since(day) == Decimal(100) / Decimal(1_000_000)
    cx = raw(tmp_path / "vigil.db")
    try:
        assert cx.execute("SELECT cost_micros FROM spend_daily WHERE day = ?", (day,)).fetchone()[0] == 100
    finally:
        cx.close()


def test_add_spend_moves_both_ledgers(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    day = "2026-11-27"
    assert store.add_spend(rid, Decimal("0.25"), day=day) == Decimal("0.25")
    assert store.add_spend(rid, Decimal("0.125"), day=day) == Decimal("0.375")
    assert store.load(rid).cost_usd == Decimal("0.375")
    assert store.cost_since(day) == Decimal("0.375")
    with pytest.raises(RunNotFound):
        store.add_spend(new_run_id(0), Decimal("0.01"), day=day)


def test_charge_daily_validates_the_day(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    for bad in ("2026-11", "20261127", "not-a-day", ""):
        with pytest.raises(ValueError):
            store.cost_since(bad)
        with pytest.raises(ValueError):
            store.charge_daily(bad, Decimal("0.01"))


# --------------------------------------------------------------------------- #
# lease                                                                       #
# --------------------------------------------------------------------------- #
def test_only_one_owner_holds_a_live_lease(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    assert store.lease_is_live(rid) is False
    assert store.acquire_lease(rid, "111@host-a") is True
    assert store.lease_is_live(rid) is True
    assert store.lease_holder(rid) == "111@host-a"
    assert store.load(rid).owner == "111@host-a"
    # a second owner is refused while the lease is live
    assert store.acquire_lease(rid, "222@host-b") is False
    assert store.acquire_lease(rid, 333) is False
    # the holder may refresh its own lease, and only the holder may renew
    assert store.acquire_lease(rid, "111@host-a") is True
    assert store.renew_lease(rid, "222@host-b") is False
    assert store.renew_lease(rid, "111@host-a") is True
    assert store.renew_lease(rid) is True
    assert store.release_lease(rid, "222@host-b") is False
    assert store.release_lease(rid, "111@host-a") is True
    assert store.lease_is_live(rid) is False and store.lease_holder(rid) is None
    assert store.acquire_lease(rid, "222@host-b") is True
    assert store.release_lease(rid) is True
    assert store.release_lease(rid) is False
    with pytest.raises(RunNotFound):
        store.acquire_lease(new_run_id(0), "111@host-a")


def test_an_expired_lease_is_never_revived(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    rid = make_run(store)
    assert store.acquire_lease(rid, "111@host-a", ttl_s=0) is True
    assert store.lease_is_live(rid) is False  # stale: this run crashed (§5.7)
    assert store.renew_lease(rid, "111@host-a") is False
    assert [r.run_id for r in store.stale_runs()] == [rid]
    assert store.acquire_lease(rid, "222@host-b", ttl_s=30) is True
    assert store.lease_holder(rid) == "222@host-b"
    assert store.stale_runs() == []


# --------------------------------------------------------------------------- #
# protocol, contention and concurrency                                        #
# --------------------------------------------------------------------------- #
def test_the_store_satisfies_the_declared_run_store_protocol(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert isinstance(store, RunStore)
    for name in (
        "set_status",
        "begin_effect",
        "record_effect",
        "fail_effect",
        "effect_state",
        "post_control",
        "poll_control",
        "charge_daily",
        "cost_since",
    ):
        assert callable(getattr(store, name))


def test_a_held_write_lock_surfaces_as_store_busy(tmp_path: Path) -> None:
    db = tmp_path / "vigil.db"
    store = SqliteRunStore(db, FixedClock(START_MS), busy_ms=0)
    rid = make_run(store)
    holder = raw(db)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(StoreBusy) as info:
            store.set_status(rid, "completed")
        assert info.value.attempts >= 1
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert store.set_status(rid, "completed") == "completed"


def test_two_threads_write_checkpoints_without_corrupting_each_other(tmp_path: Path) -> None:
    db = tmp_path / "vigil.db"
    setup = store_at(tmp_path)
    left = make_run(setup, repo="acme/left", pr=1)
    right = make_run(setup, repo="acme/right", pr=2, head_sha="b" * 40)
    setup.close()

    errors: list[BaseException] = []
    iterations = 20

    def worker(run_id: str, marker: int) -> None:
        try:
            # one connection per thread, as §5.7 prescribes (check_same_thread=True)
            store = SqliteRunStore(db, FixedClock(START_MS), busy_ms=5_000)
            try:
                for step in range(iterations):
                    digest = store.save_checkpoint(
                        run_id,
                        phase="PLAN",
                        next_phase="GATHER",
                        state={"marker": marker, "step": step},
                        trace_seq=step,
                        trace_head=f"{step:064d}",
                    )
                    assert len(digest) == 64
            finally:
                store.close()
        except BaseException as exc:  # reported to the main thread below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(left, 1), name="left"),
        threading.Thread(target=worker, args=(right, 2), name="right"),
    ]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    elapsed = time.monotonic() - started

    assert errors == []
    assert elapsed < 5.0  # 40 contended commits; measured well under a second here
    check = store_at(tmp_path)
    assert [cp.seq for cp in check.list_checkpoints(left)] == list(range(iterations))
    assert [cp.seq for cp in check.list_checkpoints(right)] == list(range(iterations))
    assert check.load_checkpoint(left).state["marker"] == 1  # type: ignore[union-attr]
    assert check.load_checkpoint(right).state["marker"] == 2  # type: ignore[union-attr]
    assert len({cp.state_digest for cp in check.list_checkpoints(left)}) == iterations
    check.close()
    print(f"contended checkpoint writes: {iterations * 2} in {elapsed:.3f}s")
