"""Durable run state: the single-writer SQLite ``RunStore`` (MOD-01 §4.3/§5.6/§5.7).

``schema`` owns the DDL and the migration table; ``sqlite`` owns
:class:`~vigil.store.sqlite.SqliteRunStore`. Everything a caller needs is re-exported
here, so ``from vigil.store import SqliteRunStore, open_store`` is the whole surface.
"""

from __future__ import annotations

from vigil.store.schema import (
    LATEST_VERSION,
    MIGRATIONS,
    SCHEMA_VERSION,
    TABLE_NAMES,
    statements_for,
    user_version,
)
from vigil.store.sqlite import (
    CONTROL_ACTIONS,
    DEFAULT_BUSY_MS,
    DEFAULT_LEASE_S,
    Checkpoint,
    CheckpointTampered,
    ControlRow,
    EffectConflict,
    EffectState,
    RunExists,
    RunNotFound,
    RunRecord,
    SqliteRunStore,
    day_of,
    iso_to_ms,
    micros_to_usd,
    open_store,
    usd_to_micros,
)

__all__ = [
    "CONTROL_ACTIONS",
    "DEFAULT_BUSY_MS",
    "DEFAULT_LEASE_S",
    "LATEST_VERSION",
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "TABLE_NAMES",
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
    "statements_for",
    "usd_to_micros",
    "user_version",
]
