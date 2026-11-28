"""The kill channels. This file did not exist, which is why two defects in it survived.

`monitor/channels.py` is the channel that needs no server, no port and no protocol -- the STOP latch and
the per-run kill file. It had no tests at all, and it contained two defects:

* the latch branch returned BEFORE recording its kills, so the one channel that always works was the one
  whose kills were missing from the poller's own record;
* a per-run kill file was never consumed, and run ids are deterministic in offline and replay mode, so a
  kill written for one run silently killed the NEXT run that reused the id.

Both are pinned below. The lesson is the coverage graph, not the fix: the files with no tests are where
the defects were.
"""

from __future__ import annotations

from pathlib import Path

from vigil.cancel import CancelRegistry
from vigil.monitor.channels import ChannelPoller, kill_path


def test_a_per_run_kill_file_kills_its_run_and_is_then_consumed(tmp_path: Path) -> None:
    """A signal that is never consumed is not a signal, it is a landmine."""
    registry = CancelRegistry()
    token = registry.new_run("r_det0001")
    path = kill_path(tmp_path, "r_det0001")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("operator stop", encoding="utf-8")

    poller = ChannelPoller(home=tmp_path, cancels=registry)
    fired = poller.poll(running=["r_det0001"])

    assert fired == [("r_det0001", "kill_file")]
    assert token.fired is True
    assert not path.exists(), "the kill file must be consumed once it has been acted on"


def test_a_stale_kill_file_cannot_kill_the_next_run_with_the_same_id(tmp_path: Path) -> None:
    """Run ids are deterministic in offline and replay mode, so an unconsumed file is a landmine for the
    next run that happens to reuse the id."""
    first = CancelRegistry()
    first.new_run("r_det0001")
    path = kill_path(tmp_path, "r_det0001")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stop", encoding="utf-8")
    ChannelPoller(home=tmp_path, cancels=first).poll(running=["r_det0001"])

    # a fresh run, same id
    second = CancelRegistry()
    token = second.new_run("r_det0001")
    fired = ChannelPoller(home=tmp_path, cancels=second).poll(running=["r_det0001"])

    assert fired == [], "a consumed kill must not fire again"
    assert token.fired is False, "the next run must not be killed by a stale file"


def test_the_latch_records_its_kills_in_the_poller(tmp_path: Path) -> None:
    """The STOP latch is the channel that always works. Its kills used to be missing from `fired` because
    the branch returned above the bookkeeping."""
    registry = CancelRegistry()
    registry.new_run("r_a")
    (tmp_path / "STOP").write_text("stop everything", encoding="utf-8")

    poller = ChannelPoller(home=tmp_path, cancels=registry)
    fired = poller.poll(running=["r_a"])

    assert fired, "the latch must report what it killed"
    assert poller.fired, "and must record it, not just return it"
    assert ("r_a", "kill_file") in poller.fired


def test_the_latch_takes_precedence_over_a_per_run_file(tmp_path: Path) -> None:
    """A global stop does not need to consult per-run files, and must not be slowed by them."""
    registry = CancelRegistry()
    registry.new_run("r_a")
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    per_run = kill_path(tmp_path, "r_a")
    per_run.parent.mkdir(parents=True, exist_ok=True)
    per_run.write_text("also stop", encoding="utf-8")

    fired = ChannelPoller(home=tmp_path, cancels=registry).poll(running=["r_a"])
    assert fired, "the latch fired"


def test_nothing_running_and_no_channel_fires_nothing(tmp_path: Path) -> None:
    """The quiet case, so the other tests are not passing because something always fires."""
    poller = ChannelPoller(home=tmp_path, cancels=CancelRegistry())
    assert poller.poll(running=[]) == []
    assert poller.fired == []


def test_an_unreadable_kill_file_still_kills(tmp_path: Path) -> None:
    """The kill must not depend on being able to read a reason out of the file."""
    registry = CancelRegistry()
    token = registry.new_run("r_b")
    path = kill_path(tmp_path, "r_b")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\xff not text \x00")
    fired = ChannelPoller(home=tmp_path, cancels=registry).poll(running=["r_b"])
    assert fired and token.fired is True
