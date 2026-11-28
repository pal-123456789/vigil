"""Outbox tests (MOD-15 §4).

The outbox exists for one situation: the review was composed and the write failed. So the tests are
about not losing it — durability, a safe retry, and an honest report when it gives up. The failure that
matters is an item that disappears while the system claims it was saved.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vigil.reliability.outbox import Outbox, OutboxItem


def _write(box: Outbox, *, pr: int = 1, idem: str = "k1") -> OutboxItem:
    return box.write(
        run_id="r_1",
        repo="fake/fx03",
        pr=pr,
        head_sha="a" * 40,
        summary_md="## review",
        comments=[{"path": "a.py", "line": 1, "body": "hi"}],
        idem_key=idem,
        now=1000.0 + pr,
        item_id=f"ob_{pr}",
    )


# --------------------------------------------------------------------------- #
# durability
# --------------------------------------------------------------------------- #
def test_an_item_is_on_disk_immediately(tmp_path: Path) -> None:
    """A caller told "saved" must be able to die right after. Written and fsynced before returning."""
    box = Outbox(tmp_path)
    _write(box)
    assert box.path.exists()
    lines = [ln for ln in box.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    raw = json.loads(lines[0])
    assert raw["repo"] == "fake/fx03" and raw["idem_key"] == "k1"


def test_items_survive_a_new_object(tmp_path: Path) -> None:
    """The point of a file: a fresh process sees the work."""
    _write(Outbox(tmp_path), pr=1)
    _write(Outbox(tmp_path), pr=2)
    assert len(Outbox(tmp_path).pending()) == 2


def test_the_idempotency_key_is_carried(tmp_path: Path) -> None:
    """Without it a retry is unsafe, and an unsafe retry is one nobody dares run."""
    box = Outbox(tmp_path)
    _write(box, idem="effect-key-abc")
    assert box.pending()[0].idem_key == "effect-key-abc"


def test_the_comments_survive_too(tmp_path: Path) -> None:
    """The review body alone would be a worse review than the one that failed to send."""
    item = _write(Outbox(tmp_path))
    assert item.comments == [{"path": "a.py", "line": 1, "body": "hi"}]


def test_a_torn_final_line_costs_at_most_one_item(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    _write(box, pr=1)
    with box.path.open("a", encoding="utf-8") as handle:
        handle.write('{"id": "ob_torn", "run_id"')  # a half-written line
    assert [i.pr for i in box.pending()] == [1]


def test_an_unreadable_file_yields_nothing_rather_than_raising(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    box.dir.mkdir(parents=True, exist_ok=True)
    box.path.write_text("not json at all\n", encoding="utf-8")
    assert box.pending() == []


def test_pending_is_oldest_first(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    _write(box, pr=3)
    _write(box, pr=1)
    _write(box, pr=2)
    assert [i.pr for i in box.pending()] == [1, 2, 3]


# --------------------------------------------------------------------------- #
# flushing
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_a_successful_flush_empties_the_box(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    _write(box, pr=1)
    _write(box, pr=2)
    sent: list[int] = []

    async def send(item: OutboxItem) -> None:
        sent.append(item.pr)

    result = await box.flush(send)
    assert result == {"attempted": 2, "sent": 2, "failed": 0, "remaining": 0, "errors": []}
    assert sent == [1, 2]
    assert box.pending() == []


@pytest.mark.asyncio
async def test_a_failed_flush_keeps_the_item_and_records_why(tmp_path: Path) -> None:
    """Losing it here would be the exact failure the outbox exists to prevent."""
    box = Outbox(tmp_path)
    _write(box, pr=1)

    async def send(item: OutboxItem) -> None:
        raise RuntimeError("forge said 503")

    result = await box.flush(send)
    assert result["failed"] == 1 and result["sent"] == 0
    assert result["remaining"] == 1
    assert "503" in result["errors"][0]["error"]
    kept = box.pending()
    assert len(kept) == 1
    assert kept[0].attempts == 1
    assert "503" in kept[0].last_error


@pytest.mark.asyncio
async def test_a_sync_sender_works_too(tmp_path: Path) -> None:
    """The caller may not be async, and forcing it to be would be a design smell."""
    box = Outbox(tmp_path)
    _write(box, pr=1)
    seen: list[int] = []
    result = await Outbox(tmp_path).flush(lambda item: seen.append(item.pr))
    assert result["sent"] == 1 and seen == [1]


@pytest.mark.asyncio
async def test_a_partial_flush_keeps_only_the_failures(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    _write(box, pr=1)
    _write(box, pr=2)
    _write(box, pr=3)

    async def send(item: OutboxItem) -> None:
        if item.pr == 2:
            raise RuntimeError("only this one fails")

    result = await box.flush(send)
    assert result["sent"] == 2 and result["failed"] == 1
    assert [i.pr for i in box.pending()] == [2]


@pytest.mark.asyncio
async def test_an_item_gives_up_after_max_attempts_and_is_STILL_KEPT(tmp_path: Path) -> None:
    """A dropped item is an invisible failure. It is reported as exhausted instead."""
    box = Outbox(tmp_path, max_attempts=2)
    _write(box, pr=1)

    async def send(item: OutboxItem) -> None:
        raise RuntimeError("permanently broken")

    for _ in range(3):
        await box.flush(send)

    assert len(box.pending()) == 1, "the item must never be deleted"
    assert box.exhausted()[0].attempts == 2
    assert box.retryable() == [], "an exhausted item must not be retried again"
    result = await box.flush(send)
    assert result == {"attempted": 0, "sent": 0, "failed": 0, "remaining": 1, "errors": []}


@pytest.mark.asyncio
async def test_a_flush_can_be_limited(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    for pr in (1, 2, 3):
        _write(box, pr=pr)
    result = await box.flush(lambda item: None, limit=2)
    assert result["sent"] == 2 and result["remaining"] == 1


@pytest.mark.asyncio
async def test_a_flush_does_not_touch_an_exhausted_item(tmp_path: Path) -> None:
    box = Outbox(tmp_path, max_attempts=1)
    _write(box, pr=1)
    _write(box, pr=2)

    async def send(item: OutboxItem) -> None:
        if item.pr == 1:
            raise RuntimeError("gone")

    # limit=1 so the first flush only attempts item 1. Without it item 2 is SENT and removed, and the
    # second flush legitimately has nothing to do -- which is what my first version of this test
    # asserted against, and the empty result it got was correct.
    await box.flush(send, limit=1)  # item 1 is now at 1 attempt, which exhausts it
    assert box.exhausted()[0].pr == 1
    attempted: list[int] = []
    await box.flush(lambda i: attempted.append(i.pr))
    assert attempted == [2], "only the retryable item should be attempted"


def test_counts_report_the_three_states(tmp_path: Path) -> None:
    box = Outbox(tmp_path, max_attempts=1)
    box.write(run_id="r", repo="fake/fx03", pr=1, head_sha="a" * 40, summary_md="x", item_id="a", now=1.0)
    box.write(run_id="r", repo="fake/fx03", pr=2, head_sha="a" * 40, summary_md="x", item_id="b", now=2.0)
    items = box.pending()
    items[1].attempts = 5
    box._rewrite(items)
    counts = box.counts()
    assert counts["pending"] == 2 and counts["exhausted"] == 1 and counts["retryable"] == 1


def test_clear_returns_how_many_it_removed(tmp_path: Path) -> None:
    """So a caller cannot clear by accident and be unsure whether it did anything."""
    box = Outbox(tmp_path)
    _write(box, pr=1)
    _write(box, pr=2)
    assert box.clear() == 2
    assert box.clear() == 0
    assert box.pending() == []


def test_an_item_round_trips_through_its_dict() -> None:
    item = OutboxItem(id="x", run_id="r", repo="fake/fx03", pr=1, head_sha="a" * 40, summary_md="s")
    assert OutboxItem.from_dict(item.as_dict()) == item
    raw = item.as_dict() | {"something_new_from_a_newer_version": 1}
    assert OutboxItem.from_dict(raw) == item, "an unknown key must be ignored, not fatal"


def test_the_item_has_no_exhausted_property() -> None:
    """The threshold belongs to the Outbox; an item accessor would have to hardcode the default and could
    disagree with the thing that actually decides."""
    assert not hasattr(OutboxItem, "exhausted")


# --------------------------------------------------------------------------- #
# identity and idempotent write
# --------------------------------------------------------------------------- #
def test_two_writes_in_the_same_millisecond_get_different_ids(tmp_path: Path) -> None:
    """The id used to be derived from the clock, so a burst of failures produced identical ids.

    The id is user-facing -- `vigil outbox list` prints it -- so two different reviews became
    indistinguishable, and anything keyed on the id saw one item where there were two.
    """
    box = Outbox(tmp_path)
    a = box.write(
        run_id="r1", repo="fake/fx03", pr=1, head_sha="a" * 40, summary_md="one", idem_key="k1", now=1000.0005
    )
    b = box.write(
        run_id="r2", repo="fake/fx03", pr=2, head_sha="a" * 40, summary_md="two", idem_key="k2", now=1000.0005
    )
    assert a.id != b.id, "two distinct effects must not share an id"
    assert len(box.pending()) == 2


def test_the_same_effect_is_queued_only_once(tmp_path: Path) -> None:
    """THE defect this guards: the outbox stored the idempotency key but never consulted it on the way in,
    so the same review could be queued twice and flushed twice -- posted twice. That is the mirror of
    losing a write, and the key was there precisely to prevent it.
    """
    box = Outbox(tmp_path)
    first = box.write(
        run_id="r_1",
        repo="fake/fx03",
        pr=3,
        head_sha="a" * 40,
        summary_md="review",
        idem_key="same-effect",
        now=1000.0,
    )
    second = box.write(
        run_id="r_1",
        repo="fake/fx03",
        pr=3,
        head_sha="a" * 40,
        summary_md="review",
        idem_key="same-effect",
        now=1001.0,
    )

    assert first.id == second.id, "the same identity must produce the same id"
    assert len(box.pending()) == 1, "a duplicate write must not queue a second copy"

    sent: list[str] = []

    async def send(item: OutboxItem) -> None:
        sent.append(item.idem_key)

    import asyncio

    asyncio.run(box.flush(send))
    assert sent == ["same-effect"], "the effect must be sent exactly once"


def test_a_different_head_is_a_different_effect(tmp_path: Path) -> None:
    """Re-reviewing a new push is legitimate, so the head is part of the identity."""
    box = Outbox(tmp_path)
    box.write(
        run_id="r_1", repo="fake/fx03", pr=3, head_sha="a" * 40, summary_md="x", idem_key="k", now=1000.0
    )
    box.write(
        run_id="r_1", repo="fake/fx03", pr=3, head_sha="b" * 40, summary_md="x", idem_key="k", now=1001.0
    )
    assert len(box.pending()) == 2


def test_a_different_pr_is_a_different_effect(tmp_path: Path) -> None:
    box = Outbox(tmp_path)
    box.write(
        run_id="r_1", repo="fake/fx03", pr=1, head_sha="a" * 40, summary_md="x", idem_key="k", now=1000.0
    )
    box.write(
        run_id="r_1", repo="fake/fx03", pr=2, head_sha="a" * 40, summary_md="x", idem_key="k", now=1001.0
    )
    assert len(box.pending()) == 2


def test_an_explicit_item_id_is_still_honoured(tmp_path: Path) -> None:
    """The caller may supply its own id; the derived one is a default, not a mandate."""
    box = Outbox(tmp_path)
    item = box.write(
        run_id="r",
        repo="fake/fx03",
        pr=1,
        head_sha="a" * 40,
        summary_md="x",
        idem_key="k",
        item_id="my-own-id",
        now=1.0,
    )
    assert item.id == "my-own-id"


def test_the_derived_id_is_stable_across_calls(tmp_path: Path) -> None:
    """So a flush in a later process can recognise an item it already has."""
    box = Outbox(tmp_path)
    a = box.write(
        run_id="r", repo="fake/fx03", pr=1, head_sha="a" * 40, summary_md="x", idem_key="k", now=1.0
    )
    same = Outbox(tmp_path).write(
        run_id="r", repo="fake/fx03", pr=1, head_sha="a" * 40, summary_md="x", idem_key="k", now=99.0
    )
    assert a.id == same.id
