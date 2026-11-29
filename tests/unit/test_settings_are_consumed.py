"""Every declared setting is either READ by the code or explicitly RESERVED (config.RESERVED_SETTINGS).

On 29 Nov a sweep found 51 of 82 settings read by nothing outside config.py, three of them knobs an
operator would reasonably turn: VIGIL_BUDGET_USD (the cost cap read a field Settings does not declare,
so it was always $0.50), VIGIL_DAILY_BUDGET_USD and VIGIL_MONITOR_PORT. This test recomputes the set from
the source on every run, so "documented but ignored" cannot come back silently.
"""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from pathlib import Path

import pytest

from vigil.clock import SystemClock
from vigil.config import RESERVED_SETTINGS, Settings, load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import DailyBudgetExhausted, build_run, limits_from_settings
from vigil.runtime import ToolDeps
from vigil.store.sqlite import SqliteRunStore

SRC = Path(__file__).resolve().parents[2] / "src" / "vigil"


def _unread() -> set[str]:
    blob = "\n".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py") if p.name != "config.py")
    out = set()
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias if isinstance(field.validation_alias, str) else f"VIGIL_{name.upper()}"
        if not re.search(rf"""(?:\.{name}\b|["']{name}["']|\b{alias}\b)""", blob):
            out.add(name)
    return out


def test_every_setting_is_read_or_explicitly_reserved() -> None:
    unread = _unread()
    assert unread - RESERVED_SETTINGS == set(), (
        f"declared, read by nothing, and not reserved: {sorted(unread - RESERVED_SETTINGS)}"
    )
    assert RESERVED_SETTINGS - unread == set(), (
        f"now read by the code: remove from RESERVED_SETTINGS {sorted(RESERVED_SETTINGS - unread)}"
    )
    assert RESERVED_SETTINGS <= set(Settings.model_fields), "a reserved name that is not a setting at all"


def test_VIGIL_BUDGET_USD_is_the_run_cost_cap() -> None:
    assert limits_from_settings(load_settings({"VIGIL_BUDGET_USD": "0.05"})).max_cost_usd == pytest.approx(
        0.05
    )
    assert limits_from_settings(load_settings({})).max_cost_usd == pytest.approx(0.50)


def _durable(home: Path, daily: str) -> object:
    fx = load_fixture("fx01")
    return build_run(
        settings=load_settings({"VIGIL_HOME": str(home), "VIGIL_DAILY_BUDGET_USD": daily}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=home / "run.jsonl",
        durable=True,
    )


def _spend(home: Path, usd: str) -> None:
    fx = load_fixture("fx02")
    store = SqliteRunStore.from_settings(load_settings({}), SystemClock(), path=home / "vigil.db")
    rid = "r_00000000000000aa"
    store.create_run(
        Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        limits_from_settings(load_settings({})),
        run_id=rid,
    )
    store.add_spend(rid, usd)
    store.close()


def test_the_daily_budget_refuses_a_run_once_it_is_spent(tmp_path: Path) -> None:
    _spend(tmp_path, "5.00")
    with pytest.raises(DailyBudgetExhausted):
        _durable(tmp_path, "5.00")


def test_a_run_below_the_daily_cap_may_spend_only_what_is_left(tmp_path: Path) -> None:
    _spend(tmp_path, "4.90")
    wired = _durable(tmp_path, "5.00")
    assert Decimal(str(wired.budget.limits.max_cost_usd)) == Decimal("0.1")  # type: ignore[attr-defined]
    asyncio.run(wired.drive())  # type: ignore[attr-defined]
