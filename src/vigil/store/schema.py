"""DDL and migrations for the Vigil run store (MOD-01 §4.3, migration v1).

The schema is the authority of MOD-01 §4.3, transcribed column for column. The
version marker is ``PRAGMA user_version``; the migration runner sets it inside the
same ``BEGIN IMMEDIATE`` transaction that applies the DDL, so a version bump and
its schema can never diverge (MOD-01 §5.7).

Two deliberate deviations from the prose of §4.3, both additive:

* ``MIGRATIONS`` holds a *tuple of single statements* per version instead of one
  SQL blob. ``Connection.executescript`` issues an implicit ``COMMIT`` before it
  runs, which would break the "one transaction per migration" rule that §5.7
  spells out; executing the statements one by one inside the caller's transaction
  honours it.
* ``checkpoints`` gains ``attempt INTEGER NOT NULL DEFAULT 1``. §4.3 keys
  checkpoints by ``(run_id, seq)`` and the trace ``seq`` is per *run*, continuing
  across resumes (§5.6 reopens the writer from the verified head), so the primary
  key is unchanged; the extra column lets ``load_checkpoint(run_id, attempt)``
  answer "where did attempt N get to" without a scan of the trace.
"""

from __future__ import annotations

import sqlite3

__all__ = [
    "INDEX_NAMES",
    "LATEST_VERSION",
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "TABLE_NAMES",
    "statements_for",
    "user_version",
]

#: Schema version this build writes and understands.
SCHEMA_VERSION = 1

#: Highest version this build can read. A database above it is refused (``StoreTooNew``).
LATEST_VERSION = SCHEMA_VERSION

# --------------------------------------------------------------------------- #
# v1 — MOD-01 §4.3                                                            #
# --------------------------------------------------------------------------- #

_V1: tuple[str, ...] = (
    """
    CREATE TABLE runs (
      run_id          TEXT PRIMARY KEY CHECK (run_id GLOB 'r_????????????????'),
      repo            TEXT NOT NULL,
      pr              INTEGER NOT NULL CHECK (pr >= 1),
      head_sha        TEXT,
      trigger_json    TEXT NOT NULL,
      mode            TEXT NOT NULL CHECK (mode IN ('replay','live','offline')),
      forge           TEXT NOT NULL CHECK (forge IN ('fake','github')),
      limits_json     TEXT NOT NULL,
      status          TEXT NOT NULL CHECK (status IN ('running','completed','needs_human','degraded','aborted','failed')),
      phase           TEXT NOT NULL CHECK (phase IN ('INIT','PLAN','GATHER','ANALYZE','VERIFY','ACT','SUMMARIZE','ESCALATE','DONE','ABORTED')),
      reasons_json    TEXT NOT NULL DEFAULT '[]',
      trace_path      TEXT NOT NULL,
      trace_seq       INTEGER NOT NULL DEFAULT -1,
      trace_head      TEXT,
      cost_micros     INTEGER NOT NULL DEFAULT 0 CHECK (cost_micros >= 0),
      dedupe_key      TEXT,
      attempt         INTEGER NOT NULL DEFAULT 1,
      owner_pid       INTEGER,
      owner_host      TEXT,
      lease_until_ms  INTEGER,
      created_ts      TEXT NOT NULL,
      updated_ts      TEXT NOT NULL,
      ended_ts        TEXT
    )
    """,
    "CREATE UNIQUE INDEX runs_dedupe ON runs(dedupe_key) WHERE dedupe_key IS NOT NULL",
    "CREATE INDEX runs_target ON runs(repo, pr, status)",
    "CREATE INDEX runs_status ON runs(status, updated_ts)",
    """
    CREATE TABLE checkpoints (
      run_id        TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
      seq           INTEGER NOT NULL,
      phase         TEXT NOT NULL,
      next_phase    TEXT NOT NULL,
      outcome       TEXT NOT NULL,
      state_json    TEXT NOT NULL,
      state_digest  TEXT NOT NULL CHECK (length(state_digest) = 64),
      budget_json   TEXT NOT NULL,
      trace_seq     INTEGER NOT NULL,
      trace_head    TEXT NOT NULL,
      created_ts    TEXT NOT NULL,
      attempt       INTEGER NOT NULL DEFAULT 1,
      PRIMARY KEY (run_id, seq)
    )
    """,
    """
    CREATE TABLE effects (
      idem_key      TEXT PRIMARY KEY CHECK (length(idem_key) = 64),
      run_id        TEXT NOT NULL REFERENCES runs(run_id),
      call_id       TEXT NOT NULL,
      tool          TEXT NOT NULL,
      args_digest   TEXT NOT NULL,
      status        TEXT NOT NULL CHECK (status IN ('pending','done','failed')),
      result_json   TEXT,
      remote_ref    TEXT,
      attempts      INTEGER NOT NULL DEFAULT 1,
      reason        TEXT,
      created_ts    TEXT NOT NULL,
      done_ts       TEXT
    )
    """,
    "CREATE INDEX effects_run ON effects(run_id, status)",
    """
    CREATE TABLE control (
      id          INTEGER PRIMARY KEY AUTOINCREMENT,
      run_id      TEXT NOT NULL,
      kind        TEXT NOT NULL CHECK (kind IN ('kill')),
      channel     TEXT NOT NULL,
      reason      TEXT NOT NULL CHECK (length(reason) <= 200),
      actor       TEXT,
      created_ts  TEXT NOT NULL,
      consumed_ts TEXT
    )
    """,
    "CREATE INDEX control_open ON control(run_id) WHERE consumed_ts IS NULL",
    """
    CREATE TABLE spend_daily (
      day          TEXT PRIMARY KEY CHECK (length(day) = 10),
      cost_micros  INTEGER NOT NULL DEFAULT 0 CHECK (cost_micros >= 0)
    )
    """,
)

#: ``(version, statements)`` in ascending order. Applying them in order from any
#: older version lands on :data:`LATEST_VERSION`.
MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = ((1, _V1),)

#: Tables created by v1, in creation order (docs and tests).
TABLE_NAMES: tuple[str, ...] = ("runs", "checkpoints", "effects", "control", "spend_daily")

#: Indexes created by v1.
INDEX_NAMES: tuple[str, ...] = ("runs_dedupe", "runs_target", "runs_status", "effects_run", "control_open")


def statements_for(version: int) -> tuple[str, ...]:
    """The DDL statements that migrate *version* into place, or ``()`` if unknown."""
    for known, statements in MIGRATIONS:
        if known == version:
            return statements
    return ()


def user_version(cx: sqlite3.Connection) -> int:
    """``PRAGMA user_version`` as an int. SQLite defines it as a 32-bit signed integer."""
    row = cx.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row is not None else 0
