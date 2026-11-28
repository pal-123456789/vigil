"""The dispatcher's ledger call against the REAL store's declaration.

WHY THIS FILE EXISTS. The dispatcher called

    begin_effect(run_id, idem, call_id, tool, digest)          # positional, dispatcher's order

while the real store declares

    begin_effect(idem_key, *, run_id, call_id, tool, args_digest)   # key first, rest keyword-only

Every WRITE therefore raised TypeError before its handler ran, and the exactly-once ledger recorded
nothing in production while the whole suite stayed green -- because the only store the dispatcher was
ever given was a fake written, in its own words, "with the argument order the dispatcher calls". The
fake agreed with the caller instead of with the protocol, so a mismatch could not fail a test. A second
test passed `isinstance(obj, RunStore)` for the real store, and a runtime-checkable Protocol compares
member NAMES and never signatures.

So this file asserts the two shapes line up, using the real class. It is deliberately about signatures
rather than a full dispatch, because a full dispatch would need a ProposedCall the dispatcher accepts and
would then be testing that construction as much as the wiring. The shape is the defect.
"""

from __future__ import annotations

import inspect

import pytest

from vigil.dispatch import Dispatcher
from vigil.store.sqlite import SqliteRunStore


def test_begin_effect_takes_the_key_first_and_the_rest_by_keyword() -> None:
    """`inspect.signature` on a CLASS method keeps `self`, so the key is the SECOND parameter."""
    params = list(inspect.signature(SqliteRunStore.begin_effect).parameters.values())
    assert params[0].name == "self"
    assert params[1].name == "idem_key", (
        f"the first real argument must be the key, not {params[1].name!r} -- the dispatcher passes the "
        f"run id first, which is the defect this guards"
    )
    assert params[2].kind is inspect.Parameter.KEYWORD_ONLY, (
        "run_id must be keyword-only; a positional call is what raised TypeError on every write"
    )
    for name in ("run_id", "call_id", "tool", "args_digest"):
        assert name in inspect.signature(SqliteRunStore.begin_effect).parameters, name


def test_record_effect_takes_the_key_first_and_the_payload_by_keyword() -> None:
    params = list(inspect.signature(SqliteRunStore.record_effect).parameters.values())
    assert params[1].name == "idem_key"
    sig = inspect.signature(SqliteRunStore.record_effect)
    assert "result" in sig.parameters
    assert sig.parameters["result"].kind is inspect.Parameter.KEYWORD_ONLY


def test_the_dispatcher_calls_the_ledger_the_way_the_store_declares_it() -> None:
    """The source check, so the test does not depend on being able to build a run row.

    A stronger version would dispatch a real write, but the store requires a run row with a specific
    schema and that made the test fragile in a way that tested my construction more than the wiring. The
    call shape IS the defect, so the call shape is what is asserted.
    """
    # the ledger call lives in the locked body, which is where the work actually happens
    source = inspect.getsource(Dispatcher._dispatch_locked)
    assert "begin_effect(" in source
    # the key must be the first argument, and the rest must be named
    assert "begin_effect(\n" in source, "keep the multi-line form so the arguments stay readable"
    head = source.split("begin_effect(", 1)[1].lstrip()
    assert head.startswith("idem"), (
        "the first argument passed to begin_effect must be the idempotency key; passing the run id "
        "positionally is the exact defect that made every write fail"
    )
    assert "run_id=" in head, "run_id must be passed by keyword"


def test_the_two_signatures_are_incompatible_if_called_positionally() -> None:
    """A demonstration of the original bug, so the guard cannot be read as theoretical."""
    with pytest.raises(TypeError):
        # this is what the dispatcher used to do
        SqliteRunStore.begin_effect(None, "r_1", "k" * 64, "c_1", "tool", "d" * 64)
