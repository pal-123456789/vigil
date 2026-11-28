"""The event vocabulary is CLOSED: every kind the code writes into the chain must be declared.

``check_run`` was recorded into the hash chain by ``forge/checkrun.py`` (eight times in the shipped trace) but
was missing from ``ChainedKind``, so a trace contained a kind the documented vocabulary did not. Nothing failed,
because ``record(kind: str, ...)`` accepts any string. This test makes the gap loud: it reads the SOURCE, finds
every literal kind passed to a ``record(...)`` call, and compares it with the declaration.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from vigil.events import EPHEMERAL_KINDS, REQUIRED_DATA, ChainedKind

SRC = Path(__file__).resolve().parents[2] / "src" / "vigil"

#: ``record("kind", ...)``, ``.record("kind", ...)``, ``ctx.record(\n    "kind", ...)``.
CALL = re.compile(r"""\brecord\(\s*(?:phase\s*=\s*[^,]+,\s*)?["']([a-z][a-z0-9_]*)["']""")
#: Kinds that exist only as test fixtures or documentation examples inside src, if any.
NOT_EVENTS: frozenset[str] = frozenset()


def _literal_kinds_recorded_in_source() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in SRC.rglob("*.py"):
        for kind in CALL.findall(path.read_text(encoding="utf-8")):
            found.setdefault(kind, set()).add(str(path.relative_to(SRC)))
    return found


def test_every_literal_kind_written_by_the_source_is_declared() -> None:
    declared = set(get_args(ChainedKind)) | set(EPHEMERAL_KINDS)
    recorded = _literal_kinds_recorded_in_source()

    undeclared = {k: sorted(v) for k, v in recorded.items() if k not in declared and k not in NOT_EVENTS}

    assert recorded, "the scan found no record(...) calls at all: the pattern is broken, not the code"
    assert not undeclared, f"kinds written to the trace but missing from ChainedKind: {undeclared}"


def test_check_run_is_declared_with_the_fields_it_actually_carries() -> None:
    assert "check_run" in get_args(ChainedKind)
    assert REQUIRED_DATA["check_run"] == frozenset({"state", "context", "check_id"})
    sample = {"state": "pending", "description": "x", "context": "vigil", "target_url": "", "check_id": "1"}
    assert set(sample) >= REQUIRED_DATA["check_run"]


def test_the_vocabulary_has_no_duplicates_and_every_required_data_row_names_a_declared_kind() -> None:
    kinds = get_args(ChainedKind)
    assert len(kinds) == len(set(kinds)), "a kind is declared twice"
    assert set(REQUIRED_DATA) <= set(kinds), sorted(set(REQUIRED_DATA) - set(kinds))
